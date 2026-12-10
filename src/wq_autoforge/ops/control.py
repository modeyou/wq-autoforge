"""Shared local control plane for CLI, the dashboard and Commander."""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4
from zipfile import BadZipFile

from pydantic import Field, StringConstraints, model_validator

from ..brain.client import BrainClient, CaptchaRequiredError
from ..brain.pnl_cache import paginated
from ..config import Config, PlanConfig, Track, load_plan, load_tracks_config
from ..db.store import AutoforgeStore
from ..engine.scheduler import compute_budget_snapshot
from ..engine.worker import notifier_for, pause_for_captcha
from ..filelock import atomic_write_json, file_lock
from ..gates.correlation import ProdCorrRateLimiter
from ..gates.webdata_prior import diagnose_dataset
from .account_ops import collect_account_ops
from .daily_brief import collect_daily_brief, list_active_themes, pyramid_targets, replenishment_tickets, save_daily_report
from .research_memory import build_research_memory
from .genius_rank import (DISCLAIMER, analyze_cached_ranking, current_ny_season, fetch_genius_board,
                          identity_key, ny_now, parse_what_if, read_cached_genius_board, season_date)

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_.:-]{1,100}$")]
Expression = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SeedInput(Config):
    track: Track = "theme"
    region: Identifier
    universe: Identifier
    delay: Annotated[int, Field(ge=0, le=1)] = 1
    dataset_id: Identifier | Literal[""] = ""
    hypothesis: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    prototype_expressions: Annotated[list[Expression], Field(max_length=24)]
    priority: Annotated[int, Field(ge=0, le=100)] = 80
    theme_id: Identifier | Literal[""] = ""
    pyramid_key: Identifier | Literal[""] = ""
    stop_criteria: dict = Field(default_factory=dict)
    notes: Annotated[str, Field(max_length=4000)] = ""

    @model_validator(mode="after")
    def validate_scope(self):
        if self.track != "super_alpha" and not self.dataset_id:
            raise ValueError("dataset_id is required for Theme and Pyramid")
        if self.track == "super_alpha" and self.region.upper() == "ALL":
            raise ValueError("SUPER does not support region=ALL")
        return self


class PlanPatch(Config):
    daily_sim_limit: Annotated[int, Field(ge=1, le=4000)] | None = None
    track_weights: dict | None = None
    active_focus: list[Track] | None = None
    notes: Annotated[str, Field(max_length=4000)] | None = None


class StatusChange(Config):
    status: Literal["RUNNING", "PAUSED", "STOPPED"]
    confirm_captcha_resolved: Annotated[bool, Field(strict=True)] = False


class SeedStatusChange(Config):
    status: Literal["PENDING", "DONE", "STUCK", "EXHAUSTED", "CANCELLED"]
    notes: Annotated[str, Field(max_length=4000)] | None = None


class CandidateStatusChange(Config):
    status: Literal["READY", "SUBMITTED", "DISCARDED"]


class _ReadGuard:
    def __init__(self, store, brain):
        self.store = store
        self.brain = brain

    def __getattr__(self, name):
        method = getattr(self.brain, name)

        def guarded(*args, **kwargs):
            if self.store.get_runtime_status() == "PAUSED_CAPTCHA":
                raise CaptchaRequiredError()
            return method(*args, **kwargs)

        return guarded


class ControlService:
    def __init__(self, root_dir=Path("."), *, brain_factory=BrainClient, notifier_factory=notifier_for):
        self.root = Path(root_dir).resolve()
        self.data = self.root / "data"
        self.config = self.root / "config"
        self.reports = self.root / "reports"
        self.store = AutoforgeStore(self.data / "autoforge.sqlite")
        self.brain_factory, self.notifier_factory = brain_factory, notifier_factory

    @contextmanager
    def read_brain(self):
        if self.store.get_runtime_status() == "PAUSED_CAPTCHA":
            raise CaptchaRequiredError()
        try:
            with self.brain_factory(data_dir=self.data) as brain:
                yield _ReadGuard(self.store, brain)
        except CaptchaRequiredError:
            if self.store.get_runtime_status() != "PAUSED_CAPTCHA":
                pause_for_captcha(self.store, self.notifier_factory(self.root))
            raise

    def overview(self):
        plan = load_plan(self.config / "plan.json")
        tracks = load_tracks_config(self.config / "tracks.json")
        day = ny_now().date().isoformat()
        counts = self.store.status_counts()
        budget = compute_budget_snapshot(tracks, plan, self.store.get_daily_sim_count(day),
                                         self.store.get_all_track_daily_sim_counts(day))
        cooldown = ProdCorrRateLimiter(self.data / ".prod_corr.lock", self.data / ".prod_corr.json")
        activity = self.store.get_runtime_kv("worker_activity")
        if isinstance(activity, dict) and activity.get("seed_id"):
            seed = self.store.get_idea_seed(activity["seed_id"])
            if seed:
                activity = {**activity, **{k: seed.get(k) for k in ("region", "universe", "dataset_id", "pyramid_key", "theme_id")}}
        return {"status": self.store.get_runtime_status(), "worker_heartbeat": self.store.get_runtime_kv("worker_heartbeat"),
                "worker_activity": activity, "ny_date": day,
                "daily_sim_count": budget["total_used"], "daily_sim_limit": budget["effective_daily_limit"],
                "automatic_theme_limit": budget["track_base_limits"]["theme"],
                "automatic_total_limit": budget["automatic_total_limit"],
                "reserve_sim_buffer": budget["reserve_sim_buffer"], "track_sim_counts": budget["track_used"],
                "track_base_limits": budget["track_base_limits"],
                "pyramid_batch_counter": self.store.get_runtime_kv("pyramid_batch_counter", 0),
                "latest_diversity_review": self.store.latest_diversity_review(),
                "replenishment_tickets": replenishment_tickets(self.store),
                "track_weights": plan.track_weights, "prod_corr_cooldown_remaining": cooldown.remaining(),
                "seed_counts": counts["seeds"], "candidate_counts": counts["candidates"],
                "latest_plan": plan.model_dump(mode="json")}

    def control_worker(self, change: StatusChange):
        self.store.set_runtime_status(change.status, confirm_captcha_resolved=change.confirm_captcha_resolved)
        self.store.log_event("WORKER_CONTROL", {"status": change.status})
        return {"status": change.status}

    def update_plan(self, change: PlanPatch, *, source):
        path = self.config / "plan.json"
        with file_lock(path.with_suffix(".lock")):
            old = load_plan(path)
            stamp = datetime.now(timezone.utc)
            changes = change.model_dump(exclude_none=True)
            if not changes:
                return old.model_dump(mode="json")
            plan = PlanConfig.model_validate({**old.model_dump(), **changes, "version": stamp.isoformat(), "updated_at": stamp})
            payload = plan.model_dump(mode="json")
            atomic_write_json(path, payload)
            self.store.record_plan(plan.version, payload, source)
        self.store.log_event("PLAN_UPDATED", {"version": plan.version, "source": source})
        return payload

    def add_seed(self, seed: SeedInput, *, source):
        fields = seed.model_dump(exclude={"prototype_expressions", "stop_criteria"})
        seed_id = uuid4().hex
        self.store.upsert_idea_seed(seed_id=seed_id, **fields, prototype_expressions_json=seed.prototype_expressions,
                                    stop_criteria_json=seed.stop_criteria, created_by=source)
        return self.store.get_idea_seed(seed_id)

    def mark_candidate(self, alpha_id, status):
        self.store.update_candidate_status(alpha_id, status)
        self.store.log_event("CANDIDATE_STATUS", {"alpha_id": alpha_id, "status": status})
        return self.store.get_candidate(alpha_id)

    def genius_rank(self, *, what_if="", season="", refresh=False, cache_only=True):
        season = season or current_ny_season()
        season_date(season)
        changes = parse_what_if(what_if)
        cache = self.data / "genius_cache"
        if refresh or not cache_only:
            with self.read_brain() as brain:
                key = identity_key(brain.get_self_id())
                board = fetch_genius_board(brain, season, cache_dir=cache, refresh=refresh)
            self.store.set_runtime_kv("genius_self_key", key)
        else:
            board = read_cached_genius_board(season, cache)
            key = self.store.get_runtime_kv("genius_self_key")
        if board is None:
            return {"season": season, "status": "cache_missing", "disclaimer": DISCLAIMER}
        return analyze_cached_ranking(board, key, season=season, what_if=changes)

    def daily_brief(self, refresh_genius=False):
        with self.read_brain() as brain:
            return collect_daily_brief(self.store, brain, load_tracks_config(self.config / "tracks.json"),
                                       refresh_genius=refresh_genius)

    def account_ops(self):
        with self.read_brain() as brain:
            return collect_account_ops(brain)

    def research_memory(self, limit_runs: int = 50):
        return build_research_memory(self.store, limit_runs=limit_runs)

    def list_themes(self):
        with self.read_brain() as brain:
            return list_active_themes(brain)

    def pyramid_targets(self, season: str = "") -> dict:
        season = season or current_ny_season()
        season_date(season)
        tracks = load_tracks_config(self.config / "tracks.json")
        with self.read_brain() as brain:
            return pyramid_targets(brain, season, tracks.pyramid.pyramid_complete_count)

    def dataset_brief(self, region, universe, delay, dataset_id, theme_only=True):
        with self.read_brain() as brain:
            rows = list(paginated(lambda **page: brain.get_datafields(
                region, universe, delay, dataset_id=dataset_id, theme="true" if theme_only else None, **page)))
        cfg = load_tracks_config(self.config / "tracks.json")
        archive = self.root / cfg.webdata_zip_path
        prior, reason = None, "archive_missing"
        if archive.is_file():
            try:
                data = diagnose_dataset(archive, region, delay, dataset_id, universe=universe)
                prior = {k: data[k] for k in ("profile", "community", "novel_neuts", "flags", "cadences")}
                live = {row.get("id") for row in rows}
                prior["fields"] = [{k: row[k] for k in ("field", "flags", "window_floor", "cov_mean_recent")}
                                   for row in data["fields"] if row["field"] in live][:50]
                reason = None
            except (OSError, BadZipFile, ValueError, KeyError) as exc:
                reason = type(exc).__name__
        rows.sort(key=lambda r: (r.get("alphaCount") is None, r.get("alphaCount") or 0, r.get("id") or ""))
        return {"dataset_id": dataset_id, "region": region, "universe": universe, "delay": delay,
                "theme_only": theme_only, "live_field_count": len(rows),
                "fields": [{k: row.get(k) for k in ("id", "type", "alphaCount", "coverage", "underutilized")}
                           for row in rows[:50]], "webdata": prior, "webdata_unavailable_reason": reason}

    def save_report(self, report_date, markdown_body, summary, send_feishu):
        return save_daily_report(self.store, self.reports, report_date, markdown_body, summary,
                                 notifier=self.notifier_factory(self.root) if send_feishu else None,
                                 send_feishu=send_feishu)

    def report(self, report_date):
        row = self.store.get_daily_report(report_date)
        if row is None:
            raise KeyError(report_date)
        base = self.reports.resolve()
        path = (base / f"{report_date}.md").resolve()
        if path.parent != base or not path.is_file():
            raise KeyError(report_date)
        return {**row, "markdown": path.read_text(encoding="utf-8")}
