"""Select work within the New York daily automatic simulation budget."""

from ..config import PlanConfig, Track, TracksConfig

TRACK_PRIORITY: tuple[Track, ...] = ("theme", "pyramid", "super_alpha")
MAX_DAILY_SIMULATIONS = 6000
SUPPORTED_WORKER_TRACKS: tuple[Track, ...] = TRACK_PRIORITY


def compute_budget_snapshot(tracks_cfg: TracksConfig, plan: PlanConfig | None,
                            total_used: int, track_used: dict[str, int]) -> dict:
    weights = (plan or tracks_cfg).track_weights
    daily = min(MAX_DAILY_SIMULATIONS, tracks_cfg.daily_sim_limit, (plan or tracks_cfg).daily_sim_limit)
    reserve = tracks_cfg.reserve_sim_buffer
    automatic = max(0, daily - reserve)
    return {"effective_daily_limit": daily, "automatic_total_limit": automatic,
            "reserve_sim_buffer": reserve, "total_used": total_used,
            "total_remaining": max(0, automatic - total_used), "track_used": dict(track_used),
            "track_base_limits": {t: int(automatic * weights[t]) for t in TRACK_PRIORITY}}


def select_next_track(tracks_cfg: TracksConfig, plan: PlanConfig, *, total_used: int,
                      track_used: dict[str, int], pending_by_track: dict[str, int],
                      supported_tracks: tuple[str, ...] = SUPPORTED_WORKER_TRACKS,
                      preferred_track: str | None = None) -> tuple[str | None, int, bool]:
    snapshot = compute_budget_snapshot(tracks_cfg, plan, total_used, track_used)
    if not snapshot["total_remaining"]:
        return None, 0, False
    ready = [t for t in TRACK_PRIORITY if t in supported_tracks and t in plan.active_focus
             and (preferred_track is None or t == preferred_track) and pending_by_track.get(t, 0) > 0]
    for track in ready:
        cap = snapshot["track_base_limits"][track]
        if track_used.get(track, 0) < cap:
            return track, cap, False
    return (ready[0], snapshot["automatic_total_limit"], True) if ready else (None, 0, False)
