import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import Mock

import pytest

from test_theme_track import Brain, setup
from test_pyramid_track import setup as pyramid_setup
from wq_autoforge.brain.client import BrainHTTPError
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.refiller import _new_operators, _theme_datasets
from wq_autoforge.gates.checks import parse_alpha_checks


@pytest.mark.parametrize("factory", [setup, pyramid_setup])
@pytest.mark.parametrize("state", ["PASS", "PENDING", "FAIL", "UNAVAILABLE"])
def test_final_receipt_after_pc(tmp_path, factory, state):
    runner, seed, store, brain, *_ = factory(tmp_path)
    seed["stop_criteria_json"]["quick"] = False
    if factory is setup:
        seed["stop_criteria_json"]["three_x"] = False
    fetch = brain.fetch_multi_simulation_result

    def pending(location):
        rows = fetch(location)
        for row in rows:
            if factory is setup:
                row["alpha"]["classifications"] = ["MULTIPLE_DATASETS"]
                row["alpha"]["is"]["checks"][1]["themes"][0]["multiplier"] = 2
            row["alpha"]["is"]["checks"].append({"name": "REGULAR_SUBMISSION", "result": "PENDING"})
        return rows

    brain.fetch_multi_simulation_result = pending
    pc = Mock(wraps=brain.poll_prod_correlation)
    brain.poll_prod_correlation = pc

    def receipt(aid):
        assert pc.called
        if state == "UNAVAILABLE":
            raise BrainHTTPError("GET", 404, None)
        return {"is": {"checks": [{"name": "REGULAR_SUBMISSION", "result": state}]}}

    brain.get_submission_check = receipt
    runner.run_seed(seed, max_batches=1, sleep_fn=lambda _: None)
    with store._connection() as db:
        saved = db.execute("SELECT result,raw_json FROM checks WHERE check_name='SUBMISSION_CHECK'").fetchone()
        assert saved and saved[0] == ("PENDING" if state == "UNAVAILABLE" else state)
    if state == "FAIL":
        assert not store.list_candidates()
        return
    cand = store.list_candidates()[0]
    assert cand["status"] == "READY" and cand["atom_status"] == ("FAIL" if factory is setup else "UNKNOWN")
    assert cand["regular_status"] == ("PASS" if state == "PASS" else "PENDING")
    assert cand["robustness_json"]["submission_check_pending"] == (state != "PASS")


def test_classification_is_not_submission_and_v2_reopens(tmp_path):
    checks = [{"name": "REGULAR_SUBMISSION", "result": "FAIL"},
              {"name": "POWER_POOL_CORRELATION", "result": "PASS"},
              {"name": "LOW_SHARPE", "result": "PASS"}]
    parsed = parse_alpha_checks({"classifications": ["SINGLE_DATASET"], "is": {"checks": checks}})
    assert parsed.single_dataset and parsed.atom_status == parsed.powerpool_status == "UNKNOWN"
    path = tmp_path / "v2.sqlite"
    store = AutoforgeStore(path)
    store.upsert_candidate(alpha_id="a", track="theme", tier="A", atom_status="PASS", region="USA",
                           universe="T", delay=1, expression="rank(x)", settings_json={}, metrics_json={},
                           robustness_verdict="PASS", robustness_json={})
    for row in checks:
        store.record_check(alpha_id="a", check_name=row["name"], result=row["result"])
    with store._connection() as db:
        db.execute("UPDATE schema_meta SET value='2' WHERE key='schema_version'")
    row = AutoforgeStore(path).get_candidate("a")
    assert row["status"] == "REJECTED" and row["atom_status"] == row["powerpool_status"] == "UNKNOWN"
    assert AutoforgeStore(path).get_candidate("a") == row
    with store._connection() as db:
        assert db.execute("SELECT atom_status FROM candidates_before_v3").fetchone()[0] == "PASS"


def test_local_ppa_does_not_claim_platform_pass(tmp_path):
    runner, seed, store, brain, *_ = pyramid_setup(tmp_path)
    def ppa(alpha):
        alpha["is"].update(sharpe=1.1, fitness=.3)
        alpha["is"]["checks"].extend([
            {"name": "LOW_FITNESS", "result": "FAIL"},
            {"name": "LOW_TURNOVER", "result": "PASS"},
            {"name": "HIGH_TURNOVER", "result": "PASS"},
            {"name": "LOW_SUB_UNIVERSE_SHARPE", "result": "PASS"},
            {"name": "POWER_POOL_CORRELATION", "result": "PENDING"},
        ])
    brain.change = ppa
    runner.run_seed(seed, max_batches=1, sleep_fn=lambda _: None)
    candidate = store.get_candidate("a1_0")
    assert candidate["status"] == "PURE_PPA" and candidate["powerpool_status"] == "PENDING"
    assert candidate["atom_status"] == "UNKNOWN"


def test_eight_slots_share_six_thousand(tmp_path):
    store = AutoforgeStore(tmp_path / "quota.sqlite")
    day = "2026-12-13"
    assert store.reserve_simulations(day, 5995, 6000) == 5995
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda _: store.reserve_simulations(day, 1, 6000), range(8))) == 5
    assert store.get_daily_sim_count(day) == 6000


def test_operator_families_rotate():
    catalog = Mock()
    catalog.valid_names.return_value = ({"a" + str(i) for i in range(20)}
                                        | {"ts_op" + str(i) for i in range(20)}
                                        | {"rank", "group_rank", "ts_used", "ts_banned", "sin", "bit_and"})
    def sample(day):
        return _new_operators(catalog, ["ts_used"], ["ts_banned"], date(2026, 12, day))
    ops = sample(10)
    assert len(ops) == 12 and "group_rank" in ops and "rank" in ops and ops != sample(11)
    assert all(op.startswith(("ts_", "group_", "rank")) for op in ops)
    assert not {"ts_used", "ts_banned"}.intersection(ops)


@pytest.mark.parametrize("initial,stopped", [(1.2, False), (2.1, False), (.9, True)])
def test_ceiling_preserves_repair_and_history(tmp_path, initial, stopped):
    brain = Brain(quick=False, fitness=.7, turnover=.13, gate="FAIL")
    runner, seed, store, _, router, _ = setup(tmp_path, brain=brain)
    original = brain.fetch_multi_simulation_result
    def weak(location):
        rows = original(location)
        for i, row in enumerate(rows):
            ceiling = initial if location.endswith("/1") else .8
            row["alpha"]["is"].update(returns=None if i else .125 * (ceiling / 2.2)**2)
        return rows
    brain.fetch_multi_simulation_result = weak
    router.call_json = Mock(wraps=router.call_json)
    runner.run_seed(seed, max_batches=5, sleep_fn=lambda _: None)
    prompts = [json.loads(c.args[2]) for c in router.call_json.call_args_list if c.args[0] == "repair_candidate"]
    assert len(prompts) == 2 and all(p["fitness_ceiling_low"] == (initial < 1.5) for p in prompts)
    assert runner.ceiling_stopped is stopped
    if initial < 1.5:
        assert not any(b["phase"] == "FIT" for b in store.list_batches())


def test_sparse_high_score_cannot_flip_or_polish(tmp_path):
    runner, seed, store, brain, *_ = pyramid_setup(tmp_path)
    def sparse(alpha):
        alpha["is"].update(fitness=44.7, longCount=2, shortCount=1)
        alpha["is"]["checks"][-1]["value"] = 0
    brain.change = sparse
    runner.run_seed(seed, sleep_fn=lambda _: None)
    triggers = store.list_events(event_type="ANOMALOUS_SIGNAL_VETOED")[0]["payload_json"]["triggers"]
    assert {"HOLDINGS_BELOW_50", "ZERO_2Y_SHARPE"} <= set(triggers)
    assert len(brain.submissions) == 1 and not store.list_idea_seeds("PENDING")


def test_pending_skipped_before_persistent_rotation(tmp_path):
    path = tmp_path / "cursor.sqlite"
    brain = Mock()
    brain.get_datasets.return_value = {"count": 13, "results": [{"id": str(i)} for i in range(13)]}
    brain.get_datafields.return_value = {"results": [{"id": "signal", "type": "MATRIX"}]}
    def page():
        rows = _theme_datasets(brain, [{"name": "USA/D1 TOP1000"}], set(),
                               existing_pending={("theme", "USA", "9")}, store=AutoforgeStore(path))
        return {r["dataset_id"] for r in rows}
    first, second = page(), page()
    assert len(first) == 10 and len(first | second) == 12 and "9" not in first | second
