from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from wq_autoforge.brain.client import BrainHTTPError, _BrainTransportError
from wq_autoforge.brain.pnl_cache import LocalOSPoolCache
from wq_autoforge.config import load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.concurrency import SimulationGate
from wq_autoforge.gates.correlation import pnl_to_daily_returns
from wq_autoforge.llm.router import LLMError
from wq_autoforge.ops.genius_rank import ny_now
from wq_autoforge.tracks._common import BudgetExhausted, RunInterrupted, _fingerprint
from wq_autoforge.tracks.theme_track import ThemeTrackRunner
from test_brain import auth, client, response


def operators():
    return [{"name": op, "definition": f"{op}({args})", "scope": ["REGULAR"], "level": "ALL"}
            for op, args in (("rank", "x"), ("ts_mean", "x, d"), ("reverse", "x"), ("zscore", "x"),
                             ("ts_rank", "x, d"), ("vec_avg", "x"))]


def pnl_data():
    values = {}
    cumulative = 0
    day = date(2021, 12, 31)
    while day < date(2024, 12, 31):
        delta = (day.day % 5) - 2
        cumulative += delta
        values[day.isoformat()] = cumulative
        day += timedelta(days=1)
    return [{"date": day, "pnl": value} for day, value in values.items()]


class Brain:
    def __init__(self, *, quick=True, quick_sharpe=-1.6, gate="PASS", fitness=3.2, turnover=0.13, prod=0.23):
        self.quick = quick
        self.quick_sharpe = quick_sharpe
        self.gate, self.fitness, self.turnover, self.prod = gate, fitness, turnover, prod
        self.submissions = []
        self.tagging = []
        self.audit = []
        self.pending = set()

    def get_operators(self):
        return operators()

    def get_platform_setting_options(self):
        return {"actions": {"POST": {
            **({"simulationMode": {"choices": ["QUICK", "FULL"]}} if self.quick else {}),
            "settings": {"children": {"neutralization": {"choices": {"instrumentType": {"EQUITY":
                {"region": {"USA": [{"value": "SUBINDUSTRY"}, {"value": "INDUSTRY"}, {"value": "SECTOR"}]}}}}},
                "delay": {"choices": [1]}, "universe": {"choices": ["TOP3000"]}}}}}}

    def get_datafields(self, *args, theme=None, **kwargs):
        row = {"id": "signal", "type": "MATRIX", "dataset": {"id": "sample"}, "alphaCount": 1}
        fields = [row] if theme else [row, {"id": "vec", "type": "VECTOR", "dataset": "sample"},
                                      {"id": "event", "type": "EVENT", "dataset": "sample"}]
        return {"count": len(fields), "results": fields}

    def submit_multi_simulation(self, exprs, settings, *, simulation_mode=None):
        self.submissions.append((exprs, settings, simulation_mode))
        token = f"/simulations/{len(self.submissions)}"
        self.pending.add(token)
        return token

    def check_simulation(self, location):
        if location in self.pending:
            self.pending.remove(location)
            return {"status": "IN_PROGRESS", "retry_after": 2}
        return {"status": "COMPLETE", "children": ["child"]}

    def fetch_multi_simulation_result(self, location):
        idx = int(location.split("/")[-1])
        exprs, settings, mode = self.submissions[idx - 1]
        checks = [{"name": "LOW_SHARPE", "result": "PASS" if self.gate != "FAIL" else "FAIL", "limit": 1.58},
                  {"name": "MATCHES_THEMES", "result": self.gate, "themes": [{"id": "th", "multiplier": 3}]}]
        return [{"simulation": {"status": "COMPLETE"}, "alpha": {
            "id": f"a{idx}_{i}", "regular": {"code": expr, "operatorCount": 2},
            "classifications": [{"id": "DATA_USAGE:SINGLE_DATA_SET"}],
            "is": {"sharpe": self.quick_sharpe if mode == "QUICK" else 2.2,
                   "fitness": self.fitness, "turnover": self.turnover, "margin": 0.0005,
                   "returns": 0.10, "checks": [dict(c) for c in checks]},
        }} for i, expr in enumerate(exprs)]

    def get_submission_check(self, aid):
        return {"is": {"checks": [{"name": "REGULAR_SUBMISSION", "result": "PASS"}]}}

    def get_alpha_yearly_stats(self, aid):
        self.audit.append(("year", aid))
        return [{"year": year, "sharpe": sharpe} for year, sharpe in [(2022, 2), (2023, 2.1), (2024, 2.2)]]

    def get_alpha_pnl(self, aid):
        self.audit.append(("pnl", aid))
        return pnl_data()

    def poll_prod_correlation(self, aid, **kwargs):
        self.audit.append(("prod", aid))
        return {"max": self.prod}

    def set_alpha_properties(self, aid, **properties):
        self.tagging.append((aid, properties))


class MixedSignBrain(Brain):
    def fetch_multi_simulation_result(self, location):
        children = super().fetch_multi_simulation_result(location)
        for index, child in enumerate(children):
            child["alpha"]["is"]["sharpe"] = -2.2 if index == 0 else 2.2
            child["alpha"]["is"]["turnover"] = 0.22
        return children


class Router:
    def __init__(self, candidates=None):
        self.roles = []
        self.candidates = candidates or ["ghost(signal)", "rank(vec)", "ts_mean(event,20)", "rank(ts_mean(signal,20))",
                                          "rank(ts_mean(signal,40))"]
        self.repairs = iter((["zscore(signal)"], ["ts_rank(signal, 21)"]))

    def call_json(self, role, system, prompt):
        self.roles.append(role)
        assert len((system + prompt).encode("utf-8")) < 6000
        if role == "expand_variants":
            data = {"expressions": self.candidates}
        elif role == "repair_candidate":
            data = {"diagnosis": "Pivot to smoother cross-sectional transform", "expressions": next(self.repairs)}
        else:
            data = {"idea": "Signal", "data_rationale": "Live field", "operator_rationale": "Smooth and rank"}
        return SimpleNamespace(data=data, model="mock", provider="mock", input_tokens=10, output_tokens=5,
                               fallbacks_used=0)


def setup(tmp_path, *, brain=None, router=None, budget=None, stop=None, pool=None):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    store.upsert_idea_seed(seed_id="s", track="theme", region="USA", universe="TOP3000", delay=1,
                           dataset_id="sample", hypothesis="smoothed signal", theme_id="th",
                           prototype_expressions_json=[], stop_criteria_json=stop or {})
    seed = store.claim_next_pending_seed()
    # The OS pool is constructed with the same dates but opposite daily changes.
    daily = {day: -value for day, value in pnl_to_daily_returns(pnl_data()).items()}
    cache = Mock()
    cache.sync_region.return_value = {"existing": daily} if pool is None else pool
    brain, router, notify = brain or Brain(), router or Router(), Mock()
    runner = ThemeTrackRunner(store, brain, router, load_tracks_config(), notify, cache,
                              root_dir=tmp_path, budget_limit=None if budget is None else lambda: budget)
    return runner, seed, store, brain, router, notify


def test_quick_negates_promotes_and_tags_after_all_gates(tmp_path):
    runner, seed, store, brain, router, notify = setup(tmp_path)
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "DONE" and out["candidates"] == [f"a2_{index}" for index in range(10)]
    assert [(mode, len(expr)) for expr, _, mode in brain.submissions] == [("QUICK", 2), ("FULL", 10)]
    assert brain.submissions[1][0][0].startswith("-")
    assert router.roles[0] == "expand_variants"
    assert router.roles[1:] == ["describe_and_summarize"] * 10
    assert [stage for stage, _ in brain.audit[:3]] == ["year", "pnl", "prod"]
    candidate = store.get_candidate("a2_0")
    assert candidate["tier"] == "S+" and candidate["props_tagged"] == 1
    assert candidate["self_corr"] == pytest.approx(-1) and candidate["robustness_verdict"] == "PASS"
    assert brain.tagging[0][1]["color"] == "BLUE" and len(candidate["description"].split("\n\n")) == 3
    assert notify.send_card.call_args.args[-1] == "green"
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 12
    assert len(store.list_simulations(out["run_id"])) == 12
    assert store.get_run(out["run_id"])["budget_used"] == 12


def test_quick_early_stop_never_spends_full(tmp_path):
    runner, seed, store, brain, router, notify = setup(tmp_path, brain=Brain(quick_sharpe=0.35))
    assert runner.run_seed(seed, sleep_fn=lambda _: None)["status"] == "EXHAUSTED"
    assert len(brain.submissions) == 1 and not brain.audit
    assert store.list_events(event_type="QUICK_EARLY_STOP")[0]["payload_json"]["best_abs_sharpe"] == 0.35
    notify.send_card.assert_not_called()


def test_quick_zero_sharpe_data_quality_stops_before_pivot(tmp_path):
    runner, seed, store, brain, router, _ = setup(tmp_path, brain=Brain(quick_sharpe=0.0))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "EXHAUSTED"
    assert store.list_events(event_type="QUICK_LOW_DATA_QUALITY")
    assert "repair_candidate" not in router.roles
    assert len(brain.submissions) == 1


@pytest.mark.parametrize("error", [
    BrainHTTPError("GET", 429, 0.0),
    _BrainTransportError("temporary transport"),
    LLMError("temporary model failure"),
])
def test_zero_batch_transient_error_requeues_seed(tmp_path, error):
    runner, seed, store, _, _, _ = setup(tmp_path)
    original_priority = store.get_idea_seed(seed["seed_id"])["priority"]
    runner._pipeline = Mock(side_effect=error)

    out = runner.run_seed(seed, sleep_fn=lambda _: None)

    saved = store.get_idea_seed(seed["seed_id"])
    assert out["status"] == "PENDING" and saved["status"] == "PENDING"
    assert saved["priority"] == max(1, original_priority - 1)
    assert store.get_run(out["run_id"])["status"] == "INTERRUPTED"
    event = store.list_events(event_type="SEED_REQUEUED_TRANSIENT")[0]
    assert event["payload_json"]["retry_count"] == 1


def test_zero_batch_transient_retry_limit_marks_seventh_failure_stuck(tmp_path):
    runner, seed, store, _, _, _ = setup(tmp_path)
    current = seed
    for attempt in range(1, 8):
        runner._pipeline = Mock(side_effect=BrainHTTPError("GET", 429, 0.0))
        out = runner.run_seed(current, sleep_fn=lambda _: None)
        assert out["status"] == ("PENDING" if attempt <= 6 else "STUCK")
        if attempt <= 6:
            current = store.claim_next_pending_seed(("theme",))

    assert store.get_idea_seed(seed["seed_id"])["status"] == "STUCK"
    assert len(store.list_events(event_type="SEED_REQUEUED_TRANSIENT")) == 6
    assert store.get_runtime_kv("seed_transient_retries")[seed["seed_id"]] == 6


def test_zero_batch_budget_exhaustion_requeues_without_retry_limit(tmp_path):
    runner, seed, store, _, _, _ = setup(tmp_path)
    current = seed
    for attempt in range(1, 9):
        runner._pipeline = Mock(side_effect=BudgetExhausted())
        out = runner.run_seed(current, sleep_fn=lambda _: None)
        assert out["status"] == "PENDING"
        if attempt < 8:
            current = store.claim_next_pending_seed(("theme",))

    assert store.get_idea_seed(seed["seed_id"])["status"] == "PENDING"
    assert len(store.list_events(event_type="SEED_REQUEUED_TRANSIENT")) == 8
    assert seed["seed_id"] not in (store.get_runtime_kv("seed_transient_retries", {}) or {})


@pytest.mark.parametrize(("error", "batches"), [
    (BrainHTTPError("GET", 429, 0.0), 1),
    (ValueError("invalid research input"), 0),
])
def test_nonrequeueable_or_post_batch_failures_remain_stuck(tmp_path, error, batches):
    runner, seed, store, _, _, _ = setup(tmp_path)

    def fail():
        runner.batches = batches
        raise error

    runner._pipeline = Mock(side_effect=fail)
    out = runner.run_seed(seed, sleep_fn=lambda _: None)

    assert out["status"] == "STUCK"
    assert store.get_idea_seed(seed["seed_id"])["status"] == "STUCK"
    assert not store.list_events(event_type="SEED_REQUEUED_TRANSIENT")


def test_terminal_seed_status_clears_transient_retry_counter(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    store.upsert_idea_seed(seed_id="retry", track="theme", priority=10, status="RUNNING",
                           region="USA", universe="TOP3000", delay=1, dataset_id="sample",
                           hypothesis="study", prototype_expressions_json=[], stop_criteria_json={})
    assert store.requeue_seed_transient("retry") == (True, 1)
    store.update_seed_status("retry", "EXHAUSTED", expected="PENDING")
    assert "retry" not in (store.get_runtime_kv("seed_transient_retries", {}) or {})


@pytest.mark.parametrize(("status", "charged", "batch_status"), [
    (400, 0, "NOT_SENT"),
    (500, 1, "SUBMIT_UNKNOWN"),
])
def test_submit_http_failure_preserves_quota_only_when_outcome_is_unknown(
    tmp_path, status, charged, batch_status,
):
    runner, seed, store, brain, _, _ = setup(
        tmp_path, brain=Brain(quick=False), router=Router(["rank(signal)"]),
    )
    brain.submit_multi_simulation = Mock(side_effect=BrainHTTPError("POST", status, None))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK"
    assert brain.submit_multi_simulation.call_count == 1
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == charged
    assert store.get_track_daily_sim_count(ny_now().date().isoformat(), "theme") == charged
    assert store.get_run(out["run_id"])["budget_used"] == charged
    assert store.get_batch(store.list_batches()[0]["batch_id"])["status"] == batch_status
    simulation = store.list_simulations(out["run_id"])[0]
    assert store.has_fingerprint(simulation["fingerprint"]) is (status >= 500)
    if status < 500:
        assert simulation["status"] == "CANCELLED"
        event = store.list_events(event_type="UNDELIVERED_BATCH_RELEASED")[0]
        assert event["payload_json"]["http_status"] == status


def test_daily_rejection_preserves_completed_charges_and_requeues_seed(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    submit = brain.submit_multi_simulation

    def reject_full(*args, **kwargs):
        if brain.submissions:
            raise BrainHTTPError("POST", 429, None, daily_sim_limit_reached=True)
        return submit(*args, **kwargs)

    brain.submit_multi_simulation = Mock(side_effect=reject_full)
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    day = ny_now().date().isoformat()
    assert out["status"] == store.get_idea_seed(seed["seed_id"])["status"] == "PENDING"
    assert brain.submit_multi_simulation.call_count == 2
    assert store.get_all_track_daily_sim_counts(day)["theme"] == store.get_daily_sim_count(day) == 2
    assert store.get_run(out["run_id"])["budget_used"] == 2
    assert {b["status"] for b in store.list_batches()} == {"COMPLETE", "NOT_SENT"}
    assert store.get_runtime_kv("budget_exhausted_marker") == [day, "platform"]
    assert not store.mark_local_budget_exhausted(day, 6000)
    assert store.reserve_simulations(day, 1, 6000, track="pyramid") == 0
    assert len(store.list_events(event_type="DAILY_BUDGET_EXHAUSTED")) == 1


def test_platform_stop_from_another_slot_during_429_backoff_cancels_retry(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path)
    day = ny_now().date().isoformat()
    brain.submit_multi_simulation = Mock(side_effect=BrainHTTPError("POST", 429, 1.0))
    out = runner.run_seed(seed, sleep_fn=lambda _: store.set_runtime_kv(
        "budget_exhausted_marker", [day, "platform"],
    ))
    brain.submit_multi_simulation.assert_called_once()
    assert out["status"] == store.get_idea_seed(seed["seed_id"])["status"] == "PENDING"
    assert store.get_daily_sim_count(day) == store.get_track_daily_sim_count(day, "theme") == 0
    assert store.list_batches(out["run_id"])[0]["status"] == "NOT_SENT"


def test_another_slot_hits_daily_limit_during_backoff(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, brain=Brain(quick=False))
    brain.submit_multi_simulation = Mock(side_effect=BrainHTTPError("POST", 429, 1))
    day = ny_now().date().isoformat()
    out = runner.run_seed(seed, sleep_fn=lambda _: store.set_runtime_kv("budget_exhausted_marker", [day, "platform"]))
    assert out["status"] == "PENDING"
    assert store.get_daily_sim_count(day) == store.get_run(out["run_id"])["budget_used"] == 0
    assert store.list_batches()[0]["status"] == "NOT_SENT"
    brain.submit_multi_simulation.assert_called_once()


def test_multisim_429_retries_then_completes(tmp_path):
    runner, seed, store, brain, _, _ = setup(
        tmp_path, brain=Brain(quick=False), router=Router(["rank(signal)"]),
    )
    original_submit = brain.submit_multi_simulation
    calls = 0

    def submit_then_succeed(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BrainHTTPError("POST", 429, 0.0)
        return original_submit(*args, **kwargs)

    submit = Mock(side_effect=submit_then_succeed)
    brain.submit_multi_simulation = submit
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "DONE"
    assert submit.call_count == 2
    event = store.list_events(event_type="MULTISIM_BACKOFF")[0]
    assert event["level"] == "WARNING"
    assert event["payload_json"]["attempt"] == 1
    assert event["payload_json"]["retry_after"] == 0.0
    assert store.list_batches(out["run_id"])[0]["status"] == "COMPLETE"
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 1


def test_multisim_429_exhaustion_rolls_back_quota_and_fingerprint(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, brain=Brain(quick=False))
    submit = Mock(side_effect=[BrainHTTPError("POST", 429, 0.0) for _ in range(4)])
    brain.submit_multi_simulation = submit
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK"
    assert submit.call_count == 4
    assert len(store.list_events(event_type="MULTISIM_BACKOFF")) == 3
    batch = store.list_batches(out["run_id"])[0]
    assert batch["status"] == "NOT_SENT"
    simulation = store.list_simulations(out["run_id"])[0]
    assert simulation["status"] == "CANCELLED"
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 0
    assert store.get_run(out["run_id"])["budget_used"] == 0
    assert not store.has_fingerprint(simulation["fingerprint"])
    event = store.list_events(event_type="UNDELIVERED_BATCH_RELEASED")[0]
    assert event["payload_json"]["http_status"] == 429


@pytest.mark.parametrize("runtime_state", ["STOPPED", "PAUSED_CAPTCHA"])
def test_multisim_429_backoff_interruption_rolls_back_as_unsent(tmp_path, runtime_state):
    runner, seed, store, brain, _, _ = setup(tmp_path, brain=Brain(quick=False))
    brain.submit_multi_simulation = Mock(side_effect=BrainHTTPError("POST", 429, 0.0))

    def interrupt_wait(_seconds):
        store.set_runtime_status(runtime_state)
        runner._wait_ready()

    runner._wait = interrupt_wait
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK"
    assert brain.submit_multi_simulation.call_count == 1
    assert store.list_events(event_type="MULTISIM_BACKOFF")
    batch = store.list_batches(out["run_id"])[0]
    assert batch["status"] == "NOT_SENT"
    simulation = store.list_simulations(out["run_id"])[0]
    assert simulation["status"] == "CANCELLED"
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 0
    assert store.get_run(out["run_id"])["budget_used"] == 0
    assert not store.has_fingerprint(simulation["fingerprint"])


def test_quick_grey_zone_runs_diagnostic_pivot(tmp_path):
    runner, seed, store, brain, router, notify = setup(
        tmp_path, brain=Brain(quick_sharpe=0.9), stop={"min_quick_sharpe": 1.0},
    )
    assert runner.run_seed(seed, sleep_fn=lambda _: None)["status"] == "EXHAUSTED"
    assert len(brain.submissions) == 2 and not brain.audit
    assert store.list_events(event_type="QUICK_DIAGNOSIS")
    assert router.roles == ["expand_variants", "repair_candidate"]
    assert store.list_events(event_type="QUICK_EARLY_STOP")[0]["payload_json"]["best_abs_sharpe"] == 0.9
    notify.send_card.assert_not_called()


def test_fit_optimizer_is_deterministic_and_bounded(tmp_path):
    runner, seed, store, brain, router, notify = setup(
        tmp_path, brain=Brain(quick=False, turnover=0.22, fitness=2.2),
        router=Router(["rank(signal)", "ts_rank(signal, 21)"]),
    )
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "DONE" and len(brain.submissions) == 2
    assert store.get_candidate(out["candidates"][0])["tier"] == "A"
    assert all(mode is None for _, _, mode in brain.submissions)
    fit_variants = brain.submissions[1][1]
    assert isinstance(fit_variants, list) and len(fit_variants) == 10
    base = brain.submissions[0][1]
    assert fit_variants[0]["neutralization"] != base["neutralization"]
    assert [s["decay"] for s in fit_variants[:6] if s["decay"]][:3] == [2, 4, 8]
    assert {variant["decay"] for variant in fit_variants} <= {0, 2, 4, 8, 12, 16, 20}
    from wq_autoforge.tracks.theme_track import _sweep
    assert [v["decay"] for v in _sweep({"is": {"turnover": .22, "sharpe": 2}}, base, [], (.125, .14))] == [2, 4, 8, 12, 16, 20]
    assert router.roles[0] == "expand_variants"
    assert router.roles[1:] == ["describe_and_summarize"] * 12
    assert len(store.list_simulations(out["run_id"])) == 12


def test_theme_packs_flip_and_fit_into_one_multisim(tmp_path):
    runner, seed, store, brain, _, _ = setup(
        tmp_path,
        brain=MixedSignBrain(quick=False),
        router=Router(["rank(signal)", "ts_rank(signal, 21)"]),
    )
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    batches = store.list_batches(out["run_id"])
    assert [batch["phase"] for batch in batches] == ["FLIP_FIT", "FULL"]
    chronological = list(reversed(batches))
    merge_index = next(index for index, batch in enumerate(chronological) if batch["phase"] == "FLIP_FIT")
    packed_exprs, packed_settings, _ = brain.submissions[merge_index]
    assert 2 <= len(packed_exprs) == len(packed_settings) <= 10
    assert store.list_events(event_type="AUTO_SIGN_FLIP")[0]["payload_json"]["count"] >= 1
    assert any(settings["decay"] in {2, 4, 8, 12, 0} and settings["neutralization"] in {
        "SUBINDUSTRY", "INDUSTRY", "SECTOR",
    } for settings in packed_settings)


def test_execute_batch_hard_caps_multisim_at_ten_children(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, brain=Brain(quick=False))
    store.upsert_run(run_id="manual-run", track="theme", objective="cap test",
                     status="RUNNING", budget_total=20)
    runner.run_id = "manual-run"
    runner.seed = seed
    runner.sleep = lambda _: None
    runner.batches, runner.max_batches = 0, 1
    runner.full_explicit = False
    runner.activity = {"run_id": "manual-run", "seed_id": "s", "track": "theme", "phase": "PROFILE"}
    settings = {"region": "USA", "universe": "TOP3000", "delay": 1}
    results = runner._execute_batch(
        "manual-run", "FULL",
        [f"rank(signal_{index})" for index in range(12)],
        settings, "FULL",
    )
    assert len(results) == 10
    assert len(brain.submissions[0][0]) == 10
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 10


def test_interruption_while_waiting_for_sim_gate_leaves_no_reservation(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, brain=Brain(quick=False))
    store.upsert_run(run_id="queued-run", track="theme", objective="queue test",
                     status="RUNNING", budget_total=20)
    runner.run_id = "queued-run"
    runner.seed = seed
    runner.sleep = lambda _: None
    runner.batches, runner.max_batches = 0, 1
    runner.full_explicit = False
    runner.activity = {"run_id": "queued-run", "seed_id": "s", "track": "theme", "phase": "PROFILE"}
    runner.sim_gate = SimulationGate(1)
    runner.sim_gate.set_external_slots(1)
    waiting = Event()
    original_wait_ready = runner._wait_ready
    calls = 0

    def wait_ready():
        nonlocal calls
        calls += 1
        if calls >= 2:
            waiting.set()
        return original_wait_ready()

    runner._wait_ready = wait_ready
    settings = {"region": "USA", "universe": "TOP3000", "delay": 1}
    expression = "rank(signal)"
    submit = Mock(wraps=brain.submit_multi_simulation)
    brain.submit_multi_simulation = submit
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runner._execute_batch, "queued-run", "FULL", [expression], settings, "FULL")
        assert waiting.wait(2)
        store.update_seed_status("s", "STUCK", expected="RUNNING")
        with pytest.raises(RunInterrupted):
            future.result(timeout=2)
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 0
    assert store.get_run("queued-run")["budget_used"] == 0
    assert store.list_batches("queued-run") == []
    assert store.list_simulations("queued-run") == []
    assert not store.has_fingerprint(_fingerprint(expression, settings, "FULL"))
    assert runner.sim_gate.active == 0
    submit.assert_not_called()


@pytest.mark.parametrize("gate", ["FAIL", "PENDING"])
def test_two_repair_rounds_then_stuck_without_expensive_gates(tmp_path, gate):
    runner, seed, store, brain, router, notify = setup(tmp_path, brain=Brain(quick=False, gate=gate))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK" and brain.tagging == []
    assert all(kind == "pnl" for kind, _ in brain.audit)
    assert router.roles == ["expand_variants", "repair_candidate", "repair_candidate"]
    assert len(brain.submissions) == 3 and store.get_idea_seed("s")["status"] == "STUCK"


def test_warning_only_theme_keeps_evidence_without_capturing_b_tier(tmp_path):
    runner, seed, store, brain, router, notify = setup(tmp_path, brain=Brain(quick=False, gate="WARNING"))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK" and not out["candidates"] and not store.list_candidates()
    assert router.roles == ["expand_variants", "repair_candidate", "repair_candidate"]
    assert all(s["matches_themes"] == 0 for s in store.list_simulations())
    with store._connection() as db:
        assert db.execute("""SELECT json_extract(raw_json, '$.result') FROM checks
                             WHERE check_name='MATCHES_THEMES'""").fetchone()[0] == "WARNING"
    assert len(brain.submissions) == 3


@pytest.mark.parametrize(("prod", "tier"), [(0.30, "A"), (0.70, "A"), (0.701, None), (None, None)])
def test_corr_boundaries_and_missing_prod_are_not_passes(tmp_path, prod, tier):
    runner, seed, store, brain, router, notify = setup(tmp_path, brain=Brain(quick=False, prod=prod))
    result = runner.run_seed(seed, sleep_fn=lambda _: None)
    if tier:
        assert store.get_candidate("a1_0")["tier"] == tier and brain.tagging[0][1]["color"] == "GREEN"
    else:
        assert result["status"] == "STUCK" and not brain.tagging
    notify.send_card.assert_not_called()


def test_empty_os_pool_rejects_before_prod(tmp_path):
    runner, seed, store, brain, router, notify = setup(tmp_path, brain=Brain(quick=False), pool={})
    assert runner.run_seed(seed, sleep_fn=lambda _: None)["status"] == "STUCK"
    assert brain.audit[0:2] and [kind for kind, _ in brain.audit[:2]] == ["year", "pnl"]
    assert "prod" not in [kind for kind, _ in brain.audit]


def test_stop_during_poll_preserves_location_and_quota(tmp_path):
    runner, seed, store, brain, router, notify = setup(tmp_path, router=Router(["rank(signal)"]))
    out = runner.run_seed(seed, sleep_fn=lambda _: store.set_runtime_status("STOPPED"))
    batch = store.list_batches(out["run_id"])[0]
    assert batch["status"] == "INTERRUPTED" and batch["location"] == "/simulations/1"
    assert store.get_run(out["run_id"])["status"] == "INTERRUPTED" and len(brain.submissions) == 1
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 1


def test_partial_quota_allows_only_remaining_expressions(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, budget=1, router=Router(["rank(signal)", "zscore(signal)"]))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "STUCK" and len(brain.submissions) == 1 and len(brain.submissions[0][0]) == 1
    assert store.get_daily_sim_count(ny_now().date().isoformat()) == 1


def test_reaching_quota_during_fit_still_audits_completed_full(tmp_path):
    runner, seed, store, brain, _, _ = setup(tmp_path, budget=1, brain=Brain(quick=False, turnover=0.25))
    out = runner.run_seed(seed, sleep_fn=lambda _: None)
    assert out["status"] == "DONE" and len(brain.submissions) == 1
    assert store.get_candidate("a1_0")["props_tagged"] == 1
    assert store.list_events(event_type="THEME_BUDGET_REACHED")


def test_os_cache_incremental_and_prunes_inactive(tmp_path):
    cache = LocalOSPoolCache(tmp_path)
    brain = Mock()
    brain.get_user_alphas.side_effect = [
        {"count": 1, "results": [{"id": "one", "dateModified": "v1"}]},
        {"count": 2, "results": [{"id": "one", "dateModified": "v1"}, {"id": "two", "dateModified": "v2"}]},
        {"count": 1, "results": [{"id": "two", "dateModified": "v2"}]},
    ]
    brain.get_alpha_pnl.return_value = [{"date": "2024-01-01", "pnl": 1}, {"date": "2024-01-02", "pnl": 3}]
    assert cache.sync_region(brain, "USA") == {"one": {"2024-01-02": 2}}
    cache.sync_region(brain, "USA")
    assert brain.get_user_alphas.call_count == 1
    assert set(cache.sync_region(brain, "USA", max_age_hours=0)) == {"one", "two"}
    assert set(cache.sync_region(brain, "USA", max_age_hours=0)) == {"two"}
    assert brain.get_alpha_pnl.call_count == 2
    assert brain.get_user_alphas.call_args.kwargs["settings.region"] == "USA"


def test_single_member_batch_uses_platform_singleton_format(tmp_path, monkeypatch):
    from uuid import uuid4
    monkeypatch.setenv("BRAIN_EMAIL", uuid4().hex + "@example.invalid")
    monkeypatch.setenv("BRAIN_PASSWORD", uuid4().hex)
    sim = "/simulations/a"
    c = client(tmp_path, auth(), ("POST", "/simulations", response(201, Location=sim)),
               ("GET", sim, response(body={"status": "COMPLETE", "alpha": "result"})),
               ("GET", "/alphas/result", response(body={"id": "result"})))
    assert c.submit_multi_simulation(["rank(signal)"], {"region": "USA"}) == sim
    assert isinstance(c.session.calls[-1][2]["json"], dict)
    assert c.fetch_multi_simulation_result(sim)[0]["alpha"]["id"] == "result"
