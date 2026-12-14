import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from wq_autoforge.db.store import AutoforgeStore, SCHEMA_VERSION, _SCHEMA


def test_upgrade_legacy_b_candidates_once(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO schema_meta VALUES ('schema_version','1')")
        db.executemany("""INSERT INTO candidates(alpha_id,track,tier,region,universe,delay,expression,
                       settings_json,metrics_json,robustness_verdict,robustness_json,status,created_at,updated_at)
                       VALUES (?,'theme','B','USA','T',1,'x','{}','{}',?,'{}',?,'created','updated')""",
                       [("a","PASS","READY"), ("b","REJECT","READY"), ("c","PASS","SUBMITTED")])
        db.execute("""INSERT INTO checks(alpha_id,check_name,result,created_at)
                      VALUES ('a','REGULAR_SUBMISSION','PENDING','created')""")
    store = AutoforgeStore(path)
    assert store.get_candidate("a")["regular_status"] == "PENDING"
    assert store.get_candidate("a")["theme_multiplier"] is None
    assert store.get_candidate("b")["research_status"] == "REJECTED"
    assert store.get_candidate("c")["status"] == "SUBMITTED"
    assert len(store.list_candidates(status="REVIEW_B")) == 1
    assert store.get_candidate("b")["status"] == "REJECTED"
    assert store.get_candidate("a")["updated_at"] == "updated"
    assert AutoforgeStore(path).list_candidates() == store.list_candidates()
    with pytest.raises(ValueError):
        store.update_candidate_status("b", "READY")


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


def test_worker_activities_are_isolated_concurrently_by_run_id(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    run_ids = [f"run-{index}" for index in range(20)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(
            lambda run_id: store.update_worker_activity(
                run_id, {"run_id": run_id, "phase": "FULL", "track": "theme"},
            ),
            run_ids,
        ))
    assert {row["run_id"] for row in store.list_worker_activities()} == set(run_ids)
    assert store.get_runtime_kv("worker_activity")["active_runs"] == 20
    for run_id in run_ids[:-1]:
        store.remove_worker_activity(run_id)
    assert [row["run_id"] for row in store.list_worker_activities()] == [run_ids[-1]]
    assert store.get_runtime_kv("worker_activity")["active_run_ids"] == [run_ids[-1]]
    store.remove_worker_activity(run_ids[-1])
    assert store.get_runtime_kv("worker_activity") is None
    assert store.list_worker_activities() == []


def test_simulation_throughput_stats_excludes_not_sent_and_old_batches(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    store.upsert_run(run_id="run", track="theme", objective="throughput",
                     status="RUNNING", budget_total=100)
    batches = [
        ("running", "RUNNING", 10),
        ("complete", "COMPLETE", 6),
        ("error", "ERROR", 8),
        ("interrupted", "INTERRUPTED", 2),
        ("not-sent", "NOT_SENT", 10),
        ("old", "COMPLETE", 4),
    ]
    for batch_id, status, count in batches:
        store.upsert_batch(batch_id=batch_id, run_id="run", phase="FULL", sim_mode="FULL",
                           status=status, expression_count=count, settings_json={})
    with store._connection() as db:
        db.execute(
            "UPDATE batches SET created_at=? WHERE batch_id='old'",
            ((datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),),
        )
    stats = store.simulation_throughput_stats(2)
    assert stats == {
        "window_hours": 2,
        "running_multisim_count": 1,
        "active_batch_statuses": {"RUNNING": 1, "INTERRUPTED": 1},
        "batch_count": 4,
        "avg_batch_size": 6.5,
        "total_simulations": 26,
        "sims_per_hour": 13.0,
    }
    with pytest.raises(ValueError):
        store.simulation_throughput_stats(0)


def test_rollback_undelivered_batch_releases_quota_and_fingerprint(tmp_path):
    store = AutoforgeStore(tmp_path / "truth.sqlite")
    store.upsert_run(run_id="run", track="theme", objective="test", status="RUNNING", budget_total=10)
    batch = dict(batch_id="batch", run_id="run", phase="FULL", sim_mode="FULL",
                 status="RESERVED", settings_json={"region": "USA"})
    jobs = [
        dict(run_id="run", batch_id="batch", fingerprint=f"fp-{index}", expression=f"rank(signal{index})",
             settings_json={"region": "USA"}, status="RESERVED")
        for index in range(2)
    ]
    assert store.reserve_simulations(
        "2026-12-11", 2, 10, batch=batch, jobs=jobs, track="theme", track_limit=10,
    ) == 2
    assert store.rollback_undelivered_batch("2026-12-11", "batch") == 2
    assert store.get_daily_sim_count("2026-12-11") == 0
    assert store.get_track_daily_sim_count("2026-12-11", "theme") == 0
    assert store.get_run("run")["budget_used"] == 0
    assert store.get_batch("batch")["status"] == "NOT_SENT"
    assert {row["status"] for row in store.list_simulations("run")} == {"CANCELLED"}
    assert not any(store.has_fingerprint(f"fp-{index}") for index in range(2))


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
                expression="rank(close)", settings_json={}, metrics_json={"sharpe": 3}, atom_status="PASS",
                robustness_verdict="PASS", robustness_json={})
    store.upsert_candidate(**item)
    original = store.get_candidate("a")
    store.upsert_candidate(**{**item, "tier": "A"})
    updated = store.get_candidate("a")
    assert updated["tier"] == "A" and updated["created_at"] == original["created_at"]
    store.set_runtime_status("PAUSED_CAPTCHA")
    assert AutoforgeStore(path).get_runtime_status() == "PAUSED_CAPTCHA"
