"""Single workspace worker with hot configuration and a durable CAPTCHA stop."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import time

from ..brain.client import BrainClient, BrainHTTPError, CaptchaRequiredError
from ..brain.pnl_cache import LocalOSPoolCache
from ..config import load_models_config, load_notify_config, load_plan, load_tracks_config
from ..db.store import AutoforgeStore
from ..filelock import file_lock
from ..llm.router import LLMRouter
from ..notify.feishu import FeishuError, FeishuNotifier
from ..ops.genius_rank import ny_now
from ..tracks.theme_track import ThemeTrackRunner, automatic_limit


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

    @contextmanager
    def _lease(self):
        with file_lock(self.data / ".worker.lock", timeout=0):
            self.store.recover_interrupted_runs()
            self.store.set_runtime_kv("worker_activity", None)
            yield

    def _limit(self):
        return automatic_limit(load_tracks_config(self.config / "tracks.json"), load_plan(self.config / "plan.json"))

    def _low_ammo(self, notifier, count):
        now = time.time()
        last = self.store.get_runtime_kv("last_low_ammo_alert")
        if count >= 3 or last is not None and now - last < 6 * 3600:
            return
        self.store.set_runtime_kv("last_low_ammo_alert", now)
        self.store.log_event("LOW_AMMO", {"pending_theme_seeds": count}, level="WARNING")
        try:
            notifier.send_card("主题弹药不足", f"当前有 {count} 条待处理主题种子。", "orange")
        except FeishuError as exc:
            self.store.log_event("FEISHU_FAILED", {"kind": "low_ammo", "error": str(exc)}, level="WARNING")

    def _unresolved_batches(self, notifier):
        interrupted = self.store.list_batches(limit=None, status="INTERRUPTED")
        unknown = self.store.list_batches(limit=None, status="SUBMIT_UNKNOWN")
        for batch in unknown[:]:
            if time.time() - datetime.fromisoformat(batch["updated_at"]).timestamp() >= 3600:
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
                        status = brain.check_simulation(batch["location"]).get("status")
                    except BrainHTTPError as exc:
                        if exc.status_code != 404:
                            raise
                        status = "NOT_FOUND"
                    if status in {"COMPLETE", "ERROR", "CANCELLED", "FAIL", "FAILED", "NOT_FOUND"}:
                        self.store.update_batch(batch["batch_id"], "REMOTE_" + status)
                        self.store.log_event("INTERRUPTED_BATCH_RESOLVED",
                                             {"batch_id": batch["batch_id"], "remote_status": status})
                        interrupted.remove(batch)
        except CaptchaRequiredError:
            pause_for_captcha(self.store, notifier)
        return len(interrupted) + len(unknown)

    def _cycle(self, seed_id=None):
        self.store.set_runtime_kv("worker_heartbeat", datetime.now(timezone.utc).isoformat())
        state = self.store.get_runtime_status()
        if state != "RUNNING":
            return {"status": state}
        tracks = load_tracks_config(self.config / "tracks.json")
        plan = load_plan(self.config / "plan.json")
        models = load_models_config(self.config / "models.json")
        notifier = self.notifier_factory(self.root)
        self.store.init_plan(plan.version, plan.model_dump(mode="json"))
        unresolved = self._unresolved_batches(notifier)
        if self.store.get_runtime_status() != "RUNNING":
            return {"status": self.store.get_runtime_status()}
        # This worker runs one active batch at a time; preserve a slot for work already sent.
        if unresolved:
            return {"status": "WAITING_REMOTE", "unresolved_batches": unresolved}
        day = ny_now().date().isoformat()
        limit = automatic_limit(tracks, plan)
        count = self.store.get_daily_sim_count(day)
        if count >= limit:
            marker = [day, limit]
            if self.store.get_runtime_kv("budget_exhausted_marker") != marker:
                self.store.set_runtime_kv("budget_exhausted_marker", marker)
                self.store.log_event("DAILY_BUDGET_EXHAUSTED", {"ny_date": day, "count": count, "limit": limit})
            return {"status": "BUDGET_EXHAUSTED", "ny_date": day, "count": count, "limit": limit}
        if "theme" not in plan.active_focus:
            return {"status": "IDLE", "reason": "theme_not_in_active_focus"}
        pending = self.store.list_idea_seeds("PENDING", "theme", limit=3)
        self._low_ammo(notifier, len(pending))
        seed_id = seed_id or None
        seed = self.store.claim_next_pending_seed(("theme",), seed_id=seed_id)
        if seed is None:
            return {"status": "IDLE", "reason": "seed_unavailable" if seed_id else "no_pending_seeds"}
        try:
            with ExitStack() as scopes:
                brain = scopes.enter_context(self.brain_factory(data_dir=self.data))
                router = scopes.enter_context(self.router_factory(
                    models, on_fallback=lambda data: self.store.log_event("LLM_FALLBACK", data, level="WARNING")))
                runner = ThemeTrackRunner(self.store, brain, router, tracks, notifier, self.pnl, plan=plan,
                                          root_dir=self.root, budget_limit=self._limit)
                return runner.run_seed(seed, sleep_fn=self.sleep)
        except CaptchaRequiredError:
            pause_for_captcha(self.store, notifier)
            return {"status": "PAUSED_CAPTCHA", "seed_id": seed["seed_id"]}
        except Exception:
            self.store.update_seed_status(seed["seed_id"], "STUCK", expected="RUNNING")
            raise

    def run_once(self, seed_id: str | None = None) -> dict:
        with self._lease():
            return self._cycle(seed_id)

    def run_forever(self, poll_interval: float = 15.0):
        if not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Worker poll interval must be positive and finite")
        with self._lease():
            while self.store.get_runtime_status() != "STOPPED":
                try:
                    result = self._cycle()
                    if result["status"] == "STOPPED":
                        break
                    # Work runs sequentially, within the configured two-job ceiling.
                    if result.get("run_id"):
                        continue
                except (OSError, ValueError, RuntimeError) as exc:
                    self.store.log_event("WORKER_ERROR", {"error": type(exc).__name__}, level="ERROR")
                self.sleep(poll_interval)
