"""Single workspace worker with hot configuration and a durable CAPTCHA stop."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from threading import Lock
import time

from ..brain.client import BrainClient, BrainError, BrainHTTPError, CaptchaRequiredError
from ..brain.pnl_cache import LocalOSPoolCache
from ..config import load_models_config, load_notify_config, load_plan, load_tracks_config
from ..db.store import AutoforgeStore
from ..filelock import file_lock
from ..gates.checks import check_evidence, near_pass_polish_summary, parse_alpha_checks, signal_evidence
from ..llm.router import LLMRouter
from ..notify.feishu import FeishuError, FeishuNotifier
from ..ops.genius_rank import ny_now
from ..tracks._common import _enqueue_polish_seed, _fingerprint, _metrics
from ..tracks.pyramid_track import PyramidTrackRunner
from ..tracks.super_alpha_track import SuperAlphaTrackRunner
from ..tracks.theme_track import ThemeTrackRunner
from .concurrency import SimulationGate
from .refiller import CommanderRefiller
from .scheduler import SUPPORTED_WORKER_TRACKS, compute_budget_snapshot, select_next_track

_SCHEDULER_RUN_ID = "worker:scheduler"


def notifier_for(root):
    cfg = load_notify_config(Path(root) / "config/notify.json")
    return FeishuNotifier(cfg.feishu_webhook_url.get_secret_value(), cfg.feishu_secret.get_secret_value(), cfg.enabled)


def pause_for_captcha(store, notifier):
    store.set_runtime_status("PAUSED_CAPTCHA")
    store.log_event("BRAIN_CAPTCHA", {"action": "human_verification_required"}, level="ERROR")
    if notifier is not None:
        try:
            notifier.send_card("BRAIN 验证暂停", "Worker 已停止 BRAIN 操作。请在平台人工完成验证后再恢复。", "red")
        except FeishuError as exc:
            store.log_event("FEISHU_FAILED", {"kind": "captcha", "error": str(exc)}, level="WARNING")


class AutoforgeWorker:
    def __init__(self, root_dir=Path("."), *, store=None, brain_factory=BrainClient,
                 router_factory=LLMRouter, notifier_factory=notifier_for, sleep_fn=time.sleep):
        self.root = Path(root_dir).resolve()
        self.data = self.root / "data"
        self.store = store or AutoforgeStore(self.data / "autoforge.sqlite")
        self.brain_factory, self.router_factory = brain_factory, router_factory
        self.notifier_factory, self.sleep = notifier_factory, sleep_fn
        self.config = self.root / "config"
        self.pnl = LocalOSPoolCache(self.data / "pnl_cache")
        self.sim_gate = SimulationGate(1)
        self._llm_circuit: dict[tuple[str, str], float] = {}
        self._llm_circuit_lock = Lock()
        self.refiller = CommanderRefiller(self.root, self.store, brain_factory=self.brain_factory,
                                          router_factory=self.router_factory, llm_circuit=self._llm_circuit,
                                          circuit_lock=self._llm_circuit_lock)

    @contextmanager
    def _lease(self):
        with file_lock(self.data / ".worker.lock", timeout=0):
            self.store.recover_interrupted_runs()
            self.store.clear_worker_activities()
            yield

    def _limit(self):
        tracks, plan = load_tracks_config(self.config / "tracks.json"), load_plan(self.config / "plan.json")
        return compute_budget_snapshot(tracks, plan, 0, {})["automatic_total_limit"]

    def _low_ammo(self, notifier, track, count):
        now = time.time()
        key = "last_low_ammo_alert" if track == "theme" else f"last_low_ammo_alert:{track}"
        last = self.store.get_runtime_kv(key)
        if count >= 3 or last is not None and now - last < 6 * 3600:
            return
        self.store.set_runtime_kv(key, now)
        self.store.log_event("LOW_AMMO", {f"pending_{track}_seeds": count}, level="WARNING", track=track)
        try:
            if notifier is not None:
                label = {"theme": "主题", "pyramid": "金字塔", "super_alpha": "SuperAlpha"}[track]
                notifier.send_card(f"{label}弹药不足", f"当前有 {count} 条待处理{label}种子。", "orange")
        except FeishuError as exc:
            self.store.log_event("FEISHU_FAILED", {"kind": "low_ammo", "error": str(exc)}, level="WARNING")

    def _mark_budget_exhausted(self, day, count, limit):
        if self.store.mark_local_budget_exhausted(day, limit):
            self.store.log_event("DAILY_BUDGET_EXHAUSTED", {"ny_date": day, "count": count, "limit": limit})

    def _unresolved_batches(self, notifier):
        interrupted = self.store.list_batches(limit=None, status="INTERRUPTED")
        unknown = self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN")
        stale_seconds = 1800
        for batch in unknown[:]:
            if time.time() - datetime.fromisoformat(batch["updated_at"]).timestamp() >= stale_seconds:
                self.store.update_batch(batch["batch_id"], "UNVERIFIED")
                self.store.log_event("BATCH_SUBMISSION_UNVERIFIED", {"batch_id": batch["batch_id"]}, level="WARNING")
                unknown.remove(batch)
        if not interrupted:
            return len(unknown)
        try:
            with self.brain_factory(data_dir=self.data) as brain:
                for batch in interrupted[:]:
                    if self.store.get_runtime_status() != "RUNNING":
                        break
                    try:
                        progress = brain.check_simulation(batch["location"])
                        status = progress.get("status")
                        if (batch["phase"] == "SUPER" and status not in {"ERROR", "CANCELLED", "FAIL", "FAILED"}
                                and isinstance(aid := progress.get("alpha"), str) and aid):
                            self.store.record_super_simulation_result(batch["batch_id"], aid)
                            interrupted.remove(batch)
                            continue
                    except BrainHTTPError as exc:
                        if exc.status_code != 404:
                            raise
                        status = "NOT_FOUND"
                    if status in {"COMPLETE", "ERROR", "CANCELLED", "FAIL", "FAILED", "NOT_FOUND"}:
                        if status == "COMPLETE" and batch["phase"] != "SUPER" and batch.get("sim_mode", "FULL") == "FULL":
                            self._recover_completed_full_batch(brain, batch)
                        self.store.update_batch(batch["batch_id"], "REMOTE_" + status)
                        self.store.log_event("INTERRUPTED_BATCH_RESOLVED",
                                             {"batch_id": batch["batch_id"], "remote_status": status})
                        interrupted.remove(batch)
                    else:
                        age = time.time() - datetime.fromisoformat(batch["updated_at"]).timestamp()
                        if age >= stale_seconds:
                            cancelled = bool(batch.get("location") and hasattr(brain, "cancel_simulation")
                                             and brain.cancel_simulation(batch["location"]))
                            self.store.update_batch(batch["batch_id"], "REMOTE_STALE")
                            self.store.log_event(
                                "INTERRUPTED_BATCH_STALE",
                                {"batch_id": batch["batch_id"], "remote_status": status,
                                 "age_seconds": round(age, 1), "cancelled_remote": cancelled},
                                level="WARNING",
                            )
                            interrupted.remove(batch)
        except CaptchaRequiredError:
            pause_for_captcha(self.store, notifier)
        remaining = interrupted + unknown
        if remaining:
            oldest = min(remaining, key=lambda b: datetime.fromisoformat(b["updated_at"]).timestamp())
            oldest_ts = datetime.fromisoformat(oldest["updated_at"]).timestamp()
            waiting_s = max(0.0, time.time() - oldest_ts)
            if waiting_s >= 600:
                alert_key = sorted(b["batch_id"] for b in remaining)
                if self.store.get_runtime_kv("waiting_remote_alert_batches") != alert_key:
                    self.store.set_runtime_kv("waiting_remote_alert_batches", alert_key)
                    self.store.log_event(
                        "WAITING_REMOTE_ALERT",
                        {"unresolved_batches": len(remaining), "waiting_seconds": round(waiting_s, 1),
                         "batch_ids": alert_key},
                        level="WARNING",
                    )
                    if notifier is not None:
                        try:
                            mins = int(waiting_s // 60)
                            notifier.send_card(
                                "远端批次卡顿提醒 (>10分钟)",
                                f"当前有 {len(remaining)} 个远端批次已等待 {mins} 分钟（30 分钟将自动搁置放行）。"
                                f"可在 Web 指挥舱点击「搁置卡住批次并继续其他」，卡住批次会保留供以后再试。",
                                "orange",
                            )
                        except FeishuError as exc:
                            self.store.log_event("FEISHU_FAILED", {"kind": "waiting_remote", "error": str(exc)},
                                                 level="WARNING")
        return len(remaining)

    def _recover_completed_full_batch(self, brain, batch):
        location = batch.get("location")
        if not location:
            return
        try:
            children = brain.fetch_multi_simulation_result(location)
        except CaptchaRequiredError:
            raise
        except (BrainError, ValueError, TypeError):
            return
        if not isinstance(children, list):
            return
        settings = batch.get("settings_json") or {}
        recovered = []
        for child in children:
            if not isinstance(child, dict) or not isinstance(alpha := child.get("alpha"), dict):
                continue
            aid = alpha.get("id")
            expr = (alpha.get("regular") or {}).get("code") or child.get("regular")
            if not isinstance(aid, str) or not aid or not isinstance(expr, str) or not expr:
                continue
            fp = _fingerprint(expr, settings, "FULL")
            checks = parse_alpha_checks(alpha)
            summary = signal_evidence(alpha, checks)
            metrics = _metrics(alpha)
            check_rows = check_evidence(aid, (alpha.get("is") or {}).get("checks") or [])
            payload = dict(
                alpha_id=aid, status="COMPLETE", **metrics, two_year_sharpe=checks.two_year_sharpe,
                operator_count=checks.operator_count, single_dataset=int(checks.single_dataset),
                failed_ra_count=checks.failed_ra_count if checks.checks_available else None,
                failed_ppa_count=checks.failed_ppa_count if checks.checks_available else None,
                matches_themes=int(checks.matches_themes), risk_neut_json=checks.risk_neutralized,
                raw_summary_json={"recovered": True, **summary},
            )
            existing = self.store.get_simulation(fp)
            if existing is None:
                self.store.record_simulation(
                    run_id=batch["run_id"], batch_id=batch["batch_id"], fingerprint=fp,
                    expression=expr, settings_json=settings, **payload,
                )
                for row in check_rows:
                    self.store.record_check(**row)
            elif existing["status"] != "COMPLETE":
                self.store.finish_simulation(fp, payload, check_rows)
            else:
                continue
            if self.store.research_blocked(aid) or self.store.get_candidate(aid):
                continue
            if summary["signal_anomalies"]:
                self.store.log_event("ANOMALOUS_SIGNAL_VETOED", {
                    "alpha_id": aid, "phase": "RECOVERY", "triggers": summary["signal_anomalies"],
                }, level="WARNING", run_id=batch["run_id"])
                continue
            recovered.append((aid, expr, alpha, checks))
        if not recovered:
            return
        best = max(recovered, key=lambda r: (r[3].hard_fail_ra_count == 0, abs(_metrics(r[2])["sharpe"] or 0)))
        polish_seed_id = None
        if gaps := near_pass_polish_summary(best[2], best[3]):
            run = self.store.get_run(batch["run_id"])
            parent_seed = self.store.get_idea_seed(run["seed_id"]) if run and run.get("seed_id") else None
            if parent_seed:
                polish_seed_id = _enqueue_polish_seed(
                    self.store, parent_seed, alpha_id=best[0], expr=best[1], alpha=best[2],
                    checks=best[3], gap_summary=gaps, source="recovery_polish", priority=82,
                )
        review_ids = []
        for aid, expr, alpha, checks in recovered:
            if not checks.ra_available or checks.ra_pending or checks.hard_fail_ra_count != 0:
                continue
            failed = [row for row in checks.failed_items if row.get("failed_ra") or row.get("failed_ppa")]
            if failed:
                continue
            review = {
                "alpha_id": aid, "expression": expr, "metrics": _metrics(alpha),
                "two_year_sharpe": checks.two_year_sharpe, "hard_fail_ra_count": checks.hard_fail_ra_count,
                "failed_ppa_count": checks.failed_ppa_count, "priority": 90,
                "required_action": "deterministic_regate_and_candidate_intake",
            }
            self.store.log_event(
                "RECOVERED_CANDIDATE_REVIEW_PENDING", review,
                level="WARNING", track=(self.store.get_run(batch["run_id"]) or {}).get("track"),
                run_id=batch["run_id"],
            )
            review_ids.append(aid)
        self.store.log_event("INTERRUPTED_BATCH_RECOVERED", {
            "batch_id": batch["batch_id"], "recovered_count": len(recovered),
            "best_alpha_id": best[0], "polish_seed_id": polish_seed_id,
            "candidate_review_ids": review_ids,
        })

    def _cycle(self, seed_id=None, track_filter=None, *, skip_unresolved_check: bool = False,
               allow_refill: bool = True):
        self.store.set_runtime_kv("worker_heartbeat", datetime.now(timezone.utc).isoformat())
        state = self.store.get_runtime_status()
        if state != "RUNNING":
            return {"status": state}
        tracks = load_tracks_config(self.config / "tracks.json")
        plan = load_plan(self.config / "plan.json")
        models = load_models_config(self.config / "models.json")
        self.sim_gate.configure(tracks.max_concurrent_multisim)
        notifier = self.notifier_factory(self.root)
        self.store.init_plan(plan.version, plan.model_dump(mode="json"))
        if not skip_unresolved_check:
            unresolved = self._unresolved_batches(notifier)
            self.sim_gate.set_external_slots(unresolved)
            if self.store.get_runtime_status() != "RUNNING":
                return {"status": self.store.get_runtime_status()}
            if unresolved:
                waiting = (self.store.list_batches(limit=None, status="INTERRUPTED")
                           + self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN"))
                oldest_iso = min((b["updated_at"] for b in waiting), default=datetime.now(timezone.utc).isoformat())
                waiting_s = max(0.0, time.time() - datetime.fromisoformat(oldest_iso).timestamp())
                self.store.update_worker_activity(_SCHEDULER_RUN_ID, {
                    "phase": "WAITING_REMOTE",
                    "unresolved_batches": unresolved,
                    "waiting_since": oldest_iso,
                    "waiting_seconds": round(waiting_s),
                    "stale_timeout_seconds": 1800,
                })
                return {"status": "WAITING_REMOTE", "unresolved_batches": unresolved}
        day = ny_now().date().isoformat()
        count = self.store.get_daily_sim_count(day)
        track_used = self.store.get_all_track_daily_sim_counts(day)
        snapshot = compute_budget_snapshot(tracks, plan, count, track_used)
        limit = snapshot["automatic_total_limit"]
        if self.store.platform_budget_exhausted(day):
            return {"status": "BUDGET_EXHAUSTED", "ny_date": day, "count": count, "source": "platform"}
        if count >= limit:
            self._mark_budget_exhausted(day, count, limit)
            return {"status": "BUDGET_EXHAUSTED", "ny_date": day, "count": count, "limit": limit}
        if seed_id is None and allow_refill:
            try:
                self.refiller.maybe_refill(plan, tracks, models, total_used=count, automatic_limit=limit)
            except CaptchaRequiredError:
                raise
            except Exception as exc:
                self.store.log_event("COMMANDER_REFILL_ERROR", {"error": type(exc).__name__,
                                                               "plan_version": plan.version}, level="WARNING")
            if (state := self.store.get_runtime_status()) != "RUNNING":
                return {"status": state}
        pending = {}
        for track in SUPPORTED_WORKER_TRACKS:
            if track in plan.active_focus:
                pending[track] = len(self.store.list_idea_seeds("PENDING", track, limit=3))
                self._low_ammo(notifier, track, pending[track])
        seed_id = seed_id or None
        overflow = False
        if seed_id:
            candidate = self.store.get_idea_seed(seed_id)
            if (candidate is None or candidate["track"] not in SUPPORTED_WORKER_TRACKS
                    or candidate["status"] != "PENDING" or track_filter not in {None, candidate["track"]}):
                return {"status": "IDLE", "reason": "seed_unavailable"}
            selected, track_cap = candidate["track"], limit
        else:
            selected, track_cap, overflow = select_next_track(
                tracks, plan, total_used=count, track_used=track_used, pending_by_track=pending,
                preferred_track=track_filter)
            if selected is None:
                return {"status": "IDLE", "reason": "no_eligible_pending_seeds"}
        seed = self.store.claim_next_pending_seed((selected,), seed_id=seed_id)
        if seed is None:
            return {"status": "IDLE", "reason": "seed_unavailable" if seed_id else "no_pending_seeds"}
        if overflow:
            self.store.log_event("BUDGET_OVERFLOW", {"track": selected, "ny_date": day, "track_cap": track_cap},
                                 track=selected)
        try:
            with ExitStack() as scopes:
                brain = scopes.enter_context(self.brain_factory(data_dir=self.data))
                router_kwargs = {"on_fallback": lambda data: self.store.log_event("LLM_FALLBACK", data, level="WARNING")}
                if self.router_factory is LLMRouter:
                    router_kwargs["circuit_state"] = self._llm_circuit
                    router_kwargs["circuit_lock"] = self._llm_circuit_lock
                router = None if selected == "super_alpha" else scopes.enter_context(
                    self.router_factory(models, **router_kwargs)
                )
                args = (self.store, brain, router, tracks, notifier, self.pnl)
                if selected == "theme":
                    runner = ThemeTrackRunner(*args, plan=plan, root_dir=self.root, budget_limit=self._limit,
                                              track_budget_limit=lambda: track_cap, sim_gate=self.sim_gate)
                elif selected == "pyramid":
                    runner = PyramidTrackRunner(*args, plan=plan, root_dir=self.root,
                                                total_budget_limit=limit, track_budget_limit=track_cap,
                                                sim_gate=self.sim_gate)
                else:
                    runner = SuperAlphaTrackRunner(*args, plan=plan, root_dir=self.root,
                                                   total_budget_limit=limit, track_budget_limit=track_cap,
                                                   sim_gate=self.sim_gate)
                return runner.run_seed(seed, sleep_fn=self.sleep)
        except CaptchaRequiredError:
            pause_for_captcha(self.store, notifier)
            return {"status": "PAUSED_CAPTCHA", "seed_id": seed["seed_id"]}
        except Exception:
            self.store.update_seed_status(seed["seed_id"], "STUCK", expected="RUNNING")
            raise

    def _run_cycle(self, seed_id=None, track_filter=None, *, skip_unresolved_check: bool = False,
                   allow_refill: bool = True):
        try:
            return self._cycle(seed_id, track_filter=track_filter, skip_unresolved_check=skip_unresolved_check,
                               allow_refill=allow_refill)
        except CaptchaRequiredError:
            if self.store.get_runtime_status() != "PAUSED_CAPTCHA":
                pause_for_captcha(self.store, self.notifier_factory(self.root))
            return {"status": "PAUSED_CAPTCHA"}

    def run_once(self, seed_id: str | None = None, track: str | None = None) -> dict:
        with self._lease():
            return self._run_cycle(seed_id, track_filter=track)

    @staticmethod
    def pipeline_worker_limit(max_slots: int) -> int:
        return min(16, max(1, max_slots) * 2)

    def _background_refill(self, plan, tracks, models, *, total_used, automatic_limit):
        try:
            return self.refiller.maybe_refill(
                plan, tracks, models, total_used=total_used, automatic_limit=automatic_limit,
            )
        except CaptchaRequiredError:
            pause_for_captcha(self.store, self.notifier_factory(self.root))
            return {"status": "PAUSED_CAPTCHA"}
        except Exception as exc:
            self.store.log_event(
                "COMMANDER_REFILL_ERROR",
                {"error": type(exc).__name__, "plan_version": plan.version},
                level="WARNING",
            )
            return {"status": "ERROR", "error": type(exc).__name__}

    def run_forever(self, poll_interval: float = 15.0):
        if not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Worker poll interval must be positive and finite")
        with self._lease():
            tracks_cfg = load_tracks_config(self.config / "tracks.json")
            max_slots = tracks_cfg.max_concurrent_multisim
            self.sim_gate.configure(max_slots, external_slots=0)
            max_workers = self.pipeline_worker_limit(max_slots)
            active = set()
            last_unresolved_check = 0.0
            unresolved = 0
            refill_future = None
            refill_retry_at = 0.0
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="seed-pipeline") as pool, \
                    ThreadPoolExecutor(max_workers=1, thread_name_prefix="commander-refill") as refill_pool:
                while self.store.get_runtime_status() != "STOPPED":
                    worker_failed = False
                    idle_backoff = False
                    done = {f for f in active if f.done()}
                    for fut in done:
                        active.remove(fut)
                        try:
                            result = fut.result()
                            if isinstance(result, dict) and result.get("status") in {
                                "IDLE", "PENDING", "BUDGET_EXHAUSTED", "WAITING_REMOTE",
                                "PAUSED", "PAUSED_CAPTCHA", "STOPPED",
                            }:
                                idle_backoff = True
                        except Exception as exc:
                            self.store.log_event("WORKER_ERROR", {"error": type(exc).__name__}, level="ERROR")
                            worker_failed = True
                    if refill_future is not None and refill_future.done():
                        try:
                            refill_future.result()
                        except Exception as exc:
                            self.store.log_event(
                                "COMMANDER_REFILL_ERROR", {"error": type(exc).__name__}, level="WARNING",
                            )
                        refill_future = None
                        refill_retry_at = time.monotonic() + 60.0
                    if done:
                        stored_unresolved = (
                            self.store.list_batches(limit=None, status="INTERRUPTED")
                            + self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN")
                        )
                        if stored_unresolved:
                            self.sim_gate.set_external_slots(max(unresolved, len(stored_unresolved)))
                    state = self.store.get_runtime_status()
                    if state == "STOPPED":
                        break
                    if state != "RUNNING":
                        self.store.set_runtime_kv("worker_heartbeat", datetime.now(timezone.utc).isoformat())
                        self.sleep(poll_interval)
                        continue
                    if worker_failed and not active:
                        self.sleep(min(poll_interval, 1.0))
                        continue
                    if idle_backoff and not active:
                        self.sleep(poll_interval)
                        continue
                    tracks_cfg = load_tracks_config(self.config / "tracks.json")
                    plan = load_plan(self.config / "plan.json")
                    models = load_models_config(self.config / "models.json")
                    max_slots = tracks_cfg.max_concurrent_multisim
                    self.sim_gate.configure(max_slots)
                    now_m = time.monotonic()
                    if now_m - last_unresolved_check >= poll_interval or last_unresolved_check == 0.0:
                        last_unresolved_check = now_m
                        self.store.set_runtime_kv("worker_heartbeat", datetime.now(timezone.utc).isoformat())
                        try:
                            unresolved = self._unresolved_batches(self.notifier_factory(self.root))
                            self.sim_gate.set_external_slots(unresolved)
                        except Exception as exc:
                            self.store.log_event("WORKER_ERROR", {"error": type(exc).__name__}, level="ERROR")
                    if self.store.get_runtime_status() != "RUNNING":
                        self.sleep(poll_interval)
                        continue
                    day = ny_now().date().isoformat()
                    total_used = self.store.get_daily_sim_count(day)
                    snapshot = compute_budget_snapshot(
                        tracks_cfg, plan, total_used, self.store.get_all_track_daily_sim_counts(day),
                    )
                    budget_exhausted = self.store.platform_budget_exhausted(day)
                    if not budget_exhausted and not snapshot["total_remaining"]:
                        budget_exhausted = True
                        self._mark_budget_exhausted(day, total_used, snapshot["automatic_total_limit"])
                    if not budget_exhausted and refill_future is None and now_m >= refill_retry_at:
                        try:
                            skip = self.refiller.skip_reason(
                                plan, total_used=total_used,
                                automatic_limit=snapshot["automatic_total_limit"],
                            )
                        except Exception as exc:
                            skip = {"reason": type(exc).__name__}
                            self.store.log_event(
                                "COMMANDER_REFILL_ERROR", {"error": type(exc).__name__}, level="WARNING",
                            )
                        if skip is None:
                            refill_future = refill_pool.submit(
                                self._background_refill, plan, tracks_cfg, models,
                                total_used=total_used,
                                automatic_limit=snapshot["automatic_total_limit"],
                            )
                    if self.sim_gate.capacity == 0:
                        waiting = (self.store.list_batches(limit=None, status="INTERRUPTED")
                                   + self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN"))
                        oldest_iso = min((b["updated_at"] for b in waiting), default=datetime.now(timezone.utc).isoformat())
                        waiting_s = max(0.0, time.time() - datetime.fromisoformat(oldest_iso).timestamp())
                        self.store.update_worker_activity(_SCHEDULER_RUN_ID, {
                            "phase": "WAITING_REMOTE",
                            "unresolved_batches": unresolved,
                            "waiting_since": oldest_iso,
                            "waiting_seconds": round(waiting_s),
                            "stale_timeout_seconds": 1800,
                        })
                    elif unresolved == 0:
                        self.store.remove_worker_activity(_SCHEDULER_RUN_ID)
                    open_slots = max(0, max_workers - len(active))
                    pending_count = (
                        len(self.store.list_idea_seeds("PENDING", limit=open_slots))
                        if open_slots else 0
                    )
                    dispatch_count = 0 if budget_exhausted else min(open_slots, pending_count)
                    for _ in range(dispatch_count):
                        active.add(pool.submit(
                            self._run_cycle, skip_unresolved_check=True, allow_refill=False,
                        ))
                    if active:
                        wait(active, timeout=1.0, return_when=FIRST_COMPLETED)
                    else:
                        self.sleep(poll_interval if budget_exhausted else min(poll_interval, 1.0))
                for fut in active:
                    try:
                        fut.result()
                    except Exception as exc:
                        self.store.log_event("WORKER_ERROR", {"error": type(exc).__name__}, level="ERROR")
