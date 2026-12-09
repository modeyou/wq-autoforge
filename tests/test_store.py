import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from wq_autoforge.db.store import AutoforgeStore, SCHEMA_VERSION


def test_plan_reopens_in_wal_and_does_not_replace_commander_plan(tmp_path):
    path = tmp_path / "truth.sqlite"
    store = AutoforgeStore(path)
    assert store.init_plan("1", {"notes": "initial"})
    store.record_plan("2", {"notes": "commander"})
    reopened = AutoforgeStore(path)
    assert not reopened.init_plan("1", {"notes": "overwrite"})
    assert reopened.get_latest_plan()["payload_json"] == {"notes": "commander"}
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone() == (
            str(SCHEMA_VERSION),
        )


def test_concurrent_daily_counts_are_atomic_and_dates_are_isolated(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(lambda _: store.increment_daily_sim_count("2026-12-09", 1), range(40)))
    assert sorted(counts) == list(range(1, 41))
    assert store.get_daily_sim_count("2026-12-09") == 40
    assert store.get_daily_sim_count("2026-12-10") == 0
    with pytest.raises(ValueError):
        store.increment_daily_sim_count("2026-12-09", -1)


def test_simulations_enforce_unique_fingerprint_and_batch_ownership(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    for run_id in ("r1", "r2"):
        store.upsert_run(run_id=run_id, track="pyramid", objective="test",
                         status="RUNNING", budget_total=10)
    store.upsert_batch(batch_id="b", run_id="r1", phase="test", status="PENDING",
                       expression_count=1, settings_json={"delay": 1})
    args = {"batch_id": "b", "fingerprint": "signature", "expression": "rank(close)",
            "settings_json": {"delay": 1}, "status": "PENDING"}
    with pytest.raises(sqlite3.IntegrityError):
        store.record_simulation(run_id="r2", **args)
    assert not store.has_fingerprint("signature")
    store.record_simulation(run_id="r1", **args)
    assert store.has_fingerprint("signature")
    with pytest.raises(sqlite3.IntegrityError):
        store.record_simulation(run_id="r1", **args)
    assert store.get_simulation("signature")["settings_json"] == {"delay": 1}


def test_lesson_promotion_counts_only_distinct_run_ids(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    content = dict(region="USA", delay=1, category="test", field_type="MATRIX", content="signal")
    assert store.record_lesson_with_promotion("l", evidence_runs=["r1", "r1"], **content) == "hypothesis"
    assert store.record_lesson_with_promotion("l", evidence_runs=["r2"], **content) == "provisional"
    assert store.record_lesson_with_promotion("l", evidence_runs=["r3"], **content) == "stable"
    assert store.get_lesson("l")["evidence_runs_json"] == ["r1", "r2", "r3"]
    with pytest.raises(ValueError):
        store.record_lesson_with_promotion("l", evidence_runs=["r4"], **{**content, "content": "changed"})


def test_candidate_updates_preserve_creation_and_runtime_pause(tmp_path):
    path = tmp_path / "truth.sqlite"
    store = AutoforgeStore(path)
    item = dict(alpha_id="a", track="theme", tier="S", region="USA", universe="TOP3000", delay=1,
                expression="rank(close)", settings_json={}, metrics_json={"sharpe": 3},
                robustness_verdict="PASS", robustness_json={})
    store.upsert_candidate(**item)
    original = store.get_candidate("a")
    store.upsert_candidate(**{**item, "tier": "A"})
    updated = store.get_candidate("a")
    assert updated["tier"] == "A" and updated["created_at"] == original["created_at"]
    store.set_runtime_status("PAUSED_CAPTCHA")
    assert AutoforgeStore(path).get_runtime_status() == "PAUSED_CAPTCHA"
