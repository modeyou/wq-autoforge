from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import Mock

import pytest

from wq_autoforge.brain.client import CaptchaRequiredError
from wq_autoforge.cli import main
from wq_autoforge.config import load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.worker import AutoforgeWorker
from wq_autoforge.ops.control import ControlService
from wq_autoforge.ops.daily_brief import collect_daily_brief, save_daily_report
from wq_autoforge.ops.genius_rank import ny_now


@pytest.fixture
def root(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    for name in ("plan", "tracks", "models"):
        shutil.copyfile(Path("config") / f"{name}.json", config / f"{name}.json")
    return tmp_path


def seed(store, name, priority=10, track="theme"):
    store.upsert_idea_seed(seed_id=name, track=track, priority=priority, region="USA", universe="TOP3000",
                           delay=1, dataset_id="sample", hypothesis="study", prototype_expressions_json=[],
                           stop_criteria_json={})


def test_atomic_seed_queue_and_daily_cap(root):
    store = AutoforgeStore(root / "test.sqlite")
    for i in range(8):
        seed(store, str(i), i)
    assert store.claim_next_pending_seed()["seed_id"] == "7"
    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(lambda _: store.claim_next_pending_seed(), range(10)))
        totals = list(pool.map(lambda _: store.reserve_simulations("2026-10-22", 2, 11), range(10)))
    ids = [row["seed_id"] for row in claims if row]
    assert len(ids) == len(set(ids)) == 7
    assert sum(totals) == store.get_daily_sim_count("2026-10-22") == 11
    assert store.get_daily_sim_count("2026-10-23") == 0


def test_worker_hot_budget_and_low_ammo_once(root, monkeypatch):
    monkeypatch.setattr("wq_autoforge.engine.worker.CommanderRefiller.maybe_refill", Mock())
    brain, router, notify = Mock(), Mock(), Mock()
    worker = AutoforgeWorker(root, brain_factory=brain, router_factory=router, notifier_factory=lambda _: notify)
    assert worker.run_once()["status"] == "IDLE"
    assert worker.run_once()["status"] == "IDLE"
    assert notify.send_card.call_count == 3 and all(c.args[-1] == "orange" for c in notify.send_card.call_args_list)
    assert {event["track"] for event in worker.store.list_events(event_type="LOW_AMMO")} == {
        "theme", "pyramid", "super_alpha"
    }
    plan = root / "config/plan.json"
    data = json.loads(plan.read_text())
    data["daily_sim_limit"] = load_tracks_config(root / "config/tracks.json").reserve_sim_buffer + 1
    plan.write_text(json.dumps(data), encoding="utf-8")
    worker.store.increment_daily_sim_count(ny_now().date().isoformat(), 1)
    assert worker.run_once()["status"] == worker.run_once()["status"] == "BUDGET_EXHAUSTED"
    assert len(worker.store.list_events(event_type="DAILY_BUDGET_EXHAUSTED")) == 1
    brain.assert_not_called()
    router.assert_not_called()


def test_worker_captcha_hard_stop_and_recovery_control(root):
    brain = Mock()
    brain.get_operators.side_effect = CaptchaRequiredError()
    notifier = Mock()
    factory = Mock(side_effect=lambda **_: nullcontext(brain))
    worker = AutoforgeWorker(root, brain_factory=factory, router_factory=lambda *_, **__: nullcontext(Mock()),
                             notifier_factory=lambda _: notifier)
    seed(worker.store, "one", 80)
    seed(worker.store, "two", 20)
    assert worker.run_once("one") == {"status": "PAUSED_CAPTCHA", "seed_id": "one"}
    assert notifier.send_card.call_args.args[-1] == "red"
    assert worker.store.list_events(event_type="BRAIN_CAPTCHA")[0]["level"] == "ERROR"
    assert worker.run_once()["status"] == "PAUSED_CAPTCHA"
    factory.assert_called_once()
    brain.submit_multi_simulation.assert_not_called()
    with pytest.raises(ValueError, match="manually"):
        worker.store.set_runtime_status("STOPPED")
    worker.store.set_runtime_status("STOPPED", confirm_captcha_resolved=True)
    worker.run_forever(0.01)
    assert worker.store.get_idea_seed("two")["status"] == "PENDING"


def test_worker_idle_pause_and_stop(root):
    calls = []
    factory = Mock()
    worker = AutoforgeWorker(root, brain_factory=factory, sleep_fn=lambda wait: (
        calls.append(wait), worker.store.set_runtime_status("STOPPED")))
    worker.store.set_runtime_status("PAUSED")
    worker.run_forever(2)
    assert calls == [2]
    assert worker.store.get_runtime_kv("worker_heartbeat")
    factory.assert_not_called()


def test_worker_run_forever_catches_unexpected_exception(root, monkeypatch):
    monkeypatch.setattr("wq_autoforge.engine.worker.CommanderRefiller.maybe_refill", Mock())
    worker = AutoforgeWorker(root, brain_factory=Mock(), notifier_factory=lambda _: Mock())
    seed(worker.store, "one")
    monkeypatch.setattr(
        worker, "_run_cycle", Mock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    worker.sleep = lambda _: worker.store.set_runtime_status("STOPPED")
    worker.run_forever(0.01)
    event = worker.store.list_events(event_type="WORKER_ERROR")[0]
    assert event["payload_json"] == {"error": "OperationalError"}
    assert worker.refiller._circuit_lock is worker._llm_circuit_lock


def _stuck_seed_with_run(store, seed_id, run_id, *, finish_reason, run_status="STUCK",
                         error=None, detail=None, batches=0, simulations=0):
    seed(store, seed_id)
    store.claim_next_pending_seed(seed_id=seed_id)
    store.upsert_run(
        run_id=run_id, seed_id=seed_id, track="theme", objective="transient fixture",
        status="RUNNING", budget_total=1,
    )
    store.finish_run(run_id, run_status)
    store.log_event(
        "THEME_RUN_FINISHED", {"status": run_status, "reason": finish_reason}, run_id=run_id,
    )
    if error or detail:
        store.log_event(
            "THEME_ERROR", {"error": error or finish_reason, "detail": detail or ""},
            level="ERROR", run_id=run_id,
        )
    if batches:
        store.upsert_batch(
            batch_id=f"batch-{run_id}", run_id=run_id, phase="QUICK", sim_mode="QUICK",
            status="COMPLETE", expression_count=simulations or 1, settings_json={},
        )
    for index in range(simulations):
        store.record_simulation(
            run_id=run_id, batch_id=f"batch-{run_id}", fingerprint=f"fp-{run_id}-{index}",
            expression="rank(signal)", settings_json={}, sim_type="QUICK", status="COMPLETE",
        )
    store.update_seed_status(seed_id, "STUCK", expected="RUNNING")


def test_requeue_transient_stuck_only_restores_zero_simulation_transients(root):
    service = ControlService(root, brain_factory=Mock(side_effect=AssertionError("no BRAIN")))
    store = service.store
    eligible = {
        "get429": ("BrainHTTPError", "BRAIN GET returned HTTP 429", "STUCK"),
        "get503": ("BrainHTTPError", "BRAIN GET returned HTTP 503", "STUCK"),
        "options500": ("BrainHTTPError", "BRAIN OPTIONS returned HTTP 500", "STUCK"),
        "transport": ("_BrainTransportError", "", "STUCK"),
        "llm": ("LLMError", "temporary model failure", "STUCK"),
        "budget": ("NY automatic simulation budget exhausted", "", "STUCK"),
        "interrupted": ("RunInterrupted STOPPED", "", "INTERRUPTED"),
    }
    for index, (seed_id, (error, detail, run_status)) in enumerate(eligible.items()):
        _stuck_seed_with_run(
            store, seed_id, f"run-{seed_id}", finish_reason=error,
            run_status=run_status, error=error, detail=detail,
        )
    _stuck_seed_with_run(
        store, "ran_simulation", "run-ran_simulation", finish_reason="BrainHTTPError",
        error="BrainHTTPError", detail="BRAIN GET returned HTTP 429", batches=1, simulations=1,
    )
    _stuck_seed_with_run(
        store, "research_failed", "run-research_failed",
        finish_reason="QUICK Sharpe below pre-registered floor",
    )
    _stuck_seed_with_run(
        store, "value_error", "run-value_error", finish_reason="ValueError",
        error="ValueError", detail="invalid research input",
    )

    dry = service.requeue_transient_stuck(hours=24, dry_run=True)
    assert set(dry["seed_ids"]) == set(eligible)
    assert dry["requeued"] == 7
    assert all(store.get_idea_seed(seed_id)["status"] == "STUCK" for seed_id in eligible)
    assert not store.list_events(event_type="STUCK_SEEDS_REQUEUED_TRANSIENT")

    result = service.requeue_transient_stuck(hours=24, dry_run=False)
    assert result["requeued"] == 7
    assert result["reason_counts"] == {
        "brain_get_http_429": 1, "brain_get_http_5xx": 1,
        "brain_options_http_5xx": 1, "brain_transport": 1,
        "llm_error": 1, "budget_exhausted": 1, "interrupted_zero_batches": 1,
    }
    assert all(store.get_idea_seed(seed_id)["status"] == "PENDING" for seed_id in eligible)
    assert store.get_idea_seed("ran_simulation")["status"] == "STUCK"
    assert store.get_idea_seed("research_failed")["status"] == "STUCK"
    assert store.get_idea_seed("value_error")["status"] == "STUCK"
    assert store.list_events(event_type="STUCK_SEEDS_REQUEUED_TRANSIENT")[0]["payload_json"]["count"] == 7


def test_requeue_transient_stuck_cli_dry_run(monkeypatch, capsys):
    expected = {
        "hours": 24, "dry_run": True, "requeued": 2,
        "reason_counts": {"llm_error": 2}, "seed_ids": ["a", "b"],
    }
    service = Mock(requeue_transient_stuck=Mock(return_value=expected))
    monkeypatch.setattr("wq_autoforge.ops.control.ControlService", Mock(return_value=service))

    main(["requeue-transient-stuck", "--hours", "24", "--dry-run"])

    service.requeue_transient_stuck.assert_called_once_with(hours=24, dry_run=True)
    assert json.loads(capsys.readouterr().out)["seed_ids"] == ["a", "b"]


def test_completed_batch_recovery_marks_passed_alpha_for_safe_review(root):
    worker = AutoforgeWorker(root, brain_factory=Mock(), notifier_factory=lambda _: Mock())
    store = worker.store
    seed(store, "seed")
    store.claim_next_pending_seed()
    store.upsert_run(run_id="run", seed_id="seed", track="theme", objective="test",
                     status="INTERRUPTED", budget_total=1)
    store.upsert_batch(batch_id="batch", run_id="run", phase="FULL", sim_mode="FULL",
                       location="/simulations/mock", status="INTERRUPTED",
                       expression_count=1,
                       settings_json={"region": "USA", "universe": "TOP3000", "delay": 1})
    alpha = {
        "id": "alpha-pass",
        "regular": {"code": "rank(signal)", "operatorCount": 1},
        "classifications": [{"id": "DATA_USAGE:SINGLE_DATA_SET"}],
        "is": {
            "sharpe": 2.2, "fitness": 2.0, "turnover": 0.1, "margin": 0.001,
            "returns": 0.1, "drawdown": 0.05,
            "checks": [
                {"name": "LOW_SHARPE", "result": "PASS", "value": 2.2},
                {"name": "LOW_2Y_SHARPE", "result": "PASS", "value": 2.0},
                {"name": "MATCHES_THEMES", "result": "PASS", "themes": [{"id": "theme"}]},
            ],
        },
    }
    brain = Mock()
    brain.fetch_multi_simulation_result.return_value = [{"alpha": alpha}]
    worker._recover_completed_full_batch(brain, store.get_batch("batch"))
    event = store.list_events(event_type="RECOVERED_CANDIDATE_REVIEW_PENDING")[0]
    assert event["payload_json"]["alpha_id"] == "alpha-pass"
    assert event["payload_json"]["priority"] == 90
    assert event["payload_json"]["required_action"] == "deterministic_regate_and_candidate_intake"
    recovered = store.list_events(event_type="INTERRUPTED_BATCH_RECOVERED")[0]
    assert recovered["payload_json"]["candidate_review_ids"] == ["alpha-pass"]


def test_restarting_waits_for_known_remote_batch_before_claim(root, monkeypatch):
    monkeypatch.setattr("wq_autoforge.engine.worker.CommanderRefiller.maybe_refill", Mock())
    brain, notify = Mock(), Mock()
    brain.check_simulation.side_effect = [{"status": "IN_PROGRESS"}, {"status": "COMPLETE"}]
    worker = AutoforgeWorker(root, brain_factory=lambda **_: nullcontext(brain), notifier_factory=lambda _: notify)
    store = worker.store
    seed(store, "old")
    store.claim_next_pending_seed()
    store.upsert_run(run_id="run", seed_id="old", track="theme", objective="fixture", status="RUNNING", budget_total=2)
    store.upsert_batch(batch_id="batch", run_id="run", phase="FULL", location="/simulations/known",
                       status="RUNNING", expression_count=2, settings_json={})
    assert worker.run_once()["status"] == "WAITING_REMOTE"
    assert store.get_idea_seed("old")["status"] == "STUCK"
    assert worker.run_once()["status"] == "IDLE"
    assert store.get_batch("batch")["status"] == "REMOTE_COMPLETE"
    brain.submit_multi_simulation.assert_not_called()


def test_daily_brief_allowlists_live_shapes_and_uses_actual_24h_counts(root):
    store = AutoforgeStore(root / "data/autoforge.sqlite")
    cfg = load_tracks_config(root / "config/tracks.json")
    seed(store, "pending")
    seed(store, "pending-pyramid", track="pyramid")
    brain = Mock()
    brain.get_themes.return_value = [{"id": "theme", "name": "An active theme", "multiplier": 3, "user": "PRIVATE"},
                                     {"id": "old", "endDate": "1900-01-01"}]
    brain.get_consultant_summary.return_value = {"performance": {"current": {
        "alphaCount": 123, "quarter": {"name": "Q4", "email": "PRIVATE"}}},
        "leaderboard": {"user": "PRIVATE"},
        "osmosis": [{"region": "USA", "delay": 1, "pointsAllocated": 2, "user": "PRIVATE"}]}
    cells = [{"category": {"id": cat}, "region": "USA", "delay": 1}
             for cat in ("strong", "brighter", "half", "unlit", "unknown")]
    brain.get_pyramid_multipliers.return_value = {"pyramids": [
        {**c, "multiplier": m} for c, m in zip(cells, (3, 2, 4, 5, 8))]}
    brain.get_pyramid_alphas.return_value = {"pyramids": [
        {**c, "alphaCount": n} for c, n in zip(cells, (2, 2, 1, 0, None))]}
    brain.get_user_alphas.return_value = {"count": 1, "results": [
        {"id": "os1", "stage": "OS", "status": "ACTIVE", "type": "REGULAR", "osmosisPoints": 100000,
         "settings": {"region": "USA", "delay": 1}, "dateSubmitted": "2026-10-15T00:00:00Z", "user": "PRIVATE"}]}
    brain.get_base_payment.return_value = {
        "currency": "USD", "yesterday": 10.5, "current": 120.0, "previous": 100.0, "ytd": 900.0, "total": 1500.0,
        "records": [["2026-12-08", 10.5]], "email": "PRIVATE",
    }
    store.log_event("LLM_USAGE", {"input_tokens": 10, "output_tokens": 3})
    store.log_event("SIMS_RESERVED", {"count": 7})
    store.log_event("THEME_RUN_FINISHED", {"status": "EXHAUSTED"})
    store.log_event("PYRAMID_RUN_FINISHED", {"status": "STUCK"}, track="pyramid")
    store.log_event("PYRAMID_DIVERSITY_REVIEW", {"batch_counter": 10}, track="pyramid")
    store.reserve_simulations(ny_now().date().isoformat(), 4, 3000, track="pyramid")
    report = collect_daily_brief(store, brain, cfg)
    assert "PRIVATE" not in str(report)
    assert report["consultant"]["metrics"]["alphaCount"] == 123
    assert [r["category"] for r in report["pyramids"]["half_lit"]] == ["strong", "brighter", "half"]
    assert [r["category"] for r in report["pyramids"]["high_multiplier_unlit"]] == ["unlit"]
    assert report["last_24h"]["simulations_used"] == 7 and report["last_24h"]["llm_output_tokens"] == 3
    assert report["last_24h"]["pending_theme_seeds"] == 1
    assert report["last_24h"]["pending_pyramid_seeds"] == 1
    assert report["last_24h"]["pending_super_alpha_seeds"] == 0
    assert report["payment_summary"]["currency"] == "USD" and report["payment_summary"]["yesterday"] == 10.5
    assert report["osmosis_health"]["broken_scopes"] == 1
    assert report["last_24h"]["track_sim_counts"] == {"theme": 0, "pyramid": 4, "super_alpha": 0}
    assert report["last_24h"]["latest_diversity_review"] == {"batch_counter": 10}
    assert report["last_24h"]["stalled_runs"][0]["track"] == "pyramid"
    assert report["genius"]["status"] == "cache_missing"
    brain.get_genius_board_page.assert_not_called()
    brain.get_self_id.assert_not_called()


def test_daily_report_atomic_local_write_and_idempotent_feishu(root):
    store = AutoforgeStore(root / "test.sqlite")
    notify = Mock()
    notify.send_card.return_value = True
    for _ in range(2):
        saved = save_daily_report(store, root / "reports", "2026-10-01", "# Diagnosis", {"ready": 4},
                                  notifier=notify, send_feishu=True)
    assert saved["sent_feishu"] == 1 and saved["summary_json"] == {"ready": 4}
    assert notify.send_card.call_count == 1 and notify.send_card.call_args.args[-1] == "blue"
    with pytest.raises(ValueError):
        save_daily_report(store, root / "reports", "../escape", "text", {})
