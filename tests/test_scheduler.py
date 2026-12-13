from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from unittest.mock import Mock

import pytest

from wq_autoforge.config import load_plan, load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine.scheduler import compute_budget_snapshot, select_next_track
from wq_autoforge.engine.worker import AutoforgeWorker
from wq_autoforge.ops.genius_rank import ny_now
from test_worker_and_daily_brief import root, seed

_BASELINE_TRACKS = load_tracks_config().model_copy(update={"daily_sim_limit": 4000, "reserve_sim_buffer": 1000})
_BASELINE_PLAN = load_plan().model_copy(update={
    "daily_sim_limit": 4000,
    "track_weights": {"theme": 0.55, "pyramid": 0.35, "super_alpha": 0.10},
})


@pytest.mark.parametrize("theme,pyramid,super_alpha,pending,preferred,supported,expected", [
    (0, 0, 0, {"theme": 1, "pyramid": 1}, None, None, ("theme", 1650, False)),
    (1650, 0, 0, {"theme": 1, "pyramid": 1}, None, None, ("pyramid", 1050, False)),
    (1650, 1050, 0, {"theme": 1, "pyramid": 1, "super_alpha": 5}, None, None, ("super_alpha", 300, False)),
    (1650, 1050, 0, {"pyramid": 1}, None, None, ("pyramid", 3000, True)),
    (1650, 1050, 0, {"theme": 1, "pyramid": 1, "super_alpha": 1}, None, ("theme", "pyramid"),
     ("theme", 3000, True)),
    (0, 0, 0, {"theme": 1, "pyramid": 1}, "pyramid", None, ("pyramid", 1050, False)),
    (0, 0, 0, {"super_alpha": 1}, None, None, ("super_alpha", 300, False)),
    (1950, 1050, 0, {"theme": 1, "pyramid": 1}, None, None, (None, 0, False)),
])
def test_priority_base_then_overflow(theme, pyramid, super_alpha, pending, preferred, supported, expected):
    used = dict(theme=theme, pyramid=pyramid, super_alpha=super_alpha)
    assert select_next_track(_BASELINE_TRACKS, _BASELINE_PLAN, total_used=sum(used.values()), track_used=used,
                             pending_by_track=pending, preferred_track=preferred,
                             **({"supported_tracks": supported} if supported else {})) == expected


def test_snapshot_honors_plan_cap_reserve_and_active_focus():
    tracks = _BASELINE_TRACKS
    plan = _BASELINE_PLAN.model_copy(update={"daily_sim_limit": 2000, "active_focus": ["pyramid"]})
    snapshot = compute_budget_snapshot(tracks, plan, 800, {"theme": 200})
    assert snapshot["track_base_limits"] == {"theme": 550, "pyramid": 350, "super_alpha": 100}
    assert snapshot["total_remaining"] == 200
    assert select_next_track(tracks, plan, total_used=800, track_used={}, pending_by_track={"theme": 5}) == (None, 0, False)
    assert compute_budget_snapshot(tracks, plan.model_copy(update={"daily_sim_limit": 999}), 0, {})[
        "automatic_total_limit"] == 0


def test_worker_platform_stop_expires_on_ny_rollover(root, monkeypatch):
    from datetime import timedelta
    start = ny_now()
    brain = Mock()
    worker = AutoforgeWorker(root, brain_factory=brain, notifier_factory=lambda _: None)
    worker.store.set_runtime_kv("budget_exhausted_marker", [start.date().isoformat(), "platform"])
    monkeypatch.setattr("wq_autoforge.engine.worker.ny_now", lambda: start)
    worker.refiller.maybe_refill = Mock()
    assert worker.run_once()["status"] == "BUDGET_EXHAUSTED"
    worker.refiller.maybe_refill.assert_not_called()
    monkeypatch.setattr("wq_autoforge.engine.worker.ny_now", lambda: start + timedelta(days=1))
    assert worker.run_once()["status"] == "IDLE"
    worker.refiller.maybe_refill.assert_called_once()
    brain.assert_not_called()


def test_atomic_track_and_global_caps_and_ny_reset(tmp_path):
    store = AutoforgeStore(tmp_path / "test.sqlite")
    day = "2026-12-10"
    assert store.reserve_simulations(day, 1, 9) == 1
    with ThreadPoolExecutor(4) as pool:
        theme = list(pool.map(lambda _: store.reserve_simulations(day, 2, 9, track="theme", track_limit=4), range(8)))
        pyramid = list(pool.map(lambda _: store.reserve_simulations(day, 2, 9, track="pyramid"), range(8)))
    assert sum(theme) == sum(pyramid) == 4
    assert store.get_daily_sim_count(day) == 9
    assert store.get_all_track_daily_sim_counts(day) == {"theme": 4, "pyramid": 4, "super_alpha": 0}
    assert store.get_track_daily_sim_count("2026-12-11", "pyramid") == 0
    with pytest.raises(ValueError, match="track"):
        store.reserve_simulations(day, 1, 9, track="unknown")


def test_worker_dispatch_filter_recovery_overflow_and_hard_stop(root, monkeypatch):
    monkeypatch.setattr("wq_autoforge.engine.worker.CommanderRefiller.maybe_refill", Mock())
    (root / "config" / "tracks.json").write_text(json.dumps(_BASELINE_TRACKS.model_dump(mode="json")), encoding="utf-8")
    (root / "config" / "plan.json").write_text(json.dumps(_BASELINE_PLAN.model_dump(mode="json")), encoding="utf-8")
    brain = Mock()
    worker = AutoforgeWorker(root, brain_factory=lambda **_: nullcontext(brain), notifier_factory=lambda _: None,
                             router_factory=lambda *_, **__: nullcontext(Mock()))
    day = ny_now().date().isoformat()
    dispatched = []

    def build(track):
        def factory(*args, **kwargs):
            cap = kwargs["track_budget_limit"]
            cap = cap() if callable(cap) else cap

            def run(row, **_):
                assert row["track"] == track and row["status"] == "RUNNING"
                dispatched.append((row["seed_id"], cap))
                worker.store.update_seed_status(row["seed_id"], "DONE")
                return {"status": "DONE"}

            return Mock(run_seed=run)
        return factory

    monkeypatch.setattr("wq_autoforge.engine.worker.ThemeTrackRunner", build("theme"))
    monkeypatch.setattr("wq_autoforge.engine.worker.PyramidTrackRunner", build("pyramid"))
    monkeypatch.setattr("wq_autoforge.engine.worker.SuperAlphaTrackRunner", build("super_alpha"))
    for track in ("theme", "pyramid", "super_alpha"):
        seed(worker.store, f"stale-{track}", track=track)
        worker.store.claim_next_pending_seed((track,))
    for name, track in [("t1", "theme"), ("t2", "theme"), ("p1", "pyramid"), ("p2", "pyramid"), ("s", "super_alpha")]:
        seed(worker.store, name, track=track)
    assert worker.run_once(track="pyramid")["status"] == "DONE"
    assert worker.run_once()["status"] == "DONE"
    worker.store.reserve_simulations(day, 1650, 3000, track="theme")
    worker.store.reserve_simulations(day, 1050, 3000, track="pyramid")
    assert worker.run_once()["status"] == "DONE"
    assert worker.run_once()["status"] == "DONE"
    assert worker.run_once("p2")["status"] == "DONE"
    assert dispatched == [("p1", 1050), ("t1", 1650), ("s", 300), ("t2", 3000), ("p2", 3000)]
    assert worker.store.list_events(event_type="BUDGET_OVERFLOW")[0]["track"] == "theme"
    assert worker.store.reserve_simulations(day, 301, 3000, track="pyramid") == 300
    assert worker.run_once()["status"] == "BUDGET_EXHAUSTED"
    assert {row["track"] for row in worker.store.list_idea_seeds("STUCK")} == {"theme", "pyramid", "super_alpha"}
    assert worker.store.get_idea_seed("s")["status"] == "DONE"
