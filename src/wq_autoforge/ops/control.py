"""Shared local control plane for CLI, the dashboard and Commander."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Annotated, Literal
from zipfile import BadZipFile

from pydantic import Field

from ..brain.client import BrainClient, CaptchaReadGuard, CaptchaRequiredError
from ..brain.pnl_cache import paginated
from ..config import CommanderRefillConfig, Config, PlanConfig, Track, load_models_config, load_plan, load_tracks_config
from ..db.store import AutoforgeStore
from ..engine.refiller import CommanderRefiller
from ..engine.scheduler import MAX_DAILY_SIMULATIONS, compute_budget_snapshot
from ..engine.worker import _SCHEDULER_RUN_ID, notifier_for, pause_for_captcha
from ..filelock import atomic_write_json, file_lock
from ..gates.ast_corrector import inspect_expression
from ..gates.checks import near_pass_polish_summary, parse_alpha_checks
from ..gates.correlation import ProdCorrRateLimiter
from ..gates.webdata_prior import diagnose_dataset
from .account_ops import collect_account_ops
from .daily_brief import collect_daily_brief, list_active_themes, pyramid_targets, replenishment_tickets, save_daily_report
from .research_memory import build_research_memory
from .seed_input import SeedInput
from .genius_rank import (DISCLAIMER, analyze_cached_ranking, current_ny_season, fetch_genius_board,
                          identity_key, ny_now, parse_what_if, read_cached_genius_board, season_date)

_TRANSIENT_READ_HTTP = re.compile(r"^BRAIN (GET|OPTIONS) returned HTTP (429|5\d\d)$")
_RESEARCH_FAILURE_MARKERS = (
    "valueerror", "no candidate", "below pre-registered floor", "no expression",
    "quick sharpe", "exhausted", "registry", "unexpected execution error",
)

class PlanPatch(Config):
    daily_sim_limit: Annotated[int, Field(ge=1, le=MAX_DAILY_SIMULATIONS)] | None = None
    track_weights: dict | None = None
    active_focus: list[Track] | None = None
    notes: Annotated[str, Field(max_length=4000)] | None = None
    commander_refill: CommanderRefillConfig | None = None


class StatusChange(Config):
    status: Literal["RUNNING", "PAUSED", "STOPPED"]
    confirm_captcha_resolved: Annotated[bool, Field(strict=True)] = False


class SeedStatusChange(Config):
    status: Literal["PENDING", "DONE", "STUCK", "EXHAUSTED", "CANCELLED"]
    notes: Annotated[str, Field(max_length=4000)] | None = None


class CandidateStatusChange(Config):
    status: Literal["READY", "SUBMITTED", "DISCARDED"]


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
                yield CaptchaReadGuard(self.store, brain)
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
        throughput = self.store.simulation_throughput_stats(2)
        cooldown = ProdCorrRateLimiter(self.data / ".prod_corr.lock", self.data / ".prod_corr.json")
        def enrich_activity(activity):
            if isinstance(activity, dict) and activity.get("seed_id"):
                seed = self.store.get_idea_seed(activity["seed_id"])
                if seed:
                    activity = {**activity, **{
                        key: seed.get(key)
                        for key in ("region", "universe", "dataset_id", "pyramid_key", "theme_id")
                    }}
            return activity

        activity = enrich_activity(self.store.get_runtime_kv("worker_activity"))
        activities = [enrich_activity(row) for row in self.store.list_worker_activities()]
        models = load_models_config(self.config / "models.json")
        scout_role = models.roles.get("commander_scout") or models.roles.get("expand_variants")
        scout_models = [
            {"model": c.model, "provider": c.provider, "reasoning_effort": c.reasoning_effort}
            for c in (scout_role.candidates if scout_role else ())
        ]
        refill_status = {**CommanderRefiller.status_snapshot(self.store, plan), "available_scout_models": scout_models}
        waiting_rows = (self.store.list_batches(limit=50, status="INTERRUPTED")
                        + self.store.list_batches(limit=50, status="SUBMIT_UNKNOWN"))
        shelved_rows = (self.store.list_batches(limit=50, status="SHELVED")
                        + self.store.list_batches(limit=50, status="REMOTE_STALE"))
        now_ts = datetime.now(timezone.utc).timestamp()

        def _batch_brief(row):
            run = self.store.get_run(row["run_id"])
            seed = self.store.get_idea_seed(run["seed_id"]) if run and run.get("seed_id") else None
            age = max(0, round(now_ts - datetime.fromisoformat(row["updated_at"]).timestamp()))
            return {
                "batch_id": row["batch_id"], "status": row["status"], "phase": row["phase"],
                "sim_mode": row.get("sim_mode"), "expression_count": row.get("expression_count"),
                "updated_at": row["updated_at"], "age_seconds": age,
                "track": (seed or run or {}).get("track"), "region": (seed or run or {}).get("region"),
                "dataset_id": (seed or {}).get("dataset_id"), "seed_id": (seed or {}).get("seed_id"),
            }

        waiting_batches = [_batch_brief(r) for r in waiting_rows]
        shelved_batches = [_batch_brief(r) for r in shelved_rows]
        return {"status": self.store.get_runtime_status(), "worker_heartbeat": self.store.get_runtime_kv("worker_heartbeat"),
                "worker_activity": activity, "worker_activities": activities, "ny_date": day,
                "max_concurrent_multisim": tracks.max_concurrent_multisim,
                "running_multisim_count": throughput["running_multisim_count"],
                "throughput_2h": {
                    key: throughput[key]
                    for key in ("window_hours", "batch_count", "avg_batch_size", "total_simulations", "sims_per_hour")
                },
                "daily_sim_count": budget["total_used"], "daily_sim_limit": budget["effective_daily_limit"],
                "platform_budget_exhausted": self.store.platform_budget_exhausted(day),
                "automatic_theme_limit": budget["track_base_limits"]["theme"],
                "automatic_total_limit": budget["automatic_total_limit"],
                "reserve_sim_buffer": budget["reserve_sim_buffer"], "track_sim_counts": budget["track_used"],
                "track_base_limits": budget["track_base_limits"],
                "pyramid_batch_counter": self.store.get_runtime_kv("pyramid_batch_counter", 0),
                "latest_diversity_review": self.store.latest_diversity_review(),
                "replenishment_tickets": replenishment_tickets(self.store),
                "commander_refill_status": refill_status,
                "waiting_batches": waiting_batches,
                "shelved_batches": shelved_batches,
                "track_weights": plan.track_weights, "prod_corr_cooldown_remaining": cooldown.remaining(),
                "seed_counts": counts["seeds"], "candidate_counts": counts["candidates"],
                "latest_plan": plan.model_dump(mode="json")}

    def trigger_refill(self, *, backend: str | None = None, force: bool = True) -> dict:
        if self.store.get_runtime_status() == "PAUSED_CAPTCHA":
            raise CaptchaRequiredError()
        plan = load_plan(self.config / "plan.json")
        tracks = load_tracks_config(self.config / "tracks.json")
        models = load_models_config(self.config / "models.json")
        used = self.store.get_daily_sim_count(ny_now().date().isoformat())
        limit = compute_budget_snapshot(tracks, plan, used, {})["automatic_total_limit"]
        self.store.init_plan(plan.version, plan.model_dump(mode="json"))
        refiller = CommanderRefiller(self.root, self.store, brain_factory=self.brain_factory)
        try:
            result = refiller.maybe_refill(plan, tracks, models, total_used=used, automatic_limit=limit,
                                           backend_override=backend, force=force)
        except CaptchaRequiredError:
            if self.store.get_runtime_status() != "PAUSED_CAPTCHA":
                pause_for_captcha(self.store, self.notifier_factory(self.root))
            raise
        if result.get("reason") == "paused_captcha":
            raise CaptchaRequiredError()
        return result

    @staticmethod
    def _transient_stuck_reason(run):
        finish = run.get("finish_payload_json") or {}
        error = run.get("error_payload_json") or {}
        finish_reason = str(finish.get("reason") or "")
        error_name = str(error.get("error") or finish_reason)
        detail = str(error.get("detail") or "")
        match = _TRANSIENT_READ_HTTP.fullmatch(detail)
        if match:
            method, status = match.groups()
            status_group = "429" if status == "429" else "5xx"
            return f"brain_{method.lower()}_http_{status_group}"
        if error_name == "_BrainTransportError" or finish_reason == "_BrainTransportError":
            return "brain_transport"
        if error_name == "LLMError" or finish_reason == "LLMError":
            return "llm_error"
        if finish_reason == "NY automatic simulation budget exhausted":
            return "budget_exhausted"
        normalized = f"{finish_reason} {detail}".casefold()
        if run.get("run_status") == "INTERRUPTED" and not any(
            marker in normalized for marker in _RESEARCH_FAILURE_MARKERS
        ):
            return "interrupted_zero_batches"
        return None

    def requeue_transient_stuck(self, *, hours: int = 24, dry_run: bool = False) -> dict:
        if type(hours) is not int or hours < 1:
            raise ValueError("hours must be a positive integer")
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        reason_counts = {}
        matched = []
        for run in self.store.transient_stuck_candidates(since):
            if run.get("batch_count") != 0 or run.get("simulation_count") != 0:
                continue
            reason = self._transient_stuck_reason(run)
            if reason is None:
                continue
            matched.append((run["seed_id"], reason))
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        seed_ids = [seed_id for seed_id, _ in matched]
        if not dry_run:
            requeued = []
            for seed_id, _ in matched:
                if self.store.update_seed_status(seed_id, "PENDING", expected="STUCK"):
                    self.store.clear_seed_transient_retry(seed_id)
                    requeued.append(seed_id)
            seed_ids = requeued
            if requeued:
                self.store.log_event("STUCK_SEEDS_REQUEUED_TRANSIENT", {
                    "hours": hours, "count": len(requeued),
                    "reason_counts": reason_counts, "seed_ids": requeued,
                })
        return {
            "hours": hours, "dry_run": dry_run, "requeued": len(seed_ids),
            "reason_counts": reason_counts, "seed_ids": seed_ids,
        }

    def control_worker(self, change: StatusChange):
        self.store.set_runtime_status(change.status, confirm_captcha_resolved=change.confirm_captcha_resolved)
        self.store.log_event("WORKER_CONTROL", {"status": change.status})
        return {"status": change.status}

    def shelve_waiting_batches(self) -> dict:
        from ..engine.worker import AutoforgeWorker
        waiting = (self.store.list_batches(limit=None, status="INTERRUPTED")
                   + self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN"))
        shelved_ids, recovered_ids, cancelled_count = [], [], 0
        worker = AutoforgeWorker(self.root, store=self.store, brain_factory=self.brain_factory,
                                 notifier_factory=self.notifier_factory)
        if waiting:
            try:
                with self.read_brain() as brain:
                    for batch in waiting:
                        bid = batch["batch_id"]
                        loc = batch.get("location")
                        status = None
                        if loc:
                            try:
                                status = brain.check_simulation(loc).get("status")
                            except Exception:
                                status = None
                        if status == "COMPLETE":
                            if batch["phase"] != "SUPER" and batch.get("sim_mode", "FULL") == "FULL":
                                worker._recover_completed_full_batch(brain, batch)
                            self.store.update_batch(bid, "REMOTE_COMPLETE")
                            recovered_ids.append(bid)
                            continue
                        if loc and status in {"IN_PROGRESS", "PENDING", None} and hasattr(brain, "cancel_simulation"):
                            if brain.cancel_simulation(loc):
                                cancelled_count += 1
                        self.store.update_batch(bid, "SHELVED")
                        shelved_ids.append(bid)
            except CaptchaRequiredError:
                raise
            except Exception:
                for batch in waiting:
                    bid = batch["batch_id"]
                    if bid not in shelved_ids and bid not in recovered_ids:
                        self.store.update_batch(bid, "SHELVED")
                        shelved_ids.append(bid)
        self.store.remove_worker_activity(_SCHEDULER_RUN_ID)
        self.store.set_runtime_kv("waiting_remote_alert_batches", None)
        if shelved_ids or recovered_ids:
            self.store.log_event("WAITING_BATCHES_SHELVED", {
                "count": len(shelved_ids), "recovered": len(recovered_ids),
                "cancelled_remote": cancelled_count, "batch_ids": shelved_ids,
            })
        return {"shelved": len(shelved_ids), "recovered": len(recovered_ids),
                "cancelled_remote": cancelled_count, "batch_ids": shelved_ids}

    def retry_shelved_batches(self) -> dict:
        from ..engine.worker import AutoforgeWorker
        shelved = (self.store.list_batches(limit=None, status="SHELVED")
                   + self.store.list_batches(limit=None, status="REMOTE_STALE"))
        recovered_batches, requeued_seeds, cancelled_remote, still_running = [], [], 0, []
        worker = AutoforgeWorker(self.root, store=self.store, brain_factory=self.brain_factory,
                                 notifier_factory=self.notifier_factory)
        now_ts = datetime.now(timezone.utc).timestamp()
        with self.read_brain() as brain:
            for batch in shelved:
                bid = batch["batch_id"]
                loc = batch.get("location")
                status = None
                if loc:
                    try:
                        progress = brain.check_simulation(loc)
                        status = progress.get("status")
                    except Exception:
                        status = "CHECK_FAILED"
                if status == "COMPLETE":
                    if batch["phase"] != "SUPER" and batch.get("sim_mode", "FULL") == "FULL":
                        worker._recover_completed_full_batch(brain, batch)
                    self.store.update_batch(bid, "REMOTE_COMPLETE")
                    recovered_batches.append(bid)
                    continue
                if status in {"IN_PROGRESS", "PENDING"}:
                    created_age = now_ts - datetime.fromisoformat(batch["created_at"]).timestamp()
                    if created_age < 900:
                        still_running.append(bid)
                        continue
                    # Stuck >15m on BRAIN: cancel remote zombie slot first so re-queued seed runs cleanly.
                    if loc and hasattr(brain, "cancel_simulation") and brain.cancel_simulation(loc):
                        cancelled_remote += 1
                run = self.store.get_run(batch["run_id"])
                seed_id = run.get("seed_id") if run else None
                if seed_id and seed_id not in requeued_seeds:
                    seed = self.store.get_idea_seed(seed_id)
                    if seed and seed["status"] == "STUCK":
                        with self.store._connection() as db:
                            db.execute(
                                "UPDATE simulations SET status='CANCELLED' WHERE batch_id=? AND status='RESERVED' AND alpha_id IS NULL",
                                (bid,),
                            )
                        self.store.update_seed_status(seed_id, "PENDING", expected="STUCK")
                        requeued_seeds.append(seed_id)
                self.store.update_batch(bid, "RETRIED")
        self.store.log_event("SHELVED_BATCHES_REVIEWED", {
            "recovered": len(recovered_batches), "requeued_seeds": len(requeued_seeds),
            "cancelled_remote": cancelled_remote, "still_running": len(still_running),
        })
        return {"recovered": len(recovered_batches), "requeued_seeds": len(requeued_seeds),
                "cancelled_remote": cancelled_remote, "still_running": len(still_running)}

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
        return self.store.get_idea_seed(seed.enqueue(self.store, source=source))

    def mark_candidate(self, alpha_id, status):
        self.store.update_candidate_status(alpha_id, status)
        self.store.log_event("CANDIDATE_STATUS", {"alpha_id": alpha_id, "status": status})
        return self.store.get_candidate(alpha_id)

    def polish_alpha(self, alpha_id: str, *, track: Track | None = None, dataset_id: str = "") -> dict:
        if self.store.research_blocked(alpha_id):
            raise ValueError("Rejected candidate cannot be polished")
        candidate = self.store.get_candidate(alpha_id)
        with self.read_brain() as brain:
            alpha = brain.get_alpha_details(alpha_id)
            settings = alpha.get("settings") or {}
            expr = ((alpha.get("regular") or {}).get("code") or (candidate or {}).get("expression") or "").strip()
            if not expr:
                raise ValueError("Alpha does not have a regular expression to polish")
            region = (candidate or {}).get("region") or settings.get("region") or ""
            universe = (candidate or {}).get("universe") or settings.get("universe") or ""
            delay = (candidate or {}).get("delay") if candidate is not None else settings.get("delay", 1)
            resolved_dataset = dataset_id or (candidate or {}).get("dataset_id") or ""
            if not resolved_dataset:
                insp = inspect_expression(expr)
                ops = set(insp.operators_used) | {"industry", "subindustry", "sector", "market", "exchange", "country", "nan", "true", "false"}
                tokens = [tok for tok in dict.fromkeys(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr))
                          if tok not in ops and not tok.isdigit()]
                for field in tokens[:6]:
                    rows = (brain.get_datafields(region, universe, delay, search=field, limit=10) or {}).get("results") or []
                    for row in rows:
                        if row.get("id") == field:
                            ds = row.get("dataset")
                            resolved_dataset = ds.get("id") if isinstance(ds, dict) else (ds or "")
                            if resolved_dataset:
                                break
                    if resolved_dataset:
                        break
        if not resolved_dataset:
            raise ValueError("Could not resolve dataset_id for alpha; pass --dataset-id explicitly")
        parsed = parse_alpha_checks(alpha)
        resolved_track = track or ((candidate or {}).get("track") if (candidate or {}).get("track") in {"theme", "pyramid"} else None)
        if resolved_track is None:
            checks = (alpha.get("is") or {}).get("checks") or []
            resolved_track = "pyramid" if any(c.get("name") == "MATCHES_PYRAMID" and c.get("result") == "PASS" for c in checks) else "theme"
        metrics = alpha.get("is") or {}
        sharpe = metrics.get("sharpe")
        fit = metrics.get("fitness")
        gaps = near_pass_polish_summary(alpha, parsed) or "improve fitness, 2Y Sharpe, margin and risk-neutralized stability"
        seed = SeedInput.model_validate({
            "track": resolved_track, "region": region, "universe": universe, "delay": delay,
            "dataset_id": resolved_dataset, "priority": 88,
            "theme_id": (candidate or {}).get("theme_id") or "",
            "pyramid_key": (candidate or {}).get("pyramid_key") or "",
            "hypothesis": (
                f"MANUAL POLISH {alpha_id} (Sharpe {sharpe}, Fit {fit}, 2Y {parsed.two_year_sharpe}, "
                f"hard_fail={parsed.hard_fail_ra_count}): fix [{gaps}] while preserving core alpha edge."
            )[:1800],
            "prototype_expressions": [expr],
            "stop_criteria": {"quick": False, "polish_of": alpha_id},
            "notes": f"Manual polish for {alpha_id}",
        })
        created = self.add_seed(seed, source="manual_polish")
        self.store.log_event("MANUAL_POLISH_ENQUEUED", {"alpha_id": alpha_id, "seed_id": created["seed_id"],
                                                        "track": resolved_track, "gaps": gaps})
        return created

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
