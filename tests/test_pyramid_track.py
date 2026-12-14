import json
from unittest.mock import Mock

import pytest

from wq_autoforge.brain.client import BrainHTTPError
from wq_autoforge.config import load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.gates.checks import parse_alpha_checks
from wq_autoforge.gates.correlation import pnl_to_daily_returns
from wq_autoforge.llm.router import LLMError
from wq_autoforge.ops.genius_rank import ny_now
from wq_autoforge.tracks.pyramid_track import PyramidTrackRunner
from test_theme_track import Brain, Router, pnl_data


def wrapped(count):
    return "rank(" * count + "signal" + ")" * count


class PyramidBrain(Brain):
    def __init__(self, *, quick=False, **kwargs):
        super().__init__(quick=quick, quick_sharpe=1.6, **kwargs)
        self.change = lambda _: None

    def fetch_multi_simulation_result(self, location):
        children = super().fetch_multi_simulation_result(location)
        sub_settings = self.submissions[int(location.rsplit("/", 1)[-1]) - 1][1]
        for idx, child in enumerate(children):
            alpha = child["alpha"]
            cfg = sub_settings[idx] if isinstance(sub_settings, list) else sub_settings
            alpha["settings"] = cfg.copy()
            alpha["regular"]["operatorCount"] = alpha["regular"]["code"].count("(")
            alpha["pyramids"] = ["one", "two"]
            alpha["is"]["margin"] = 0.0006
            alpha["is"]["riskNeutralized"] = {"sharpe": 1.3, "fitness": 0.9, "margin": 0.0007}
            alpha["is"]["checks"].append({"name": "LOW_2Y_SHARPE", "result": "PASS", "value": 2.0})
            self.change(alpha)
        return children


class MixedSignPyramidBrain(PyramidBrain):
    def fetch_multi_simulation_result(self, location):
        children = super().fetch_multi_simulation_result(location)
        for index, child in enumerate(children):
            child["alpha"]["is"]["sharpe"] = -2.2 if index == 0 else 2.2
            if index == 0:
                child["alpha"]["is"]["checks"][-1].update(value=-1.8, result="FAIL")
            child["alpha"]["is"]["turnover"] = 0.32
        return children


def setup(tmp_path, *, brain=None, router=None, criteria=None, cap=None):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    store.upsert_idea_seed(seed_id="p", track="pyramid", pyramid_key="USA:1:fundamental", region="USA",
                           universe="TOP3000", delay=1, dataset_id="sample", hypothesis="Smoothed signal",
                           prototype_expressions_json=[], stop_criteria_json=criteria or {})
    seed = store.claim_next_pending_seed(("pyramid",))
    brain = brain or PyramidBrain()
    router = router or Router([wrapped(1)])
    cache = Mock()
    cache.sync_region.return_value = {"os": {key: -value for key, value in pnl_to_daily_returns(pnl_data()).items()}}
    notifier = Mock()
    runner = PyramidTrackRunner(store, brain, router, load_tracks_config(), notifier, cache,
                                root_dir=tmp_path, total_budget_limit=3000, track_budget_limit=cap)
    return runner, seed, store, brain, router, notifier


def run(runner, seed, max_batches=1):
    return runner.run_seed(seed, max_batches=max_batches, sleep_fn=lambda _: None)


def peer(store, *, region="USA", delay=1):
    store.upsert_candidate(alpha_id="peer", track="pyramid", tier="S", region=region, universe="TOP3000", delay=delay,
                           expression="rank(signal)", settings_json={}, metrics_json={}, robustness_verdict="PASS",
                           robustness_json={}, atom_status="PASS")


def test_quick_full_persistence_and_description(tmp_path):
    router = Router([wrapped(1)])
    call = Mock(wraps=router.call_json)
    router.call_json = call
    runner, seed, store, brain, _, notify = setup(
        tmp_path, brain=PyramidBrain(quick=True), router=router,
        criteria={"target_new_operators": ["ts_rank", "add", "ghost", "ts_rank"]})
    with pytest.MonkeyPatch.context() as patch:
        fetch = Mock(wraps=brain.get_datafields)
        patch.setattr(brain, "get_datafields", fetch)
        out = run(runner, seed, max_batches=2)
        assert "theme" not in fetch.call_args.kwargs
    assert out["status"] == "DONE" and out["candidates"] == ["a2_0"]
    assert [mode for _, _, mode in brain.submissions] == ["QUICK", "FULL"]
    assert all(
        all(settings["maxTrade"] == "ON" and settings["truncation"] == 0.08 for settings in (
            submitted if isinstance(submitted, list) else [submitted]
        ))
        for _, submitted, _ in brain.submissions
    )
    prompt = json.loads(call.call_args_list[0].args[2])
    assert prompt["target_new_operators"] == ["ts_rank"] and "add" not in prompt["operators"]
    candidate = store.get_candidate("a2_0")
    assert candidate["pyramid_key"] == "USA:1:fundamental"
    assert candidate["mutual_corr"] == 0 and candidate["props_tagged"] == 1
    assert brain.tagging[0][1]["color"] == "BLUE"
    assert len(candidate["description"].split("\n\n")) == 3
    assert notify.send_card.call_args.args[-1] == "green"
    assert store.list_track_simulations("pyramid")[0]["risk_neut_json"]["fitness"] == 0.9
    assert store.get_runtime_kv("pyramid_batch_counter") == 1
    assert store.get_track_daily_sim_count(ny_now().date().isoformat(), "pyramid") == 8


@pytest.mark.parametrize("status,count,expected", [
    (None, 7, "S"), (None, 8, None), (401, 8, None), ("403", 8, None),
    (403.0, 8, None), (403, 12, "A"), (403, 13, None),
])
def test_explicit_ppa_403_operator_cap(tmp_path, status, count, expected):
    runner, seed, store, brain, _, _ = setup(tmp_path, router=Router([wrapped(count)]), criteria={"ppa_status": status})
    out = run(runner, seed)
    if expected:
        assert store.get_candidate(out["candidates"][0])["tier"] == expected
        assert brain.tagging[0][1]["color"] == ("BLUE" if expected == "S" else "GREEN")
    else:
        assert out["status"] == "STUCK" and not brain.submissions
        assert store.list_events(event_type="EXPRESSION_REJECTED")[0]["payload_json"]["reason"] == "operator cap"


@pytest.mark.parametrize("expression", ["signal + signal", "signal * signal", "trade_when(signal,signal,0)", "rank(1)",
                                       "rank(unknown)", "rank(outside)", "signal - second - third"])
def test_preflight_banned_operators_field_count_and_dataset(tmp_path, expression):
    runner, seed, store, brain, _, _ = setup(tmp_path, router=Router([expression]))
    rows = [{"id": field, "type": "MATRIX", "dataset": dataset}
            for field, dataset in [("signal", "sample"), ("second", "sample"), ("third", "sample"), ("outside", "other")]]
    brain.get_datafields = Mock(return_value={"count": len(rows), "results": rows})
    assert run(runner, seed)["status"] == "STUCK" and not brain.submissions
    assert store.list_events(event_type="EXPRESSION_REJECTED")


@pytest.mark.parametrize("mutate,gate", [
    (lambda a: a["is"].update(sharpe=1.58), "pyramid_checks"),
    (lambda a: a["is"]["checks"][-1].update(result="FAIL"), "pyramid_checks"),
    (lambda a: a["is"]["checks"][-1].update(result="PENDING"), "pyramid_checks"),
    (lambda a: a["settings"].update(maxTrade="OFF"), "pyramid_checks"),
    (lambda a: a["regular"].update(operatorCount=8), "pyramid_checks"),
    (lambda a: a["regular"].pop("operatorCount"), "pyramid_checks"),
    (lambda a: a.update(classifications=[]), "pyramid_checks"),
    (lambda a: a["pyramids"].append("third"), "max_pyramids"),
])
def test_cheap_gate_rejects_before_platform_audits(tmp_path, mutate, gate):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    brain.change = mutate
    assert run(runner, seed)["status"] == "STUCK"
    assert all(kind == "pnl" for kind, _ in brain.audit) and not brain.tagging
    assert store.list_events(event_type="CANDIDATE_REJECTED")[0]["payload_json"]["gate"] == gate


@pytest.mark.parametrize("mutate", [
    lambda a: a["is"].update(fitness=1.0),
    lambda a: a["is"].update(margin=0.0005),
    lambda a: a["is"].update(turnover=0.301),
    lambda a: a["is"]["checks"][-1].update(value=1.6),
    lambda a: a["is"]["riskNeutralized"].update(fitness=0.69),
])
def test_soft_shortfalls_capture_as_b_tier_and_enqueue_polish(tmp_path, mutate):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    brain.change = mutate
    out = run(runner, seed)
    assert out["status"] == "DONE" and out["candidates"] == ["a1_0"]
    cand = store.get_candidate("a1_0")
    assert cand["tier"] == "B" and cand["robustness_json"]["shortfalls"]
    assert brain.tagging[0][1]["color"] == "YELLOW"
    assert store.list_events(event_type="AUTO_POLISH_ENQUEUED")


def test_zero_2y_vetoes_high_scoring_full_before_tuning(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    brain.change = lambda alpha: alpha["is"]["checks"][-1].update(value=0)
    out = run(runner, seed, max_batches=5)
    assert not out["candidates"] and not store.list_idea_seeds("PENDING")
    assert [row["phase"] for row in store.list_batches()] == ["FULL"]
    assert "ZERO_2Y_SHARPE" in store.list_events(event_type="ANOMALOUS_SIGNAL_VETOED")[0]["payload_json"]["triggers"]


def test_pure_ppa_has_separate_status_and_zero_ready_count(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    def pure(alpha):
        alpha["classifications"] = [{"id": "DATA_USAGE:MULTIPLE_DATASETS"}]
        alpha["is"]["checks"].extend([
            {"name": "POWER_POOL_CORRELATION", "result": "PASS"},
            {"name": "REGULAR_SUBMISSION", "result": "FAIL"},
            {"name": "LOW_FITNESS", "result": "FAIL"},
        ])
    brain.change = pure
    run(runner, seed, max_batches=1)
    assert store.get_candidate("a1_0")["status"] == "PURE_PPA"
    assert store.list_events(event_type="PYRAMID_RUN_FINISHED")[0]["payload_json"]["ready_count"] == 0
    assert not store.list_events(event_type="CANDIDATE_READY")


def test_absent_risk_neutralized_warns_without_downgrading(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    brain.change = lambda alpha: alpha["is"].pop("riskNeutralized")
    run(runner, seed)
    assert store.get_candidate("a1_0")["status"] == "READY"
    assert store.get_candidate("a1_0")["tier"] == "A"
    assert store.list_events(event_type="RN_UNAVAILABLE")


def test_qualification_revalidates_platform_expression(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    run(runner, seed)
    alpha = brain.fetch_multi_simulation_result("/simulations/1")[0]["alpha"]
    alpha["regular"]["code"] = "signal + signal"
    alpha["id"] = "bad"
    assert runner._qualify((wrapped(1), runner.settings, alpha, parse_alpha_checks(alpha))) is None
    assert store.list_events(event_type="CANDIDATE_REJECTED")[0]["payload_json"]["gate"] == "pyramid_checks"


@pytest.mark.parametrize("mode,gate", [
    ("same_basket", "mutual_corr"), ("weak_robustness", "robustness"), ("missing_robustness", "robustness"),
    ("unavailable_robustness", "robustness_unavailable"), ("missing_os", "self_corr"), ("same_os", "self_corr"),
    ("high_prod", "prod_corr"), ("unavailable_prod", "prod_corr_unavailable"),
])
def test_expensive_gates_block_ready_and_tag(tmp_path, mode, gate):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    if mode == "same_basket":
        peer(store)
    elif mode == "weak_robustness":
        brain.get_alpha_yearly_stats = Mock(return_value=[{"year": y, "sharpe": 0} for y in (2022, 2023, 2024)])
    elif mode == "missing_robustness":
        brain.get_alpha_yearly_stats = Mock(return_value=[])
    elif mode == "unavailable_robustness":
        brain.get_alpha_pnl = Mock(side_effect=BrainHTTPError("GET", 412, None))
    elif mode in {"missing_os", "same_os"}:
        runner.pnl_cache.sync_region.return_value = {} if mode == "missing_os" else {"os": pnl_to_daily_returns(pnl_data())}
    elif mode == "high_prod":
        brain.prod = 0.701
    else:
        brain.poll_prod_correlation = Mock(side_effect=BrainHTTPError("GET", 403, None))
    assert run(runner, seed)["status"] == "STUCK" and not brain.tagging
    assert store.list_events(event_type="CANDIDATE_REJECTED")[0]["payload_json"]["gate"] == gate
    if gate == "mutual_corr":
        assert ("prod", "a1_0") not in brain.audit


@pytest.mark.parametrize("mode,expected", [("opposite", -1), ("missing", 0), ("other_delay", 0)])
def test_basket_accepts_low_corr_and_logs_missing_pnl(tmp_path, mode, expected):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    peer(store, delay=0 if mode == "other_delay" else 1)
    original = brain.get_alpha_pnl

    def get_pnl(aid):
        if aid == "peer":
            if mode == "missing":
                raise BrainHTTPError("GET", 404, None)
            return [{**row, "pnl": -row["pnl"]} for row in pnl_data()]
        return original(aid)

    brain.get_alpha_pnl = Mock(side_effect=get_pnl)
    assert run(runner, seed)["status"] == "DONE"
    assert store.get_candidate("a1_0")["mutual_corr"] == pytest.approx(expected)
    assert bool(store.list_events(event_type="BASKET_PNL_UNAVAILABLE")) == (mode == "missing")
    assert any(c.args == ("peer",) for c in brain.get_alpha_pnl.call_args_list) == (mode != "other_delay")


def test_same_run_basket_uses_cached_pnl(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, router=Router(["rank(signal)", "ts_rank(signal, 42)"]))
    assert run(runner, seed)["candidates"] == ["a1_0"]
    assert brain.audit.count(("pnl", "a1_0")) == 1
    assert store.list_events(event_type="CANDIDATE_REJECTED")[0]["payload_json"]["gate"] == "mutual_corr"


def test_setting_sweep_honors_batch_quota_and_diversity_alert(tmp_path):
    runner, seed, store, brain, _, notify = setup(tmp_path, brain=PyramidBrain(turnover=0.32), cap=2)
    store.set_runtime_kv("pyramid_batch_counter", 8)
    out = run(runner, seed, max_batches=6)
    assert out["status"] == "DONE" and out["batches"] == 2
    assert store.get_candidate(out["candidates"][0])["tier"] == "B"
    assert {batch["phase"] for batch in store.list_batches()} == {"FULL", "FIT"}
    assert brain.submissions[1][1]["neutralization"] != brain.submissions[0][1]["neutralization"]
    assert brain.submissions[1][1]["decay"] == brain.submissions[0][1]["decay"]
    event = store.list_events(event_type="PYRAMID_DIVERSITY_REVIEW")[0]
    assert event["level"] == "WARNING" and event["payload_json"]["batch_counter"] == 10
    assert event["payload_json"]["scorecard"]["near_duplicate_pair_count"] == 1
    runner._run_diversity_review(20)
    notify.send_card.assert_called_once()
    assert notify.send_card.call_args.args[-1] == "orange"


def test_pyramid_packs_flip_and_fit_into_one_multisim(tmp_path):
    runner, seed, store, brain, _, _ = setup(
        tmp_path,
        brain=MixedSignPyramidBrain(),
        router=Router([wrapped(1), "ts_rank(signal, 21)"]),
    )
    out = run(runner, seed, max_batches=5)
    batches = store.list_batches(out["run_id"])
    assert "FLIP_FIT" in {batch["phase"] for batch in batches}
    chronological = list(reversed(batches))
    merge_index = next(index for index, batch in enumerate(chronological) if batch["phase"] == "FLIP_FIT")
    packed_exprs, packed_settings, _ = brain.submissions[merge_index]
    assert 2 <= len(packed_exprs) == len(packed_settings) <= 10
    assert store.list_events(event_type="AUTO_SIGN_FLIP")
    assert any(settings["decay"] in {2, 4, 8, 12} for settings in packed_settings)


def test_repair_rotates_twice_only_if_prechecks_fail(tmp_path):
    runner, seed, store, brain, router, _ = setup(tmp_path, brain=PyramidBrain(gate="FAIL"))
    assert run(runner, seed, max_batches=3)["batches"] == 3
    assert router.roles == ["expand_variants", "repair_candidate", "repair_candidate"]
    assert {batch["phase"] for batch in store.list_batches()} == {"FULL", "REPAIR_1", "REPAIR_2"}
    assert all(kind == "pnl" for kind, _ in brain.audit)


def test_pyramid_catches_llm_error_during_quick_repair(tmp_path):
    class RepairFailingRouter(Router):
        def call_json(self, role, system, prompt):
            if role == "repair_candidate":
                self.roles.append(role)
                raise LLMError("mock repair failure")
            return super().call_json(role, system, prompt)

    brain = PyramidBrain(quick=True)
    brain.quick_sharpe = 0.9
    runner, seed, store, _, router, _ = setup(
        tmp_path, brain=brain, router=RepairFailingRouter([wrapped(1)]),
        criteria={"min_quick_sharpe": 1.0},
    )
    out = run(runner, seed, max_batches=3)
    assert out["status"] == "EXHAUSTED"
    assert router.roles == ["expand_variants", "repair_candidate"]
    assert store.list_events(event_type="QUICK_EARLY_STOP")[0]["payload_json"]["best_abs_sharpe"] == 0.9
