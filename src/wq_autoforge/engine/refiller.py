"""Replenish the seed queue with the configured Commander backend chain."""

from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Lock
import time
from typing import Annotated

from pydantic import Field, StringConstraints, ValidationError

from ..brain.client import BrainClient, BrainHTTPError, CaptchaReadGuard, CaptchaRequiredError
from ..brain.pnl_cache import paginated
from ..config import Config, REFILL_BACKENDS
from ..filelock import file_lock
from ..gates.ast_corrector import PYRAMID_BANNED_OPERATORS, correct_expression
from ..gates.field_quality import public_field_profile, ranked_field_profiles
from ..gates.operators import OperatorCatalog
from ..llm.router import LLMError, LLMRouter
from ..ops.daily_brief import _rows, list_active_themes, pyramid_targets
from ..ops.genius_rank import current_ny_season, number, ny_now
from ..ops.research_memory import build_research_memory
from ..ops.season_inventory import _inventory
from ..ops.seed_input import Identifier, SeedInput

_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
_THEME_SCOPE = re.compile(r"\b([A-Z]{3})/D1\s+((?:TOP|MINVOL)[A-Z0-9]+)\b")
_THEME_FALLBACKS = (("USA", "TOP3000"), ("USA", "TOP1000"))
_REGION_UNIVERSES = {
    "ASI": "MINVOL1M", "CHN": "TOP2000", "EUR": "TOP2500", "GBR": "TOP500", "IND": "TOP500",
    "JPN": "TOP1600", "KOR": "TOP500", "TWN": "TOP500", "HKG": "TOP500",
}
_PROMPT_LIMIT_BYTES = 50_000
_MAX_SCOUT_ATTEMPTS = 5
_MAX_SCOPE_HYPOTHESES = 3
_MAX_DEFECTS = 8
_FAILURE_BACKOFF_CAP_SECONDS = 600
_SCOUT_SYSTEM = (
    "Scout research seeds using the supplied BRAIN evidence. Return a JSON object with 'seeds' and optional "
    "'lessons' arrays. Prefer verified, lightly used fields in active tracks and respect track weights. "
    "Diversify across datasets first. A dataset may receive at most three substantively different economic "
    "hypotheses; do not fill a batch with parameter variants of one idea. "
    "For Pyramid track, ONLY target regions in 'pyramid_focus_regions' (regions where the account already has "
    "submitted alphas and multiple lit pyramids); NEVER create Pyramid seeds for 0-alpha regions (such as CHN/DEU/AMR). "
    "Do not reuse pending or cooling datasets. Only use listed data and valid operators; apply vector aggregation "
    "to VECTOR fields and avoid banned operators in Pyramid. Keep prototype_expressions to concise two-field or "
    "light-operator economic signal expressions. State core field, expected direction, update horizon and "
    "a falsifying observation in the hypothesis. Unknown coverage is not evidence of liquidity. "
    "Prefer basic arithmetic, required VECTOR aggregation, rank and "
    "ts_delta; leave complex high-order operator stacks for downstream variant expansion. "
    "Allowed seed keys ONLY: track, region, universe, delay, "
    "dataset_id, hypothesis, prototype_expressions, priority, theme_id, pyramid_key, stop_criteria, notes. "
    "Use empty string '' instead of null for unused optional string fields (theme_id, pyramid_key, dataset_id, notes). "
    "pyramid_key must use colon-separated identifiers such as USA:D1:fundamental or be \"\"; never use '/' or spaces. "
    "stop_criteria MUST be a JSON object such as {\"min_quick_sharpe\":0.85} (never a string). "
    "Lessons use id, region, category and content, optionally delay and field_type. Never submit alphas or include credentials."
)

_SEED_FIELDS = frozenset(SeedInput.model_fields)
_SEED_STR_DEFAULTS = ("dataset_id", "theme_id", "pyramid_key", "notes")
_PYRAMID_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


def _sanitize_pyramid_key(value) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[/|\s]+", ":", value.strip())
    text = re.sub(r"[^A-Za-z0-9_.:-]", "", text)
    text = re.sub(r":+", ":", text).strip(":")[:100]
    return text if _PYRAMID_KEY_PATTERN.fullmatch(text) else ""


def _sanitize_seed_item(item):
    if not isinstance(item, dict):
        return item
    cleaned = {}
    extra_notes = []
    for key, value in item.items():
        if key in _SEED_FIELDS:
            cleaned[key] = value
        elif key in {"evidence", "rationale", "reason"} and isinstance(value, str) and value.strip():
            extra_notes.append(value.strip())
    for key in _SEED_STR_DEFAULTS:
        if key in cleaned and cleaned[key] is None:
            cleaned[key] = ""
    if "pyramid_key" in cleaned:
        cleaned["pyramid_key"] = _sanitize_pyramid_key(cleaned["pyramid_key"])
    if extra_notes and not cleaned.get("notes"):
        cleaned["notes"] = "; ".join(extra_notes)[:4000]
    if isinstance(cleaned.get("notes"), (list, dict)):
        cleaned["notes"] = json.dumps(cleaned["notes"], ensure_ascii=False)[:4000]
    if isinstance(cleaned.get("track"), str):
        cleaned["track"] = cleaned["track"].strip().lower()
    for key in ("region", "universe"):
        if isinstance(cleaned.get(key), str):
            cleaned[key] = cleaned[key].strip().upper()
    stop_val = cleaned.get("stop_criteria")
    if not isinstance(stop_val, dict):
        if isinstance(stop_val, str) and stop_val.strip() and not cleaned.get("notes"):
            cleaned["notes"] = stop_val.strip()[:4000]
        cleaned["stop_criteria"] = {}
    exprs = cleaned.get("prototype_expressions")
    if exprs is None:
        cleaned["prototype_expressions"] = []
    elif isinstance(exprs, str):
        cleaned["prototype_expressions"] = [exprs]
    elif isinstance(exprs, list):
        cleaned["prototype_expressions"] = [e for e in exprs if isinstance(e, str) and e.strip()]
    if cleaned.get("priority") is None:
        cleaned.pop("priority", None)
    elif isinstance(cleaned.get("priority"), (int, float)):
        cleaned["priority"] = max(0, min(100, int(cleaned["priority"])))
    if cleaned.get("delay") is None:
        cleaned.pop("delay", None)
    return cleaned


class _RefillBackendError(RuntimeError):
    """A safe, compact reason code for an unavailable or unsuccessful backend."""


class _LessonInput(Config):
    id: Identifier
    region: Identifier
    category: Identifier
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    delay: Annotated[int, Field(ge=0, le=1)] = 1
    field_type: Identifier = "MATRIX"


def _low_usage(row):
    count = number(row.get("alphaCount"))
    return (count is None, count or 0, str(row.get("id") or ""))


def _fields(rows, *, limit=6):
    return [public_field_profile(profile) for profile in ranked_field_profiles(rows, limit=limit)]


def _new_operators(catalog, used, banned, day):
    from itertools import zip_longest

    available = catalog.valid_names() - set(used) - set(banned) - PYRAMID_BANNED_OPERATORS
    families = [[], [], [], []]
    for name in sorted(available):
        if re.search(r"(^|_)(a?(sin|cos|tan)h?|arc(sin|cos|tan)|bit\w*|xor|[lr]shift|left_shift|right_shift)($|_)", name):
            continue
        group = (0 if name.startswith("ts_") else 1 if name.startswith("group_") else
                 2 if name in {"rank", "zscore", "normalize", "scale", "quantile", "winsorize"} else 3)
        families[group].append(name)
    for family in families:
        start = day.toordinal() % (len(family) or 1)
        family[:] = family[start:] + family[:start]
    priority = [op for group in zip_longest(*families[:3]) for op in group if op]
    return (priority + families[3])[:12]


def _theme_datasets(brain, themes, dead, field_meta_by_scope=None, *, existing_pending=(), store=None):
    pending = {tuple(key[-2:]) for key in existing_pending}
    scopes = defaultdict(list)
    recommendations = defaultdict(set)
    for theme in themes:
        match = _THEME_SCOPE.search(str(theme.get("name") or ""))
        for scope in (match.groups(),) if match else _THEME_FALLBACKS:
            theme_ids = scopes[scope]
            for dataset in theme.get("recommended_datasets", theme.get("recommendedDatasets", [])):
                did = dataset.get("id") if isinstance(dataset, dict) else dataset
                if isinstance(did, str) and did:
                    recommendations[scope].add(did)
            if theme.get("id") is not None:
                theme_ids.append(theme["id"])
    if not scopes:
        scopes.update((scope, []) for scope in _THEME_FALLBACKS)
    ranked = []
    for scope in scopes:
        region, universe = scope
        options = {r["id"]: r for r in paginated(lambda **page: brain.get_datasets(
            region=region, universe=universe, delay=1, theme=True, **page))
            if isinstance(r.get("id"), str) and r["id"]}
        for did in recommendations[scope]:
            options.setdefault(did, {"id": did})
        for did, row in options.items():
            if (region, did) in dead or (region, did) in pending:
                continue
            recent = max(str(row.get(k) or "")[:10] for k in
                         ("dateCreated", "dateUpdated", "lastUpdated", "dateModified"))
            ranked.append((did in recommendations[scope], recent, number(row.get("coverage")) or 0,
                           scope, did))
    datasets = []
    cursor = store.get_runtime_kv("theme_dataset_cursor", 0) if store else 0
    ranked.sort(reverse=True)
    start = cursor % (len(ranked) or 1)
    page = (ranked[start:] + ranked[:start])[:10]
    for _, _, _, scope, did in page:
        region, universe = scope
        rows = _rows(brain.get_datafields(region=region, universe=universe, delay=1, theme=True,
                                          dataset_id=did, limit=50), "results")
        rows = [r for r in rows if (r["dataset"].get("id") if isinstance(r.get("dataset"), dict)
                                     else r.get("dataset", did)) == did]
        if fields := _fields(rows):
            if field_meta_by_scope is not None:
                field_meta_by_scope[(region, universe, 1, did)] = {
                    row["id"]: row for row in rows if isinstance(row.get("id"), str)
                }
            datasets.append({"region": region, "universe": universe, "delay": 1, "dataset_id": did,
                             "theme_ids": scopes[scope], "fields": fields})
    if store and page:
        store.set_runtime_kv("theme_dataset_cursor", (start + len(page)) % len(ranked))
    return datasets


def _pyramid_datasets(brain, targets, dead, field_meta_by_scope=None):
    active_regions = set(targets.get("active_regions") or ())

    def d1(key, limit):
        cells = [cell for cell in targets.get(key, []) if cell["delay"] == 1]
        if active_regions:
            cells = [cell for cell in cells if cell.get("region") in active_regions]
        return cells[:limit]

    output = []
    cells = d1("half_lit", 4) + d1("high_multiplier_unlit", 4)
    for cell in cells:
        region = cell["region"]
        universe = _REGION_UNIVERSES.get(region, "TOP3000")
        options = _rows(brain.get_datasets(region=region, universe=universe, delay=1,
                             category=cell["category"], limit=20), "results")
        options = [row for row in options if isinstance(row.get("id"), str) and row["id"]
                   and (region, row["id"]) not in dead]
        for row in sorted(options, key=_low_usage)[:3]:
            dataset_id = row["id"]
            rows = _rows(brain.get_datafields(region=region, universe=universe, delay=1,
                                 dataset_id=dataset_id, limit=50), "results")
            fields = _fields(rows, limit=8)
            if fields:
                if field_meta_by_scope is not None:
                    field_meta_by_scope[(region, universe, 1, dataset_id)] = {
                        field["id"]: field for field in rows if isinstance(field.get("id"), str)
                    }
                output.append({**cell, "dataset_id": dataset_id, "universe": universe, "fields": fields})
    return output


def _compact_prompt(packet):
    # Drop complete lower-priority records so the JSON remains readable and valid.
    packet = {key: list(value) if isinstance(value, list) else value for key, value in packet.items()}
    optional = ("lessons", "operators", "pending_scopes", "promising_to_iterate",
                "theme_blue_ocean_datasets", "pyramid_target_datasets", "active_themes")
    while True:
        prompt = json.dumps(packet, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(prompt.encode("utf-8")) <= _PROMPT_LIMIT_BYTES:
            return prompt
        for key in optional:
            if packet.get(key):
                packet[key].pop()
                break
        else:
            raise _RefillBackendError("scouting_packet_too_large")


class CommanderRefiller:
    def __init__(self, root_dir, store, *, brain_factory=BrainClient, router_factory=LLMRouter,
                 subprocess_runner=subprocess.run, llm_circuit=None, circuit_lock=None):
        self.root = Path(root_dir).resolve()
        self.data = self.root / "data"
        self.store = store
        self.brain_factory, self.router_factory = brain_factory, router_factory
        self.subprocess_runner = subprocess_runner
        self._llm_circuit = {} if llm_circuit is None else llm_circuit
        self._circuit_lock = Lock() if circuit_lock is None else circuit_lock

    @staticmethod
    def status_snapshot(store, plan) -> dict:
        cfg = plan.commander_refill
        now = time.time()
        last_at = store.get_runtime_kv("refill_last_at")
        remaining = max(0.0, cfg.cooldown_minutes * 60 - (now - last_at)) if last_at is not None else 0.0
        fail_streak = store.get_runtime_kv("refill_fail_streak", 0)
        if type(fail_streak) is not int or fail_streak < 0:
            fail_streak = 0
        backoff_until = number(store.get_runtime_kv("refill_fail_backoff_until"))
        backoff_remaining = max(0.0, backoff_until - now) if backoff_until is not None else 0.0
        day = ny_now().date().isoformat()
        return {**cfg.model_dump(mode="json"),
                "daily_count": store.get_runtime_kv("refill_daily_counts", {}).get(day, 0),
                "cooldown_remaining_seconds": remaining, "fail_streak": fail_streak,
                "backoff_remaining_seconds": backoff_remaining,
                "last_refill": store.get_runtime_kv("refill_last_result"),
                "conversation_id": store.get_runtime_kv("refill_antigravity_conv_id")}

    def _skip_reason(self, plan, total_used, automatic_limit, force):
        cfg = plan.commander_refill
        state = self.store.get_runtime_status()
        if state == "PAUSED_CAPTCHA":
            return {"reason": "paused_captcha"}
        if state == "STOPPED":
            return {"reason": "worker_not_running"}
        if force:
            return None
        if not cfg.enabled:
            return {"reason": "disabled"}
        if state != "RUNNING":
            return {"reason": "worker_not_running"}
        if total_used >= automatic_limit:
            return {"reason": "budget_exhausted"}
        pending = sum(len(self.store.list_idea_seeds("PENDING", track, limit=cfg.min_pending_total + 1))
                      for track in dict.fromkeys(plan.active_focus))
        if pending >= cfg.min_pending_total:
            return {"reason": "sufficient_ammo", "pending_total": pending}
        state = self.status_snapshot(self.store, plan)
        if state["backoff_remaining_seconds"] > 0:
            return {"reason": "failure_backoff",
                    "backoff_remaining_seconds": state["backoff_remaining_seconds"]}
        if state["cooldown_remaining_seconds"] > 0:
            return {"reason": "cooldown", "cooldown_remaining_seconds": state["cooldown_remaining_seconds"]}
        if state["daily_count"] >= cfg.max_daily_refills:
            return {"reason": "daily_cap_reached", "daily_count": state["daily_count"]}
        return None

    def skip_reason(self, plan, *, total_used: int, automatic_limit: int, force: bool = False) -> dict | None:
        return self._skip_reason(plan, total_used, automatic_limit, force)

    def maybe_refill(self, plan, tracks, models, *, total_used: int, automatic_limit: int,
                     backend_override: str | None = None, force: bool = False) -> dict:
        if backend_override is not None and backend_override not in REFILL_BACKENDS:
            raise ValueError("Invalid commander refill backend")
        if skip := self._skip_reason(plan, total_used, automatic_limit, force):
            return {"status": "SKIPPED", **skip}
        with ExitStack() as scopes:
            try:
                scopes.enter_context(file_lock(self.data / ".refill.lock", timeout=0))
            except TimeoutError:
                return {"status": "SKIPPED", "reason": "in_progress"}
            if not force:
                day = ny_now().date().isoformat()
                total_used = max(total_used, self.store.get_daily_sim_count(day))
            # A contender can finish between the fast check and lock acquisition.
            if skip := self._skip_reason(plan, total_used, automatic_limit, force):
                return {"status": "SKIPPED", **skip}
            return self._refill(plan, tracks, models, backend_override)

    def _refill(self, plan, tracks, models, backend_override):
        cfg = plan.commander_refill
        errors = []
        for backend in [backend_override] if backend_override else cfg.backends:
            try:
                state = self.store.get_runtime_status()
                if state == "PAUSED_CAPTCHA":
                    raise CaptchaRequiredError()
                if state == "STOPPED":
                    return {"status": "SKIPPED", "reason": "worker_not_running"}
                result = (self._antigravity(plan) if backend == "antigravity_gemini"
                          else self._scout(plan, tracks, models))
            except CaptchaRequiredError:
                raise
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                # Provider and subprocess diagnostics may contain credentials or request data.
                if isinstance(exc, _RefillBackendError):
                    reason = str(exc)
                elif isinstance(exc, LLMError):
                    reason = str(exc)
                elif isinstance(exc, BrainHTTPError):
                    reason = f"BrainHTTPError:{exc.status_code}"
                else:
                    reason = type(exc).__name__
                error = {"backend": backend, "reason": reason}
                errors.append(error)
                self.store.log_event("COMMANDER_REFILL_FALLBACK", {**error, "plan_version": plan.version},
                                     level="WARNING")
                continue
            if result["status"] == "IN_PROGRESS":
                return result
            day = ny_now().date().isoformat()
            counts = self.store.get_runtime_kv("refill_daily_counts", {})
            counts[day] = counts.get(day, 0) + 1
            self.store.set_runtime_kv("refill_daily_counts", counts)
            self.store.set_runtime_kv("refill_fail_streak", 0)
            self.store.set_runtime_kv("refill_fail_backoff_until", None)
            self.store.set_runtime_kv("refill_last_at", time.time())
            self.store.set_runtime_kv("refill_last_result", result)
            self.store.log_event("COMMANDER_REFILL_TRIGGERED", {**result, "plan_version": plan.version, "ny_date": day})
            return result
        fail_streak = self.store.get_runtime_kv("refill_fail_streak", 0)
        fail_streak = fail_streak + 1 if type(fail_streak) is int and fail_streak >= 0 else 1
        backoff_seconds = min(
            _FAILURE_BACKOFF_CAP_SECONDS,
            30 * (3 ** min(fail_streak - 1, 3)),
        )
        backoff_until = time.time() + backoff_seconds
        self.store.set_runtime_kv("refill_fail_streak", fail_streak)
        self.store.set_runtime_kv("refill_fail_backoff_until", backoff_until)
        result = {"status": "FAILED", "errors": errors}
        self.store.set_runtime_kv("refill_last_result", result)
        self.store.log_event(
            "COMMANDER_REFILL_FAILED",
            {**result, "plan_version": plan.version, "fail_streak": fail_streak,
             "backoff_seconds": backoff_seconds},
            level="WARNING",
        )
        return result

    def _antigravity(self, plan):
        cfg = plan.commander_refill
        agentapi = shutil.which("agentapi")
        if agentapi is None:
            bin_dir = Path.home() / ".gemini/antigravity/bin"
            agentapi = next((str(p) for name in ("agentapi.bat", "agentapi")
                             if (p := bin_dir / name).is_file()), None)
        if not all(os.getenv(key) for key in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")):
            raise _RefillBackendError("antigravity_env_missing")
        if agentapi is None:
            raise _RefillBackendError("agentapi_not_found")

        model = cfg.antigravity_model
        cli = r".\.venv\Scripts\python.exe -X utf8 -m wq_autoforge.cli"
        prompt = (
            f"Work in the wq-autoforge repository at {self.root}. Refill the research seed queue for plan "
            f"{plan.version} with {cfg.target_seeds_per_refill} verified seeds. Run {cli} overview, "
            f"{cli} research-memory --limit-runs 40, {cli} list-themes, and {cli} dataset-brief on chosen "
            f"low-usage datasets. Use the active focus and track weights from overview; avoid pending and "
            f"dead_datasets_cooldown scopes. For Pyramid track, focus ONLY on regions with existing submitted alphas "
            f"and multiple lit pyramids from {cli} pyramid-targets active_regions; NEVER create Pyramid seeds for "
            f"0-alpha regions like CHN, DEU or AMR. Verify field scope, operators, hypotheses and stop criteria. "
            f"Write seeds via {cli} add-seeds-file and record evidence-backed insights via {cli} record-lesson. "
            "Never submit any alpha. Stop if BRAIN requires human verification."
        )

        def run(*args, timeout):
            # Windows batch launchers can interpret shell metacharacters even with shell=False.
            if Path(agentapi).suffix.lower() in {".bat", ".cmd"} and any(
                re.search(r'["%!\r\n&|<>^()]', arg) for arg in (agentapi, *args)
            ):
                raise _RefillBackendError("agentapi_unsafe_batch_argument")
            return self.subprocess_runner([agentapi, *args], timeout=timeout, capture_output=True, text=True)

        info = {"backend": "antigravity_gemini", "model": model}
        conv_id = self.store.get_runtime_kv("refill_antigravity_conv_id") if cfg.reuse_conversation else None
        rotate_seconds = cfg.conversation_rotate_days * 86400
        if conv_id:
            meta = run("get-conversation-metadata", conv_id, timeout=15)
            if meta.returncode == 0:
                if "RUN_STATE_RUNNING" in meta.stdout:
                    return {"status": "IN_PROGRESS", **info, "conversation_id": conv_id}
                created_ts = self.store.get_runtime_kv("refill_antigravity_conv_created_at")
                if m_ts := re.search(r'"createdAt"\s*:\s*"([^"]+)"', meta.stdout):
                    try:
                        iso = re.sub(r"\.\d+Z$", "+00:00", m_ts.group(1)).replace("Z", "+00:00")
                        created_ts = datetime.fromisoformat(iso).timestamp()
                    except ValueError:
                        pass
                expired = isinstance(created_ts, (int, float)) and (time.time() - created_ts) >= rotate_seconds
                if not expired and not re.search(r'"archived"\s*:\s*true\b', meta.stdout, re.I):
                    sent = run("send-message", "--title=WQ-Autoforge 自动补弹", conv_id, prompt, timeout=30)
                    if sent.returncode == 0:
                        return {"status": "TRIGGERED", **info, "conversation_id": conv_id, "reused": True}
        new = run("new-conversation", f"--model={model}", "--title=WQ-Autoforge 自动补弹主研", prompt, timeout=30)
        if new.returncode != 0:
            raise _RefillBackendError(f"agentapi_exit_{new.returncode}")
        match = _UUID.search((new.stdout or "") + "\n" + (new.stderr or ""))
        conv_id = match[0] if match else None
        self.store.set_runtime_kv("refill_antigravity_conv_id", conv_id)
        self.store.set_runtime_kv("refill_antigravity_conv_created_at", time.time())
        return {"status": "TRIGGERED", **info, "conversation_id": conv_id, "reused": False}

    def _check_captcha(self):
        if self.store.get_runtime_status() == "PAUSED_CAPTCHA":
            raise CaptchaRequiredError()

    @staticmethod
    def _scope_key(scope):
        return ":".join(scope)

    def _accept_scout_seeds(
        self, seeds, *, plan, tracks, catalog, field_meta_by_scope, dead, active_pyramid_regions,
        model, remaining, existing_pending, batch_scope_counts, batch_scope_exprs,
        batch_scope_hypotheses, queued_expression_summaries, defect_list, new_operators,
    ):
        added = []
        rejected = 0
        reject_reasons = defaultdict(int)

        def reject(reason, detail, *, seed=None, item=None):
            nonlocal rejected
            rejected += 1
            reject_reasons[reason] += 1
            if len(defect_list) >= _MAX_DEFECTS:
                return
            raw = item if isinstance(item, dict) else {}
            defect_list.append({
                "track": seed.track if seed is not None else str(raw.get("track") or "")[:40],
                "region": seed.region if seed is not None else str(raw.get("region") or "")[:40],
                "dataset_id": seed.dataset_id if seed is not None else str(raw.get("dataset_id") or "")[:100],
                "reason": reason,
                "detail": " ".join(str(detail or "").split())[:240],
            })

        for item in seeds:
            if len(added) >= remaining:
                break
            try:
                seed = SeedInput.model_validate(_sanitize_seed_item(item))
            except ValidationError as exc:
                first = exc.errors()[0] if exc.errors() else {}
                err_key = ".".join(str(part) for part in first.get("loc", ())) or "schema"
                detail = f"{err_key}: {first.get('msg', 'invalid seed')}"
                reject(f"schema:{err_key}", detail, item=item)
                continue

            scope = (seed.track, seed.region, seed.dataset_id)
            if seed.track == "pyramid" and active_pyramid_regions and seed.region not in active_pyramid_regions:
                reject("zero_alpha_region", "Pyramid region is not in active_regions", seed=seed)
                continue
            if seed.track not in plan.active_focus or scope[1:] in dead or scope in existing_pending:
                reject("scope_filtered", "Track, dataset or pending queue excludes this scope", seed=seed)
                continue

            if seed.track in {"theme", "pyramid"}:
                banned = tracks.pyramid.banned_operators if seed.track == "pyramid" else ()
                field_meta = field_meta_by_scope.get((seed.region, seed.universe, seed.delay, seed.dataset_id))
                valid_prototypes = []
                first_error = None
                for expression in seed.prototype_expressions:
                    check = correct_expression(
                        expression, catalog, track=seed.track, banned_operators=banned, field_meta=field_meta,
                    )
                    if check.ok and check.fixed_expr:
                        valid_prototypes.append(check.fixed_expr)
                    elif first_error is None:
                        first_error = (
                            check.errors[0] if check.errors else f"expression rejected: {expression[:120]}"
                        )
                seed.prototype_expressions = list(dict.fromkeys(valid_prototypes))
                if not seed.prototype_expressions:
                    reject("ast_or_op_preflight", first_error or "no preflight-valid prototype", seed=seed)
                    continue

            expression_signature = tuple(sorted(seed.prototype_expressions))
            if expression_signature and expression_signature in batch_scope_exprs[scope]:
                reject(
                    "duplicate_expression",
                    "All prototype expressions duplicate an accepted seed in this scope",
                    seed=seed,
                )
                continue
            hypothesis_signature = " ".join(seed.hypothesis.split()).casefold()
            if hypothesis_signature in batch_scope_hypotheses[scope]:
                reject("duplicate_hypothesis", "Hypothesis duplicates an accepted seed in this scope", seed=seed)
                continue
            if batch_scope_counts[scope] >= _MAX_SCOPE_HYPOTHESES:
                reject(
                    "scope_cap_reached",
                    f"Scope already has {_MAX_SCOPE_HYPOTHESES} accepted hypotheses",
                    seed=seed,
                )
                continue

            seed.priority = min(seed.priority, 65)
            if seed.track == "pyramid":
                seed.stop_criteria["target_new_operators"] = new_operators
            added.append(seed.enqueue(self.store, source=f"refiller:{model}"))
            batch_scope_counts[scope] += 1
            batch_scope_exprs[scope].add(expression_signature)
            batch_scope_hypotheses[scope].add(hypothesis_signature)
            queued_expression_summaries[scope].append(list(seed.prototype_expressions))
        return added, rejected, reject_reasons

    def _scout(self, plan, tracks, models):
        memory = build_research_memory(self.store, limit_runs=50)
        dead = {(row["region"], row["dataset_id"]) for row in memory["dead_datasets_cooldown"]}
        existing_pending = {(s["track"], s["region"], s["dataset_id"])
                            for s in self.store.list_idea_seeds("PENDING", limit=None)}
        field_meta_by_scope = {}
        self._check_captcha()
        with self.brain_factory(data_dir=self.data) as client:
            brain = CaptchaReadGuard(self.store, client)
            themes = sorted(list_active_themes(brain), key=lambda t: -(number(t.get("multiplier")) or 0))[:2]
            theme_data = _theme_datasets(brain, themes, dead, field_meta_by_scope,
                                         existing_pending=existing_pending, store=self.store)
            targets = pyramid_targets(brain, current_ny_season(), tracks.pyramid.pyramid_complete_count)
            pyramid_data = _pyramid_datasets(brain, targets, dead, field_meta_by_scope)
            catalog = OperatorCatalog.from_platform_json(brain.get_operators())
            new_operators = []
            if "pyramid" in plan.active_focus:
                inventory = _inventory(brain, current_ny_season())
                if not inventory["issues"]:
                    new_operators = _new_operators(catalog, inventory["operators"],
                                                   tracks.pyramid.banned_operators, ny_now().date())
                if not new_operators:
                    self.store.log_event("PYRAMID_NEW_OPERATORS_UNAVAILABLE",
                                         {"issues": inventory["issues"]}, level="WARNING")
        cfg = plan.commander_refill
        include_vector = any(
            field.get("type") == "VECTOR"
            for dataset in (*theme_data, *pyramid_data)
            for field in dataset.get("fields", ())
        )
        packet = {
            "target_count": cfg.target_seeds_per_refill, "active_focus": plan.active_focus,
            "track_weights": plan.track_weights, "active_themes": themes, "theme_blue_ocean_datasets": theme_data,
            "pyramid_focus_regions": targets.get("active_regions") or [],
            "pyramid_target_datasets": pyramid_data, "pending_scopes": sorted(existing_pending)[:20],
            "promising_to_iterate": [{**row, "diagnoses": row["diagnoses"][:2]}
                                     for row in memory["promising_to_iterate"][:5]],
            "dead_datasets_cooldown": sorted(dead), "lessons": memory["lessons"][:8],
            "banned_operators": tracks.pyramid.banned_operators,
            "target_new_operators": new_operators,
            "operators": catalog.prompt_subset(
                include_vector=include_vector, banned_operators=tracks.pyramid.banned_operators,
            ),
        }
        base_prompt = _compact_prompt(packet)
        role = "commander_scout" if "commander_scout" in models.roles else "expand_variants"
        effective_models = models
        preferred = (cfg.scout_model or "auto").strip()
        if preferred and preferred != "auto":
            role_cfg = models.roles[role]
            matched = [c for c in role_cfg.candidates if c.model == preferred]
            if not matched:
                raise _RefillBackendError(f"unknown_scout_model:{preferred}")
            reordered = matched + [c for c in role_cfg.candidates if c.model != preferred]
            effective_models = models.model_copy(update={
                "roles": {**models.roles, role: role_cfg.model_copy(update={"candidates": reordered})}
            })
        router_kwargs = {"on_fallback": lambda ev: self.store.log_event("LLM_FALLBACK", ev, level="WARNING")}
        if self.router_factory is LLMRouter:
            router_kwargs["circuit_state"] = self._llm_circuit
            router_kwargs["circuit_lock"] = self._circuit_lock
        active_pyramid_regions = set(targets.get("active_regions") or ())
        batch_scope_counts = defaultdict(int)
        batch_scope_exprs = defaultdict(set)
        batch_scope_hypotheses = defaultdict(set)
        queued_expression_summaries = defaultdict(list)
        added, rejected, reject_reasons, defect_list = [], 0, defaultdict(int), []
        attempts = total_returned = zero_added_rounds = 0
        last_model = None
        self._check_captcha()
        with self.router_factory(effective_models, **router_kwargs) as router:
            for attempt in range(1, _MAX_SCOUT_ATTEMPTS + 1):
                if attempt == 1:
                    prompt = base_prompt
                else:
                    prompt = _compact_prompt({
                        **packet,
                        "repair_round": attempt,
                        "remaining_needed": max(0, cfg.target_seeds_per_refill - len(added)),
                        "reject_reasons": dict(reject_reasons),
                        "defect_list": defect_list,
                        "scope_cap_reached": [
                            self._scope_key(scope) for scope, count in batch_scope_counts.items()
                            if count >= _MAX_SCOPE_HYPOTHESES
                        ],
                        "queued_expression_summaries": {
                            self._scope_key(scope): summaries[:6]
                            for scope, summaries in queued_expression_summaries.items()
                        },
                        "instructions": (
                            "Strictly repair every listed defect. Return only enough new valid seeds to satisfy "
                            "remaining_needed. Do not repeat queued expressions or hypotheses, and do not add more "
                            "seeds to scope_cap_reached scopes."
                        ),
                    })
                attempts = attempt
                round_defects = []
                self._check_captcha()
                try:
                    result = router.call_json(role, _SCOUT_SYSTEM, prompt)
                except LLMError:
                    if attempt > 1 and added:
                        break
                    raise
                self._check_captcha()
                if not isinstance(result.data, dict) or not isinstance(seeds := result.data.get("seeds"), list):
                    if attempt > 1 and added:
                        break
                    raise _RefillBackendError("gpt_invalid_response")
                last_model = result.model
                total_returned += len(seeds)
                remaining = max(0, cfg.target_seeds_per_refill - len(added))
                round_added, round_rejected, round_reasons = self._accept_scout_seeds(
                    seeds,
                    plan=plan,
                    tracks=tracks,
                    catalog=catalog,
                    field_meta_by_scope=field_meta_by_scope,
                    dead=dead,
                    active_pyramid_regions=active_pyramid_regions,
                    new_operators=new_operators,
                    model=result.model,
                    remaining=remaining,
                    existing_pending=existing_pending,
                    batch_scope_counts=batch_scope_counts,
                    batch_scope_exprs=batch_scope_exprs,
                    batch_scope_hypotheses=batch_scope_hypotheses,
                    queued_expression_summaries=queued_expression_summaries,
                    defect_list=round_defects,
                )
                added.extend(round_added)
                rejected += round_rejected
                for reason, count in round_reasons.items():
                    reject_reasons[reason] += count
                if len(added) < cfg.target_seeds_per_refill and len(round_defects) < _MAX_DEFECTS:
                    round_defects.append({
                        "track": "",
                        "region": "",
                        "dataset_id": "",
                        "reason": "insufficient_output",
                        "detail": (
                            f"returned={len(seeds)} added={len(round_added)} "
                            f"remaining={max(0, cfg.target_seeds_per_refill - len(added))}"
                        ),
                    })
                defect_list = round_defects

                lessons = result.data.get("lessons")
                if isinstance(lessons, list):
                    for item in lessons[:8]:
                        try:
                            lesson = _LessonInput.model_validate(item)
                            # Scout observations start as hypotheses until independent runs confirm them.
                            self.store.record_lesson_with_promotion(
                                lesson.id,
                                **lesson.model_dump(exclude={"id"}),
                                evidence_runs=(),
                                allow_unevidenced=True,
                            )
                        except ValueError:
                            self.store.log_event(
                                "COMMANDER_REFILL_LESSON_REJECTED",
                                {"plan_version": plan.version},
                                level="WARNING",
                            )
                if len(added) >= cfg.target_seeds_per_refill:
                    break
                if attempt > 1:
                    zero_added_rounds = zero_added_rounds + 1 if not round_added else 0
                    if zero_added_rounds >= 2:
                        break
        if not added:
            self.store.log_event(
                "COMMANDER_REFILL_SCOUT_EMPTY",
                {
                    "model": last_model,
                    "attempts": attempts,
                    "total_returned": total_returned,
                    "reject_reasons": dict(reject_reasons),
                    "defect_count": len(defect_list),
                },
                level="WARNING",
            )
            raise _RefillBackendError("gpt_produced_zero_valid_seeds")
        return {
            "status": "REPLENISHED",
            "backend": "llm_router_gpt",
            "model": last_model,
            "added": len(added),
            "seed_ids": added,
            "rejected": rejected,
            "attempts": attempts,
            "reject_reasons": dict(reject_reasons),
        }
