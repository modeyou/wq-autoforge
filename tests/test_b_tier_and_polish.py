"""Tests for B-tier platform-submittable capture, Auto-Polish, recovery, and manual polish."""

from contextlib import nullcontext
from unittest.mock import Mock

from fastapi.testclient import TestClient

from wq_autoforge.engine.worker import AutoforgeWorker
from wq_autoforge.gates.checks import parse_alpha_checks
from wq_autoforge.gates.repair_playbook import select_repair_recipes
from wq_autoforge.ops.control import ControlService
from wq_autoforge.tracks._common import _flip_sign
from wq_autoforge.web.app import create_app
from test_pyramid_track import PyramidBrain, run as run_pyramid, setup as setup_pyramid
from test_theme_track import Brain as ThemeBrain, Router, setup as setup_theme
from test_worker_and_daily_brief import root, seed as add_seed


def test_pyramid_captures_n1l75mee_as_b_tier_and_enqueues_single_gen_polish(tmp_path):
    brain = PyramidBrain()

    def make_n1l(alpha):
        alpha["is"].update(sharpe=2.07, fitness=0.75, turnover=0.2818, margin=0.000259)
        alpha["is"]["riskNeutralized"] = {"sharpe": 2.39, "fitness": 0.85, "margin": 0.000254}
        alpha["is"]["checks"] = [
            {"name": "LOW_SHARPE", "result": "PASS", "value": 2.07, "limit": 1.58},
            {"name": "LOW_FITNESS", "result": "WARNING", "value": 0.75, "limit": 1.0},
            {"name": "LOW_2Y_SHARPE", "result": "WARNING", "value": 0.25, "limit": 1.58},
            {"name": "MATCHES_PYRAMID", "result": "PASS"},
        ]

    brain.change = make_n1l
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=brain)
    out = run_pyramid(runner, seed, max_batches=1)
    assert out["status"] == "DONE" and out["candidates"] == ["a1_0"]
    cand = store.get_candidate("a1_0")
    assert cand["tier"] == "B" and cand["status"] == "REVIEW_B"
    assert cand["robustness_json"]["shortfalls"]
    assert brain.tagging[0][1]["color"] == "YELLOW"
    # Auto-polish child enqueued with quick=False and polish_of=a1_0
    pending = store.list_idea_seeds("PENDING", "pyramid")
    assert len(pending) == 1
    child = pending[0]
    assert child["created_by"] == "auto_polish"
    assert child["stop_criteria_json"]["quick"] is False
    assert child["stop_criteria_json"]["polish_of"] == "a1_0"

    # Running the polish child must NEVER spawn a grandchild polish seed
    claimed = store.claim_next_pending_seed(("pyramid",))
    run_pyramid(runner, claimed, max_batches=1)
    assert store.list_idea_seeds("PENDING", "pyramid") == []


def test_pyramid_near_pass_with_one_hard_fail_enqueues_polish_without_b_tier(tmp_path):
    brain = PyramidBrain()

    def one_hard_fail(alpha):
        alpha["is"].update(sharpe=1.95, fitness=0.90, turnover=0.45, margin=0.0004)
        alpha["is"]["checks"] = [
            {"name": "LOW_SHARPE", "result": "PASS", "value": 1.95, "limit": 1.58},
            {"name": "HIGH_TURNOVER", "result": "FAIL", "value": 0.75, "limit": 0.70},
            {"name": "LOW_2Y_SHARPE", "result": "PASS", "value": 1.80, "limit": 1.58},
        ]

    brain.change = one_hard_fail
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=brain)
    out = run_pyramid(runner, seed, max_batches=1)
    assert out["status"] == "STUCK" and not out["candidates"]
    assert not brain.tagging
    pending = store.list_idea_seeds("PENDING", "pyramid")
    assert len(pending) == 1 and pending[0]["stop_criteria_json"]["polish_of"] == "a1_0"


def test_robustness_reject_never_enters_b_pool(tmp_path, monkeypatch):
    from wq_autoforge.gates.robustness import RobustnessReport
    for track, setup, brain in (("theme", setup_theme, ThemeBrain(quick=False, fitness=1.2)),
                                ("pyramid", setup_pyramid, PyramidBrain())):
        brain.change = lambda a: a["is"].update(fitness=.8)
        monkeypatch.setattr(f"wq_autoforge.tracks.{track}_track.audit_recent_3y_robustness",
                            lambda *args: RobustnessReport(verdict="REJECT"))
        runner, seed, store, *_ = setup(tmp_path / track, brain=brain)
        runner.run_seed(seed, max_batches=1, sleep_fn=lambda _: None)
        assert not store.list_candidates() and not brain.tagging
        assert any(e["payload_json"]["gate"] == "robustness"
                   for e in store.list_events(event_type="B_TIER_SKIPPED"))


def test_theme_b_tier_captures_low_fitness_submittable_alpha_and_polishes(tmp_path):
    runner, seed, store, brain, _, _ = setup_theme(tmp_path, brain=ThemeBrain(quick=False, fitness=1.2))
    out = runner.run_seed(seed, max_batches=1, sleep_fn=lambda _: None)
    assert out["status"] == "DONE" and out["candidates"] == ["a1_0"]
    cand = store.get_candidate("a1_0")
    assert cand["tier"] == "B" and cand["status"] == "REVIEW_B" and brain.tagging[0][1]["color"] == "YELLOW"
    assert cand["theme_multiplier"] == 3 and cand["atom_status"] == "UNKNOWN"
    with store._connection() as db:
        assert db.execute("""SELECT json_extract(raw_json, '$.themes[0].multiplier') FROM checks
                             WHERE check_name='MATCHES_THEMES'""").fetchone()[0] == 3

    assert any((s["stop_criteria_json"] or {}).get("polish_of") == "a1_0" for s in store.list_idea_seeds("PENDING"))


def test_worker_recovers_remote_complete_full_batch_and_enqueues_polish(root):
    brain = Mock()
    brain.check_simulation.return_value = {"status": "COMPLETE"}
    brain.fetch_multi_simulation_result.return_value = [{
        "alpha": {
            "id": "N1L75Mee",
            "regular": {"code": "rank(signal)", "operatorCount": 1},
            "classifications": [{"id": "DATA_USAGE:SINGLE_DATA_SET"}],
            "is": {
                "sharpe": 2.07, "fitness": 0.75, "turnover": 0.28, "margin": 0.000259,
                "checks": [
                    {"name": "LOW_SHARPE", "result": "PASS", "value": 2.07, "limit": 1.58},
                    {"name": "LOW_FITNESS", "result": "WARNING", "value": 0.75, "limit": 1.0},
                    {"name": "LOW_2Y_SHARPE", "result": "WARNING", "value": 0.25, "limit": 1.58},
                ],
            },
        }
    }]
    worker = AutoforgeWorker(root, brain_factory=lambda **_: nullcontext(brain), notifier_factory=lambda _: None)
    store = worker.store
    add_seed(store, "parent", track="pyramid")
    store.claim_next_pending_seed(("pyramid",))
    store.upsert_run(run_id="r1", seed_id="parent", track="pyramid", objective="test", status="RUNNING", budget_total=10)
    store.upsert_batch(batch_id="b1", run_id="r1", phase="FULL", sim_mode="FULL", location="/simulations/99",
                       status="RUNNING", expression_count=1, settings_json={"region": "ASI", "universe": "MINVOL1M", "delay": 1})
    # Recover interrupted run + batch via run_once (will immediately see pending polish seed or idle after recovery)
    store.recover_interrupted_runs()
    unresolved = worker._unresolved_batches(None)
    assert unresolved == 0
    assert store.get_batch("b1")["status"] == "REMOTE_COMPLETE"
    sims = store.list_simulations(run_id="r1")
    assert len(sims) == 1 and sims[0]["alpha_id"] == "N1L75Mee" and sims[0]["sharpe"] == 2.07
    pending = store.list_idea_seeds("PENDING", "pyramid")
    assert len(pending) == 1 and pending[0]["stop_criteria_json"]["polish_of"] == "N1L75Mee"
    assert store.list_events(event_type="INTERRUPTED_BATCH_RECOVERED")
    worker._recover_completed_full_batch(brain, store.get_batch("b1"))
    assert store.list_idea_seeds("PENDING", "pyramid") == pending and not store.list_candidates()


def test_manual_polish_endpoint_enqueues_seed(root):
    brain = Mock()
    brain.get_alpha_details.return_value = {
        "id": "N1L75Mee",
        "settings": {"region": "ASI", "universe": "MINVOL1M", "delay": 1},
        "regular": {"code": "rank(imb5_score)", "operatorCount": 1},
        "is": {
            "sharpe": 2.07, "fitness": 0.75, "turnover": 0.28, "margin": 0.000259,
            "checks": [
                {"name": "LOW_SHARPE", "result": "PASS", "value": 2.07, "limit": 1.58},
                {"name": "LOW_FITNESS", "result": "WARNING", "value": 0.75, "limit": 1.0},
                {"name": "MATCHES_PYRAMID", "result": "PASS"},
            ],
        },
    }
    brain.get_datafields.return_value = {"results": [{"id": "imb5_score", "dataset": {"id": "imbalance5"}}]}
    svc = ControlService(root, brain_factory=lambda **_: nullcontext(brain), notifier_factory=lambda _: None)
    with TestClient(create_app(root, service=svc)) as client:
        res = client.post("/api/candidates/N1L75Mee/polish", json={})
        assert res.status_code == 201
        created = res.json()
        assert created["track"] == "pyramid" and created["dataset_id"] == "imbalance5"
        assert created["stop_criteria_json"]["quick"] is False
        assert created["stop_criteria_json"]["polish_of"] == "N1L75Mee"


def test_repair_playbook_matches_prod_corr_fitness_and_2y_gaps():
    recipes = select_repair_recipes("PROD_CORRELATION=0.82, LOW_FITNESS=0.75, LOW_2Y_SHARPE=0.25", max_recipes=4)
    joined = " ".join(recipes)
    assert "ts_regression" in joined
    assert "12.5%-14%" in joined
    assert "2Y Sharpe" in joined


def test_full_strong_negative_sharpe_triggers_auto_sign_flip_batch(tmp_path):
    assert _flip_sign("-inverse(rank(signal))") == "inverse(rank(signal))"
    assert _flip_sign("-(rank(signal))") == "rank(signal)"
    assert _flip_sign("rank(signal)") == "-(rank(signal))"

    brain = PyramidBrain()

    def flip_sharpe(alpha):
        code = (alpha.get("regular") or {}).get("code") or ""
        if code.startswith("-"):
            alpha["is"].update(sharpe=-3.89, fitness=-1.71, margin=-0.000385)
            alpha["is"]["checks"] = [
                {"name": "LOW_SHARPE", "result": "FAIL", "value": -3.89, "limit": 1.58},
                {"name": "LOW_2Y_SHARPE", "result": "FAIL", "value": -1.8, "limit": 1.58},
            ]
        else:
            alpha["is"].update(sharpe=3.89, fitness=1.71, margin=0.0007)

    brain.change = flip_sharpe
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=brain, router=Router(["-rank(signal)"]))
    out = run_pyramid(runner, seed, max_batches=4)
    assert out["status"] == "DONE" and out["candidates"]
    assert any(b["phase"] == "FLIP" for b in store.list_batches(out["run_id"]))
    assert store.list_events(event_type="AUTO_SIGN_FLIP")


def test_quick_negative_sharpe_promotes_without_double_negation(tmp_path):
    brain = PyramidBrain()

    def flip_sharpe(alpha):
        code = (alpha.get("regular") or {}).get("code") or ""
        if code.startswith("-"):
            alpha["is"].update(sharpe=-2.40, fitness=-1.20, margin=-0.0005)
            alpha["is"]["checks"][-1].update(value=-1.8, result="FAIL")
        else:
            alpha["is"].update(sharpe=2.40, fitness=1.35, margin=0.0008)

    brain.change = flip_sharpe
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=brain, router=Router(["-rank(signal)"]))
    seed["stop_criteria_json"]["quick"] = True
    out = run_pyramid(runner, seed, max_batches=4)
    assert out["status"] == "DONE" and out["candidates"]
    sims = store.list_simulations(out["run_id"])
    assert not any(s["expression"].startswith("--") or s["expression"].startswith("-(-") for s in sims)
    assert any(s["expression"] == "rank(signal)" for s in sims)


def test_interrupted_batch_marks_remote_stale_after_30_minutes(root, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from wq_autoforge.db.store import AutoforgeStore
    from wq_autoforge.engine.worker import AutoforgeWorker

    store = AutoforgeStore(root / "data" / "autoforge.sqlite")
    store.upsert_idea_seed(
        seed_id="s_stale", track="pyramid", priority=80, region="ASI", universe="MINVOL1M", delay=1,
        dataset_id="imbalance5", hypothesis="h", prototype_expressions_json=["rank(x)"],
        stop_criteria_json={}, created_by="test",
    )
    store.upsert_run(run_id="r_stale", seed_id="s_stale", track="pyramid", objective="h", status="INTERRUPTED",
                     budget_total=100, budget_used=1, region="ASI", universe="MINVOL1M", delay=1)
    store.upsert_batch(batch_id="b_stale", run_id="r_stale", phase="FULL", sim_mode="FULL",
                       location="/simulations/stale90", status="INTERRUPTED", expression_count=2,
                       settings_json={"region": "ASI", "universe": "MINVOL1M", "delay": 1})
    old = (datetime.now(timezone.utc) - timedelta(minutes=35)).isoformat()
    with store._connection() as db:
        db.execute("UPDATE batches SET updated_at=? WHERE batch_id='b_stale'", (old,))
    brain = Mock()
    brain.check_simulation.return_value = {"status": "IN_PROGRESS", "progress": 0.9, "retry_after": 5.0}
    worker = AutoforgeWorker(root, store=store, brain_factory=lambda **_: nullcontext(brain),
                             notifier_factory=lambda _: None)
    assert worker._unresolved_batches(None) == 0
    assert store.list_batches(limit=10, status="REMOTE_STALE")[0]["batch_id"] == "b_stale"
    assert store.list_events(event_type="INTERRUPTED_BATCH_STALE")


def test_polish_seed_excludes_own_parent_from_mutual_corr(tmp_path):
    brain = PyramidBrain()
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=brain, router=Router(["rank(signal)"]))
    store.upsert_run(run_id="r_par", seed_id=seed["seed_id"], track="pyramid", objective="p", status="DONE",
                     budget_total=100, budget_used=1, region="USA", universe="TOP3000", delay=1)
    store.upsert_candidate(
        alpha_id="B_PARENT", run_id="r_par", seed_id=seed["seed_id"], track="pyramid", tier="B",
        region="USA", universe="TOP3000", delay=1, dataset_id="ds1", expression="rank(signal)",
        settings_json={"region": "USA", "universe": "TOP3000", "delay": 1},
        metrics_json={"sharpe": 1.8}, robustness_verdict="PASS", robustness_json={},
        self_corr=0.1, mutual_corr=0.0, prod_corr=0.3, status="READY", description="parent",
    )
    seed["stop_criteria_json"]["polish_of"] = "B_PARENT"
    out = run_pyramid(runner, seed, max_batches=3)
    assert out["status"] == "DONE" and out["candidates"]
    assert not any(ev["payload_json"].get("gate") == "mutual_corr" for ev in store.list_events(event_type="CANDIDATE_REJECTED"))


def test_waiting_remote_10m_feishu_alert_and_shelve_retry_endpoints(root):
    from datetime import datetime, timedelta, timezone
    from wq_autoforge.db.store import AutoforgeStore
    from wq_autoforge.engine.worker import AutoforgeWorker

    store = AutoforgeStore(root / "data" / "autoforge.sqlite")
    store.upsert_idea_seed(
        seed_id="s_wait", track="pyramid", priority=80, status="STUCK", region="CHN", universe="TOP2000U", delay=1,
        dataset_id="analyst45", hypothesis="h", prototype_expressions_json=["rank(x)"],
        stop_criteria_json={}, created_by="test",
    )
    store.upsert_run(run_id="r_wait", seed_id="s_wait", track="pyramid", objective="h", status="INTERRUPTED",
                     budget_total=100, budget_used=1, region="CHN", universe="TOP2000U", delay=1)
    store.upsert_batch(batch_id="b_wait", run_id="r_wait", phase="QUICK", sim_mode="QUICK",
                       location="/simulations/wait15", status="INTERRUPTED", expression_count=4,
                       settings_json={"region": "CHN", "universe": "TOP2000U", "delay": 1})
    old_12m = (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()
    with store._connection() as db:
        db.execute("UPDATE batches SET updated_at=? WHERE batch_id='b_wait'", (old_12m,))

    brain = Mock()
    brain.check_simulation.return_value = {"status": "IN_PROGRESS", "progress": 0.15, "retry_after": 5.0}
    notifier = Mock()
    worker = AutoforgeWorker(root, store=store, brain_factory=lambda **_: nullcontext(brain),
                             notifier_factory=lambda _: notifier)
    # First check after 12m sends 1 Feishu alert; second check dedups.
    assert worker._unresolved_batches(notifier) == 1
    assert worker._unresolved_batches(notifier) == 1
    assert notifier.send_card.call_count == 1
    assert store.list_events(event_type="WAITING_REMOTE_ALERT")

    # Shelve via Web API unblocks immediately and saves batch in shelved_batches.
    svc = ControlService(root, brain_factory=lambda **_: nullcontext(brain), notifier_factory=lambda _: None)
    with TestClient(create_app(root, service=svc)) as client:
        ov = client.get("/api/overview").json()
        assert len(ov["waiting_batches"]) == 1 and ov["waiting_batches"][0]["age_seconds"] >= 600
        res = client.post("/api/control/shelve-waiting", json={})
        assert res.status_code == 200 and res.json()["shelved"] == 1
        ov2 = client.get("/api/overview").json()
        assert ov2["waiting_batches"] == [] and len(ov2["shelved_batches"]) == 1

        # Later retry when remote is gone/failed re-queues parent STUCK seed to PENDING.
        brain.check_simulation.return_value = {"status": "ERROR"}
        res2 = client.post("/api/control/retry-shelved", json={})
        assert res2.status_code == 200 and res2.json()["requeued_seeds"] == 1
        assert store.get_idea_seed("s_wait")["status"] == "PENDING"


def test_full_mode_allows_window_tuning_while_quick_keeps_strict_dedup(tmp_path):
    runner, seed, store, _, _, _ = setup_pyramid(tmp_path, brain=PyramidBrain(), router=Router(["rank(signal)"]))
    store.upsert_run(run_id="r_dedup", seed_id=seed["seed_id"], track="pyramid", objective="h", status="RUNNING",
                     budget_total=100, budget_used=0, region="USA", universe="TOP3000", delay=1)
    runner.seed = seed
    runner.run_id = "r_dedup"
    runner._init_seed()
    runner._profile()
    prior = ["rank(ts_mean(signal, 63))"]
    tweaks = [
        "rank(ts_mean(signal, 21))",
        "rank(ts_mean(signal, 126))",
        "rank(ts_mean(signal, 252))",
        "rank(ts_mean(signal, 504))",
        "zscore(ts_mean(signal, 126))",
    ]
    assert runner._valid(tweaks, "QUICK", pool=prior) == [
        "rank(ts_mean(signal, 126))", "zscore(ts_mean(signal, 126))",
    ]
    full_ok = runner._valid(tweaks, "FULL", pool=prior, allow_tuning=True)
    assert len(full_ok) == 5
    assert "zscore(ts_mean(signal, 126))" in full_ok
