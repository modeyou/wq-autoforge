"""Deterministic SUPER simulations and resumable candidate screening."""

from dataclasses import asdict, dataclass
from itertools import product
from pathlib import Path
import time
from uuid import uuid4

from ..brain.client import BrainError, BrainHTTPError, CaptchaRequiredError
from ..brain.pnl_cache import paginated
from ..db.store import DuplicateSimulation
from ..engine.scheduler import compute_budget_snapshot
from ..gates.checks import RA_CHECK_NAMES, check_evidence, evaluate_super_alpha_candidate, parse_alpha_checks
from ..gates.correlation import compute_local_self_correlation, pnl_to_daily_returns, self_correlation_evidence
from ..gates.fingerprint import canonical_settings_dict, simulation_fingerprint
from ..gates.robustness import audit_recent_3y_robustness
from ..notify.feishu import FeishuError
from ..ops.genius_rank import number, ny_now
from ._common import (BudgetExhausted, GuardedOSClient, PlatformBudgetExhausted, RegularTrackRunner,
                      RunInterrupted, _FAILURE, _live_choices, _metrics)

_SELECTIONS = ("1 - self_correlation", "(1 - self_correlation) * decay",
               "(1 - self_correlation) * short_count", "(1 - self_correlation) / (1 + turnover)")
_DECORR = ("stats = generate_stats(alpha); innerCorr = self_corr(stats.returns, 500); "
           "ic = if_else(innerCorr == 1.0, nan, innerCorr); maxCorr = reduce_max(ic); ")
_COMBOS = {"equal": "1", "decorr_5": _DECORR + "power(1 - maxCorr, 5)",
           "decorr_3": _DECORR + "power(1 - maxCorr, 3)", "inv_corr": _DECORR + "1 / (1 + maxCorr)"}
# Other RA checks vary with scope; the core Sharpe and Fitness checks must be present.
_REQUIRED_RA = {"LOW_SHARPE", "LOW_FITNESS"}
_UNAVAILABLE = {403, 404, 412}


@dataclass(frozen=True)
class GridItem:
    selection: str
    combo: str
    settings: dict

    @property
    def expression(self):
        return f"SELECTION: {self.selection}\nCOMBO: {self.combo}"

    @property
    def fingerprint(self):
        return simulation_fingerprint("SUPER", self.settings, {"selection": self.selection, "combo": self.combo})


class SuperAlphaTrackRunner(RegularTrackRunner):
    track = "super_alpha"

    def __init__(self, store, brain, router, tracks_cfg, notifier, pnl_cache, *,
                 plan=None, root_dir=Path("."), total_budget_limit=None, track_budget_limit=None, sim_gate=None):
        automatic = compute_budget_snapshot(tracks_cfg, plan, 0, {})["automatic_total_limit"]
        total = automatic if total_budget_limit is None else min(automatic, total_budget_limit)
        track_cap = total if track_budget_limit is None else min(total, track_budget_limit)
        super().__init__(store, brain, router, tracks_cfg, notifier, pnl_cache, plan=plan, root_dir=root_dir,
                         total_budget_limit=lambda: total, track_budget_limit=lambda: track_cap, sim_gate=sim_gate)

    def run_seed(self, seed, *, max_batches=8, sleep_fn=time.sleep):
        if seed["region"].upper() == "ALL":
            raise ValueError("SUPER does not support region=ALL")
        return super().run_seed({**seed, "region": seed["region"].upper(), "universe": seed["universe"].upper()},
                                max_batches=max_batches, sleep_fn=sleep_fn)

    def _init_seed(self):
        self.basket_pnl = {}
        self.crowded = False
        self.scan_elapsed = 0.0
        self.criteria = self.seed["stop_criteria_json"]

    def _notify(self, title, body, color, kind):
        if self.notifier is not None:
            try:
                self.notifier.send_card(title, body, color)
            except FeishuError:
                self._event("FEISHU_FAILED", {"kind": kind}, "WARNING")

    def _emit_replenishment_ticket(self, region, delay, pool_size, reason):
        key = f"sa_replenish:{region}:{delay}"
        now = time.time()
        last = self.store.get_runtime_kv(key)
        if last is not None and now - last < 86400:
            return
        preferred = self.cfg.super_alpha.preferred_pool_size
        self._event("SA_POOL_REPLENISHMENT_TICKET", {
            "region": region, "delay": delay, "pool_size": pool_size, "preferred_pool_size": preferred,
            "reason": reason, "suggested_track": "pyramid",
        }, "WARNING")
        self.store.set_runtime_kv(key, now)
        self._notify("SuperAlpha 成分池补充建议",
                     f"{region}/D{delay}：当前可用成分 {pool_size}，建议至少 {preferred}。"
                     "请通过 Pyramid 研究补充更多样的常规 Alpha。", "orange", "replenishment")

    def _pool_size(self, region, delay):
        components = []
        ids = set()
        for row in paginated(lambda **page: self._brain(
            "get_user_alphas", stage="OS", status="ACTIVE", **{"settings.region": region}, **page
        )):
            settings = row.get("settings") or {}
            if (settings.get("region") != region or type(settings.get("delay")) is not int
                    or settings["delay"] != delay or row.get("stage") != "OS" or row.get("status") != "ACTIVE"
                    or row.get("type") != "REGULAR"):
                continue
            aid = row.get("id")
            if not isinstance(aid, str) or not aid or aid in ids:
                raise BrainError("BRAIN SUPER component pool has a missing or duplicate alpha ID")
            ids.add(aid)
            value = number(row.get("prodCorrelation"))
            components.append(number((row.get("is") or {}).get("prodCorrelation")) if value is None else value)
        if region != "USA" or not components:
            return len(components)
        if all(value is None for value in components):
            self._event("SA_USA_PROD_CORR_UNAVAILABLE", {"region": region, "delay": delay}, "WARNING")
            return len(components)
        return sum(value is not None and value > 0 for value in components)

    def _axis(self, key, default, valid):
        values = self.criteria.get(key, list(default))
        if not isinstance(values, list) or not values or not all(valid(x) for x in values):
            raise ValueError(f"Invalid SUPER grid axis: {key}")
        return list(dict.fromkeys(values))

    def _grid(self, region, delay, pool_size, minimum):
        policy = self.cfg.super_alpha
        choices = _live_choices(self._brain("get_platform_setting_options"), "neutralization", region)
        defaults = [*policy.default_neutralizations, "FAST", "MARKET"] if choices else policy.default_neutralizations
        code = lambda x: isinstance(x, str) and bool(x.strip()) and len(x) <= 2000
        neuts = self._axis("neutralizations", defaults, code)
        neuts = [n.upper() for n in neuts if not choices or n.upper() in choices]
        if not neuts:
            raise ValueError("No SUPER neutralizations available for the seed region")
        limits = [n for n in (20, 18) if minimum <= n <= pool_size] or [pool_size]
        limits = self._axis("selection_limits", limits, lambda n: type(n) is int and n >= minimum)
        limits = list(dict.fromkeys(min(n, pool_size) for n in limits))
        selections = self._axis("selections", _SELECTIONS, code)
        if region == "USA":
            # Keep the filter outside the override so it applies to the entire score.
            selections = [f"({s}) * (prod_correlation > 0)" for s in selections]
        combos = self._axis("combos", _COMBOS, code)
        trades = self._axis("max_trade", ("ON",), lambda x: x in ("ON", "OFF"))
        seen = set()
        for selection_limit, selection, neutralization, combo, max_trade in product(
            limits, selections, neuts, combos, trades
        ):
            settings = canonical_settings_dict({
                "region": region, "universe": self.seed["universe"], "delay": delay,
                "decay": policy.decay, "neutralization": neutralization, "truncation": 0.08,
                "selectionLimit": selection_limit, "maxTrade": max_trade, "visualization": False,
            }, sim_type="SUPER")
            # Canonical type markers are for fingerprinting, not platform settings.
            settings.pop("type")
            settings.pop("__super__")
            item = GridItem(selection, _COMBOS.get(combo, combo), settings)
            fp = item.fingerprint
            if fp not in seen and not self.store.has_fingerprint(fp):
                seen.add(fp)
                yield item

    def _simulate(self, item):
        self._wait_ready()
        batch_id, fp = uuid4().hex, item.fingerprint
        batch = dict(batch_id=batch_id, run_id=self.run_id, phase="SUPER", sim_mode="FULL", status="RESERVED",
                     settings_json=item.settings)
        job = dict(run_id=self.run_id, batch_id=batch_id, fingerprint=fp, expression=item.expression,
                   settings_json=item.settings, sim_type="SUPER", status="RESERVED")
        location, uncertain, reserved = None, False, False
        try:
            with self._simulation_slot():
                self._wait_ready()
                day = ny_now().date().isoformat()
                if not self.store.reserve_simulations(
                    day, 1, self.total_budget_limit(), batch=batch, jobs=[job],
                    track=self.track, track_limit=self.track_budget_limit(),
                ):
                    self._ensure_platform_quota(day)
                    raise BudgetExhausted()
                reserved = True
                self.batches += 1
                self._event("SIMS_RESERVED", {"count": 1, "ny_date": day, "phase": "SUPER"})
                self._activity(batch_id=batch_id, phase="SUPER", location=None)
                for attempt in range(4):
                    self._wait_ready()
                    self._ensure_platform_quota(day)
                    uncertain = True
                    try:
                        location = self.brain.submit_single_simulation(
                            type="SUPER", selection=item.selection, combo=item.combo, settings=item.settings,
                        )
                        break
                    except BrainHTTPError as exc:
                        uncertain = exc.status_code >= 500
                        if exc.daily_sim_limit_reached:
                            raise PlatformBudgetExhausted() from exc
                        if exc.status_code != 429 or attempt == 3:
                            raise
                        wait = exc.retry_after or 45
                        self._event("SA_SIMULATION_BACKOFF", {
                            "retry_after": wait, "attempt": attempt + 1,
                        }, "WARNING")
                        self._wait(wait)
                self.store.update_batch(batch_id, "RUNNING", location=location)
                self._activity(location=location)
                remaining = 3600.0
                while remaining > 0:
                    started = time.monotonic()
                    progress = self._brain("check_simulation", location)
                    status = progress.get("status")
                    if status in _FAILURE:
                        self.store.finish_simulation(fp, {"status": status})
                        self.store.update_batch(batch_id, status)
                        self._event("BATCH_FAILED", {"batch_id": batch_id, "status": status}, "WARNING")
                        return None
                    if isinstance(aid := progress.get("alpha"), str) and aid:
                        self.store.record_super_simulation_result(batch_id, aid)
                        return self.store.get_simulation(fp)
                    wait = min(remaining, max(2, min(60, number(progress.get("retry_after")) or 5)))
                    self._wait(wait)
                    remaining -= max(wait, time.monotonic() - started)
                raise BrainError("BRAIN SUPER simulation polling timed out")
        except DuplicateSimulation:
            self._event("DUPLICATE_SIMULATION_SKIPPED", {"phase": "SUPER", "fingerprint": fp})
            return None
        except BudgetExhausted:
            raise
        except Exception as exc:
            status = ("INTERRUPTED" if location else "SUBMIT_UNKNOWN" if uncertain else
                      "NOT_SENT" if isinstance(exc, (RunInterrupted, CaptchaRequiredError)) else "ERROR")
            if reserved and not location and not uncertain:
                self._release_undelivered_batch(
                    day, batch_id, type(exc).__name__, http_status=getattr(exc.__cause__ or exc, "status_code", None),
                    platform_limit=isinstance(exc, PlatformBudgetExhausted),
                )
            elif reserved:
                self.store.update_batch(batch_id, status)
            raise
        finally:
            self._activity(batch_id=None, location=None)

    def _rest_if_due(self):
        now = time.monotonic()
        self.scan_elapsed += now - self.scan_started
        if self.work_window > 0 and self.scan_elapsed >= self.work_window:
            self._event("SA_SCAN_REST", {"rest_window_seconds": self.rest_window})
            self._activity(phase="SCAN_REST")
            self._wait(self.rest_window)
            self.scan_elapsed = 0.0
            self._activity(phase="PRODCORR")
        self.scan_started = time.monotonic()

    def _scan_wait(self, seconds):
        self._wait(seconds)
        self._rest_if_due()

    def _mutual_corr(self, aid, settings, daily):
        values = []
        for candidate in self.store.list_candidates(track=self.track, status="READY", limit=None):
            peer = candidate["alpha_id"]
            if peer == aid or any(candidate[key] != settings[key] for key in ("region", "delay")):
                continue
            if peer not in self.basket_pnl:
                self.basket_pnl[peer] = pnl_to_daily_returns(self._brain("get_alpha_pnl", peer))
            value, _ = compute_local_self_correlation(daily, {peer: self.basket_pnl[peer]})
            if value is None:
                return None, len(values)
            values.append(value)
        return max(values, default=0.0), len(values)

    def _screen(self, row):
        aid, fp, settings = (row[k] for k in ("alpha_id", "fingerprint", "settings_json"))
        evidence = dict(row["raw_summary_json"] or {})

        def conclude(outcome):
            self.store.finish_simulation(fp, {"raw_summary_json": {**evidence, "screening": outcome}})

        def reject(gate, **details):
            self._event("CANDIDATE_REJECTED", {"alpha_id": aid, "gate": gate, **details})
            conclude("REJECTED")

        self._activity(phase="SCREEN")
        alpha = self._brain("get_alpha_details", aid)
        actual = alpha.get("settings") or {}
        if (alpha.get("id", aid) != aid or alpha.get("type", "SUPER") != "SUPER"
                or any(k in actual and actual[k] != settings[k] for k in ("region", "universe", "delay"))):
            raise BrainError("BRAIN returned SUPER details that do not match the simulation")
        checks = parse_alpha_checks(alpha)
        metrics = _metrics(alpha)
        check_rows = (alpha.get("is") or {}).get("checks") or []
        if row["status"] == "SCREEN_PENDING":
            evidence.update(screening="PENDING", checks_available=checks.checks_available)
            self.store.finish_simulation(fp, {
                "status": "COMPLETE", **metrics, "two_year_sharpe": checks.two_year_sharpe,
                "operator_count": checks.operator_count, "failed_ra_count": checks.failed_ra_count
                if checks.checks_available else None, "failed_ppa_count": checks.failed_ppa_count
                if checks.checks_available else None, "raw_summary_json": evidence,
            }, check_evidence(aid, check_rows))
        if existing := self.store.get_candidate(aid):
            conclude("READY" if existing["status"] == "READY" else "REVIEWED")
            if existing["track"] == self.track and existing["status"] == "READY":
                self.ready.append(aid)
            return
        passed = {c["name"] for c in check_rows if c.get("result") == "PASS"}
        if (not checks.checks_available or checks.failed_ra_count or not _REQUIRED_RA <= passed
                or any(c["name"] in RA_CHECK_NAMES and c.get("result") != "PASS" for c in check_rows)):
            return reject("ra_checks", failed_ra_count=checks.failed_ra_count,
                          missing_required=sorted(_REQUIRED_RA - passed))
        policy = self.cfg.super_alpha
        sharpe, fitness = metrics["sharpe"], metrics["fitness"]
        top_tier_possible = sharpe is not None and fitness is not None and any(
            sharpe > t.min_sharpe and fitness > t.min_fitness for t in (policy.tier_36, policy.tier_35))
        eligible_a = sharpe is not None and fitness is not None and sharpe >= 2.0 and fitness >= 1.5
        if not (top_tier_possible or eligible_a):
            return reject("is_metrics")
        try:
            pnl = self._brain("get_alpha_pnl", aid)
            daily = pnl_to_daily_returns(pnl)
            if not daily:
                return reject("self_corr_unavailable")
            if self.os_pool is None:
                self.os_pool = self.pnl_cache.sync_region(GuardedOSClient(self), settings["region"], alpha_type="SUPER")
            own, self_peer_count = 0.0, 0
            if self.os_pool:
                own, _, self_peer_count = self_correlation_evidence(
                    daily, {p: v for p, v in self.os_pool.items() if p != aid})
        except BrainHTTPError as exc:
            if exc.status_code not in _UNAVAILABLE:
                raise
            return reject("self_corr_unavailable", http_status=exc.status_code)
        if own is None or own >= 0.70:
            self.crowded |= own is not None
            return reject("self_corr", value=own)
        try:
            mutual, mutual_peer_count = self._mutual_corr(aid, settings, daily)
        except BrainHTTPError as exc:
            if exc.status_code not in _UNAVAILABLE:
                raise
            return reject("mutual_corr_unavailable", http_status=exc.status_code)
        if mutual is None or (not top_tier_possible and mutual > policy.tier_a.max_mutual_corr):
            return reject("mutual_corr", value=mutual)

        yearly_status = None
        try:
            yearly = self._brain("get_alpha_yearly_stats", aid)
        except BrainHTTPError as exc:
            if exc.status_code not in _UNAVAILABLE:
                raise
            yearly, yearly_status = None, exc.status_code
        robust = audit_recent_3y_robustness(yearly, pnl, alpha, self.cfg, reject_on_verified_failure=True)
        report = asdict(robust)
        report["self_peer_count"] = self_peer_count
        report["mutual_peer_count"] = mutual_peer_count
        if yearly_status is not None:
            report["yearly_stats_http_status"] = yearly_status
        if robust.verdict == "REJECT":
            return reject("robustness", report=report)
        if robust.verdict == "UNVERIFIED":
            report["verdict"] = "UNAVAILABLE"

        self._activity(phase="PRODCORR")
        self.scan_started = time.monotonic()
        try:
            self._rest_if_due()
            production = number(self._prod_corr(aid, sleep_fn=self._scan_wait).get("max"))
        except BrainHTTPError as exc:
            if exc.status_code not in _UNAVAILABLE:
                raise
            return reject("prod_corr_unavailable", http_status=exc.status_code)
        finally:
            self.scan_elapsed += time.monotonic() - self.scan_started
        report["self_corr_contamination_warning"] = production is not None and abs(production - own) < 0.01
        ok, tier, reasons = evaluate_super_alpha_candidate(alpha, self.cfg, prod_corr=production, mutual_corr=mutual)
        if tier == "B" and not eligible_a:
            ok, reasons = False, ["IS metrics below fallback floor"]
        if not ok:
            self.crowded |= production is not None and 0.50 < production <= 1
            return reject("super_alpha_checks", reasons=reasons, prod_corr=production, mutual_corr=mutual, report=report)
        if tier == "B" and reasons:
            report["shortfalls"] = reasons

        selection, combo = row["expression"].removeprefix("SELECTION: ").split("\nCOMBO: ", 1)
        selection_desc = f"Select up to {settings['selectionLimit']} components by {selection[:350]}."
        combo_desc = ("Combine selected components with equal weights." if combo == "1"
                      else f"Weight selected components using {combo[:350]}.")
        status = "REVIEW_B" if tier == "B" else "READY"
        self.store.upsert_candidate(
            **checks.qualification(alpha, default_type="SUPER"),
            alpha_id=aid, run_id=self.run_id, seed_id=self.seed["seed_id"], track=self.track, tier=tier,
            **{k: settings[k] for k in ("region", "universe", "delay")}, dataset_id=self.seed.get("dataset_id"),
            expression=row["expression"], settings_json=settings, metrics_json=metrics,
            robustness_verdict=report["verdict"], robustness_json=report, self_corr=own, mutual_corr=mutual,
            prod_corr=production, status=status, description=f"{selection_desc}\n\n{combo_desc}")
        (self.ready if status == "READY" else self.reviewed).append(aid)
        self.basket_pnl[aid] = daily
        conclude(status)
        self._event(f"CANDIDATE_{status}", {"alpha_id": aid, "tier": tier, "prod_corr": production, "mutual_corr": mutual})
        if tier in {"36", "35"}:
            self._notify(f"SuperAlpha {tier} 候选", f"`{aid}` · {settings['region']} · ProdCorr {production:.3f}",
                         "green", "candidate")
        if policy.auto_set_properties:
            try:
                self._brain("set_alpha_properties", aid, color="BLUE" if tier in {"36", "35"} else "YELLOW",
                            selection_description=selection_desc, combo_description=combo_desc)
                self.store.mark_candidate_tagged(aid)
            except CaptchaRequiredError:
                raise
            except BrainError as exc:
                self._event("CANDIDATE_TAG_FAILED", {"alpha_id": aid, "error": type(exc).__name__}, "WARNING")

    def _pipeline(self):
        region, delay = self.seed["region"], self.seed["delay"]
        minimum = max(10, self.cfg.super_alpha.min_pool_size)
        preferred = self.cfg.super_alpha.preferred_pool_size
        max_sims = self.criteria.get("max_sims", 8)
        self.work_window = number(self.criteria.get("work_window_seconds", 1800))
        self.rest_window = number(self.criteria.get("rest_window_seconds", 1800))
        if type(max_sims) is not int or max_sims < 1 or any(
            value is None or value < 0 for value in (self.work_window, self.rest_window)
        ):
            raise ValueError("Invalid SUPER simulation limit or pacing window")
        pending = self.store.pending_super_screenings(self.seed["seed_id"])
        for row in pending:
            self._screen(row)

        pool_size = self._pool_size(region, delay)
        scope = {"region": region, "delay": delay, "pool_size": pool_size}
        if pool_size < minimum:
            self._event("SA_POOL_INSUFFICIENT", {**scope, "min_required": minimum}, "WARNING")
            self._emit_replenishment_ticket(**scope, reason="pool_below_min")
            return ("DONE" if self.ready else "EXHAUSTED"), f"OS component pool below minimum {minimum}"
        if pool_size < preferred:
            self._event("SA_POOL_CROWDED_WARNING", {**scope, "preferred_pool_size": preferred}, "WARNING")
            self._emit_replenishment_ticket(**scope, reason="pool_below_preferred")

        for item in self._grid(region, delay, pool_size, minimum):
            if self.batches >= min(max_sims, self.max_batches):
                break
            if row := self._simulate(item):
                self._screen(row)
        if not self.ready and self.crowded:
            self._emit_replenishment_ticket(**scope, reason="pool_crowded")
        if self.ready or self.reviewed:
            return "DONE", "qualified candidates" if self.ready else "review candidates"
        return "EXHAUSTED", "no candidate cleared SUPER screening"
