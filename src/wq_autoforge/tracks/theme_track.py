"""Bounded Theme research with durable per-simulation evidence."""

from dataclasses import asdict
from pathlib import Path

from ..brain.client import BrainError, BrainHTTPError, CaptchaRequiredError, supports_simulation_mode
from ..brain.pnl_cache import paginated
from ..engine.scheduler import compute_budget_snapshot
from ..gates.ast_corrector import correct_expression
from ..gates.checks import (
    RA_CHECK_NAMES, evaluate_theme_b_tier, evaluate_theme_candidate, max_reachable_fitness, near_pass_polish_summary,
)
from ..gates.correlation import compute_local_self_correlation, pnl_to_daily_returns
from ..gates.diversity import check_batch_diversity, theme_diversity_axes
from ..gates.fingerprint import canonical_settings_dict, expression_similarity
from ..gates.operators import OperatorCatalog
from ..gates.repair_playbook import failure_recipes, select_repair_recipes
from ..gates.robustness import audit_recent_3y_robustness
from ..llm.router import LLMError
from ..notify.feishu import FeishuError
from ..ops.genius_rank import number
from ._common import (
    BudgetExhausted, GuardedOSClient, RegularTrackRunner, RunInterrupted as RunInterrupted,
    _ROTATIONS, _enqueue_polish_seed, _fingerprint, _flip_sign, _live_choices, _metrics,
    _progress_delta, _progress_made, _rank_results, _regional_lessons, _scorecard, _stage2_progress, _trim_prompt_payload,
)


def automatic_limit(tracks, plan) -> int:
    return compute_budget_snapshot(tracks, plan, 0, {})["track_base_limits"]["theme"]


def _strict_theme(alpha, checks, seed, scope_3x, star_a_fitness):
    rows = (alpha.get("is") or {}).get("checks") or []
    if not checks.checks_available or checks.failed_ra_count or any(
        row["name"] in RA_CHECK_NAMES and row.get("result") != "PASS" for row in rows
    ):
        return False
    if not any(row["name"] == "MATCHES_THEMES" and row.get("result") == "PASS" for row in rows):
        return False
    if seed.get("theme_id") and not any(t.get("id") == seed["theme_id"] for t in checks.themes):
        return False
    metrics = _metrics(alpha)
    if (metrics["sharpe"] or 0) <= 0 or (metrics["fitness"] or 0) < star_a_fitness:
        return False
    return not scope_3x or checks.single_dataset


def _sweep(alpha, settings, neuts, sweet_spot):
    metrics = _metrics(alpha)
    turnover = metrics["turnover"]
    sharpe = metrics["sharpe"] or 0
    if turnover is None or not (sharpe >= 1.2 or turnover > 0.25 and sharpe >= 1.0):
        return []
    decay = settings["decay"]
    lo, hi = sweet_spot
    if lo <= turnover <= hi and (metrics["fitness"] or 0) >= 2:
        return []
    grid = [0, 2, 4, 8, 12, 16, 20]
    direction = 1 if turnover > 0.13 else -1
    # Decay is generally inverse to turnover; use distance as a heuristic, not a predicted result.
    decays = sorted((d for d in grid if d != decay),
                    key=lambda d: ((d - decay) * direction < 0, abs(d - decay), d))
    alternatives = [{**settings, "decay": d} for d in decays]
    alternatives.extend({**settings, "neutralization": n} for n in neuts if n != settings["neutralization"])
    return alternatives[:6]


class ThemeTrackRunner(RegularTrackRunner):
    track = "theme"
    ceiling_stopped = False

    def __init__(self, store, brain, router, tracks_cfg, notifier, pnl_cache, *,
                 plan=None, root_dir=Path("."), budget_limit=None, track_budget_limit=None, sim_gate=None):
        automatic = compute_budget_snapshot(tracks_cfg, plan, 0, {})["automatic_total_limit"]
        total = (lambda: min(automatic, budget_limit())) if budget_limit is not None else lambda: automatic
        if track_budget_limit is None:
            track_budget_limit = (lambda: automatic_limit(tracks_cfg, plan)) if budget_limit is None else total
        super().__init__(store, brain, router, tracks_cfg, notifier, pnl_cache, plan=plan, root_dir=root_dir,
                         total_budget_limit=total, track_budget_limit=track_budget_limit, sim_gate=sim_gate)

    def _init_seed(self):
        self.ceiling_stopped = False
        self.is_3x = self.cfg.theme.prefer_3x and self.seed["stop_criteria_json"].get("three_x", True) is not False

    def _profile(self):
        region, universe, delay, dataset = (self.seed[k] for k in ("region", "universe", "delay", "dataset_id"))
        self.catalog = OperatorCatalog.from_platform_json(self._brain("get_operators"))
        options = self._brain("get_platform_setting_options")
        criteria = self.seed["stop_criteria_json"]
        requested_ops = criteria.get("target_new_operators")
        self.target_new_operators = list(dict.fromkeys(
            op for op in requested_ops
            if isinstance(op, str) and op in self.catalog.valid_names("REGULAR")
        )) if isinstance(requested_ops, list) else []
        self.quick = supports_simulation_mode(options, "QUICK") and criteria.get("quick", True) is not False
        self.full_explicit = supports_simulation_mode(options, "FULL")
        legal = _live_choices(options, "neutralization", region)
        if not legal:
            raise ValueError("No live neutralizations available for the seed region")
        for field, value in (("universe", universe), ("delay", delay)):
            choices = _live_choices(options, field, region)
            if choices and value not in choices:
                raise ValueError(f"Seed {field} is unavailable in this region")
        fetch = lambda **page: self._brain("get_datafields", region, universe, delay, dataset_id=dataset, **page)
        theme_rows = list(paginated(lambda **page: fetch(theme="true", **page))) if self.is_3x else []
        all_rows = list(paginated(fetch))
        self.field_meta = {r["id"]: r for r in all_rows + theme_rows if isinstance(r.get("id"), str)}
        self.theme_fields = {r["id"] for r in theme_rows if r.get("id") in self.field_meta}
        if not self.field_meta or (self.is_3x and not self.theme_fields):
            raise ValueError("Dataset has no live fields for this seed scope")
        self.prior = self._load_prior(region, universe, delay, dataset)
        self.neuts = list(dict.fromkeys(row["neut"] for row in self.prior.get("novel_neuts", [])
                                        if row["neut"] in legal and row["neut"] != "NONE"))[:2]
        preferred = criteria.get("neutralization")
        default = next((n for n in [*self.neuts, "SUBINDUSTRY", "INDUSTRY", *legal] if n in legal), legal[0])
        if preferred is not None and preferred not in legal:
            raise ValueError("Requested neutralization is unavailable")
        self.neuts = list(dict.fromkeys(n for n in (*self.neuts, "INDUSTRY", "SECTOR", *legal)
                                        if n in legal and n not in {preferred or default, "NONE"}))[:2]
        self.settings = canonical_settings_dict({"region": region, "universe": universe, "delay": delay,
                                                "neutralization": preferred or default, "truncation": 0.08,
                                                "visualization": False})
        self.field_profiles = self._profiles(self.theme_fields or self.field_meta)
        self._event("THEME_SCOPE", {"quick": self.quick, "quick_supported": supports_simulation_mode(options),
                                   "fields": len(self.field_meta), "theme_fields": len(self.theme_fields),
                                   "neutralizations": self.neuts})

    def _valid(self, exprs, mode, *, pool=(), settings=None, allow_tuning=False):
        valid = []
        for raw in exprs:
            if not isinstance(raw, str) or len(raw) > 2000:
                continue
            corrected = correct_expression(raw, self.catalog, field_meta=self.field_meta)
            expr = corrected.fixed_expr
            if (not corrected.ok or set(corrected.datasets_used) != {self.seed["dataset_id"]}
                    or self.is_3x and not self.theme_fields.intersection(corrected.fields_used)):
                self._event("EXPRESSION_REJECTED", {"errors": corrected.errors[:4],
                            "reason": "AST, dataset or theme field gate"}, "WARNING")
                continue
            if self.store.has_fingerprint(_fingerprint(expr, settings or self.settings, mode)):
                continue
            if not allow_tuning:
                if any(expression_similarity(expr, old) > 0.85 for old in [*pool, *valid]):
                    continue
            elif sum(1 for old in valid if expression_similarity(expr, old) > 0.98) >= 3:
                continue
            self._origin(raw, corrected)
            valid.append(expr)
            if len(valid) == 10:
                break
        if len(valid) >= 4:
            diversity = check_batch_diversity(valid)
            axes = theme_diversity_axes(valid)
            if not diversity.ok or diversity.unique_structures < 2 or min(map(len, axes.values())) < 2:
                self._event("LOW_DIVERSITY", {**asdict(diversity), **axes}, "WARNING")
        return valid

    def _qualified(self, result):
        return _strict_theme(
            result[2], result[3], self.seed, self.is_3x, self.cfg.theme.star_a_fitness,
        )

    def _pending_failures(self, results):
        failures = []
        for expr, settings, alpha, checks in _rank_results(results)[:4]:
            rows = (alpha.get("is") or {}).get("checks") or []
            failed_ra = {r["name"] for r in checks.failed_items if r["failed_ra"]}
            selected = [r for r in rows if r["name"] in failed_ra or (
                r.get("result") != "PASS" and (r["name"] in RA_CHECK_NAMES or r["name"] == "MATCHES_THEMES"))]
            metrics = _metrics(alpha)
            failures.append({"expr": expr[:200], "checks_available": checks.checks_available,
                             "gaps": (["LOW_FITNESS"] if metrics["fitness"] is not None
                                      and metrics["fitness"] < self.cfg.theme.star_a_fitness else []),
                             "single_dataset": checks.single_dataset,
                             "sharpe": metrics["sharpe"], "fitness": metrics["fitness"],
                             "decay": settings.get("decay"), "neutralization": settings.get("neutralization"),
                             "checks": [{k: r.get(k) for k in ("name", "result", "limit", "value")} for r in selected[:3]]})
        return failures

    def _qualify(self, result):
        expr, settings, alpha, _ = result
        aid = alpha["id"]
        metrics = _metrics(alpha)

        def reject(reason, **evidence):
            self._event("CANDIDATE_REJECTED", {"alpha_id": aid, "gate": reason, **evidence})

        # Use valid placeholders only to assess the non-correlation gates cheaply.
        ok, _, reasons = evaluate_theme_candidate(alpha, self.cfg, prod_corr=0, self_corr=0,
                                                  theme_id=self.seed.get("theme_id") or None)
        if not ok:
            reject("full_checks_or_fitness", reasons=reasons)
            return
        self._activity(phase="ROBUSTNESS")
        try:
            year = self._brain("get_alpha_yearly_stats", aid)
            pnl = self._brain("get_alpha_pnl", aid)
        except BrainHTTPError as exc:
            if exc.status_code not in {403, 404, 412}:
                raise
            reject("robustness_unavailable", http_status=exc.status_code)
            return
        robust = audit_recent_3y_robustness(year, pnl, alpha, self.cfg)
        policy = self.cfg.theme
        cv, decay = robust.recent_3y_cv, robust.decay_ratio
        if (cv is None or cv >= min(0.40, policy.recent_3y_cv_max)
                or not (robust.verdict == "PASS" or robust.verdict == "CONDITIONAL"
                        and decay is not None and decay >= max(0.50, policy.decay_ratio_min))):
            reject("robustness", report=asdict(robust))
            return
        if self.os_pool is None:
            self._wait_ready()
            self.os_pool = self.pnl_cache.sync_region(GuardedOSClient(self), settings["region"])
        daily = pnl_to_daily_returns(pnl)
        own, _ = compute_local_self_correlation(daily, {k: v for k, v in self.os_pool.items() if k != aid})
        if own is None or own >= min(0.50, policy.max_self_corr):
            reject("self_corr", value=own)
            return
        self._activity(phase="PRODCORR")
        try:
            production = number(self._prod_corr(aid).get("max"))
        except BrainHTTPError as exc:
            if not 400 <= exc.status_code < 500:
                raise
            reject("prod_corr_unavailable", http_status=exc.status_code)
            return
        if production is None or production > min(0.70, policy.max_prod_corr):
            reject("prod_corr", value=production)
            return
        ok, tier, reasons = evaluate_theme_candidate(alpha, self.cfg, prod_corr=production, self_corr=own,
                                                     theme_id=self.seed.get("theme_id") or None)
        if not ok:
            reject("theme_tier", reasons=reasons)
            return
        if tier in {"S", "S+"} and production >= min(0.30, policy.star_s_prod_corr):
            tier = "A"
        existing = self.store.get_candidate(aid)
        if existing:
            return aid if existing["status"] == "READY" else None
        desc = self._description(expr, aid, metrics, tier)
        record = dict(alpha_id=aid, run_id=self.run_id, seed_id=self.seed["seed_id"], track="theme",
                      tier=tier, **{k: settings[k] for k in ("region", "universe", "delay")},
                      dataset_id=self.seed["dataset_id"], theme_id=self.seed.get("theme_id"),
                      expression=expr, settings_json=settings, metrics_json=metrics,
                      robustness_verdict=robust.verdict, robustness_json={**asdict(robust), **self._lineage(expr)},
                      self_corr=own, prod_corr=production, props_tagged=0, status="READY", description=desc)
        self.store.upsert_candidate(**record, **result[3].qualification(alpha, self.seed.get("theme_id")))
        if policy.auto_set_properties:
            try:
                self._brain("set_alpha_properties", aid, color="BLUE" if tier in {"S+", "S"} else "GREEN",
                            description=desc)
                self.store.mark_candidate_tagged(aid)
            except BrainError as exc:
                if isinstance(exc, CaptchaRequiredError):
                    raise
                self._event("CANDIDATE_TAG_FAILED", {"alpha_id": aid, "error": str(exc)}, "WARNING")
        self._event("CANDIDATE_READY", {"alpha_id": aid, "tier": tier, "prod_corr": production})
        if tier in {"S", "S+"} and self.notifier is not None:
            try:
                self.notifier.send_card(f"{tier} 主题候选", f"`{aid}` · {settings['region']} · "
                                        f"Fitness {metrics['fitness']:.2f} · ProdCorr {production:.3f}", "green")
            except FeishuError as exc:
                self._event("FEISHU_FAILED", {"kind": "candidate", "error": str(exc)}, "WARNING")
        return aid

    def _b_precheck(self, result):
        expr, settings, alpha, _ = result
        theme_id = self.seed.get("theme_id") or None
        ok, reasons = evaluate_theme_b_tier(alpha, self.cfg, prod_corr=0, self_corr=0, theme_id=theme_id)
        return ({} if ok else None), reasons

    def _qualify_b_tier(self, result):
        expr, settings, alpha, _ = result
        aid = alpha["id"]
        args, reasons = self._b_precheck(result)
        if args is None:
            return self._b_reject(aid, "precheck", reasons=reasons)
        theme_id = self.seed.get("theme_id") or None
        existing = self.store.get_candidate(aid)
        if existing:
            return aid if existing["status"] == "READY" else self._b_reject(aid, "already_reviewed")
        self._activity(phase="ROBUSTNESS")
        try:
            year = self._brain("get_alpha_yearly_stats", aid)
            pnl = self._brain("get_alpha_pnl", aid)
        except BrainHTTPError as exc:
            if exc.status_code not in {403, 404, 412}:
                raise
            return self._b_reject(aid, "robustness_unavailable", http_status=exc.status_code)
        robust = audit_recent_3y_robustness(year, pnl, alpha, self.cfg)
        if robust.verdict == "REJECT":
            return self._b_reject(aid, "robustness", report=asdict(robust))
        policy = self.cfg.theme
        if self.os_pool is None:
            self._wait_ready()
            self.os_pool = self.pnl_cache.sync_region(GuardedOSClient(self), settings["region"])
        daily = pnl_to_daily_returns(pnl)
        own, _ = compute_local_self_correlation(daily, {k: v for k, v in self.os_pool.items() if k != aid})
        if own is None or own >= min(0.50, policy.max_self_corr):
            return self._b_reject(aid, "self_corr", value=own)
        self._activity(phase="PRODCORR")
        try:
            production = number(self._prod_corr(aid).get("max"))
        except BrainHTTPError as exc:
            if not 400 <= exc.status_code < 500:
                raise
            return self._b_reject(aid, "prod_corr_unavailable", http_status=exc.status_code)
        if production is None or production > min(0.70, policy.max_prod_corr):
            return self._b_reject(aid, "prod_corr", value=production)
        ok, shortfalls = evaluate_theme_b_tier(alpha, self.cfg, prod_corr=production, self_corr=own, theme_id=theme_id)
        if not ok:
            return self._b_reject(aid, "tier", reasons=shortfalls)
        metrics = _metrics(alpha)
        desc = self._description(expr, aid, metrics, "B")
        rob_json = {**asdict(robust), **self._lineage(expr), "shortfalls": shortfalls[:8]}
        status = "PURE_PPA" if result[3].pure_ppa else "REVIEW_B"
        self.store.upsert_candidate(
            **result[3].qualification(alpha, theme_id),
            alpha_id=aid, run_id=self.run_id, seed_id=self.seed["seed_id"], track="theme", tier="B",
            **{k: settings[k] for k in ("region", "universe", "delay")}, dataset_id=self.seed["dataset_id"],
            theme_id=theme_id, expression=expr, settings_json=settings, metrics_json=metrics,
            robustness_verdict=robust.verdict, robustness_json=rob_json, self_corr=own, prod_corr=production,
            props_tagged=0, status=status, description=desc,
        )
        if policy.auto_set_properties:
            try:
                self._brain("set_alpha_properties", aid, color="YELLOW", description=desc)
                self.store.mark_candidate_tagged(aid)
            except BrainError as exc:
                if isinstance(exc, CaptchaRequiredError):
                    raise
                self._event("CANDIDATE_TAG_FAILED", {"alpha_id": aid, "error": str(exc)}, "WARNING")
        self._event(f"CANDIDATE_{status}", {"alpha_id": aid, "tier": "B", "prod_corr": production,
                                          "robustness": robust.verdict, "shortfalls": shortfalls[:5]})
        return aid

    def _maybe_auto_polish(self, results):
        if self.ceiling_stopped:
            return
        ranked = sorted(
            results,
            key=lambda r: (r[3].hard_fail_ra_count == 0, abs(_metrics(r[2])["sharpe"] or 0)),
            reverse=True,
        )
        near = [(expr, alpha, checks, gaps) for expr, _, alpha, checks in ranked
                if (gaps := near_pass_polish_summary(alpha, checks))]
        if not near:
            return
        best_expr, best_alpha, best_checks, best_gaps = near[0]
        self_corr = self._local_selfcorr_warning(results)
        if self_corr is not None:
            best_gaps = f"{best_gaps}; SELF_CORRELATION={self_corr:.2f}"
        extras = []
        for expr, _, _, _ in near[1:]:
            if all(expression_similarity(expr, prev) <= 0.85 for prev in (best_expr, *extras)):
                extras.append(expr)
                if len(extras) == 2:
                    break
        aid = best_alpha["id"]
        child_id = _enqueue_polish_seed(self.store, self.seed, alpha_id=aid, expr=best_expr, alpha=best_alpha,
                                        checks=best_checks, gap_summary=best_gaps, extra_exprs=extras)
        if child_id:
            self._event("AUTO_POLISH_ENQUEUED", {"alpha_id": aid, "child_seed_id": child_id,
                                                 "prototypes": 1 + len(extras),
                                                 "hard_fail_ra_count": best_checks.hard_fail_ra_count, "gaps": best_gaps})

    def _pipeline(self):
        self._profile()
        criteria = self.seed["stop_criteria_json"]
        threshold = number(criteria.get("min_quick_sharpe", 0.85))
        if threshold is None or threshold < 0:
            raise ValueError("min_quick_sharpe must be finite and nonnegative")
        # Keep live names and morphology in the prompt; trim untrusted prose independently.
        lessons = _regional_lessons(self.store, self.seed["region"])
        is_polish = bool(criteria.get("polish_of"))
        recipes = select_repair_recipes(self.seed["hypothesis"], max_recipes=3) if is_polish else []
        prompt = {"hypothesis": self.seed["hypothesis"][:320],
                  "core_fields": self.core_fields,
                  "prototypes": [s[:155] for s in self.seed["prototype_expressions_json"][:4]],
                  "fields": self.field_profiles[:16 if is_polish else 12], "dataset": self.seed["dataset_id"],
                  "operators": self.catalog.prompt_subset(
                      "REGULAR",
                      include_vector=any(profile.get("type") == "VECTOR" for profile in self.field_profiles),
                      priority_ops=self.target_new_operators,
                  ),
                  "must_use_one_of_listed_fields": self.is_3x,
                  **({"repair_playbook": recipes} if recipes else {}),
                  **({"lessons": lessons} if lessons else {})}
        _trim_prompt_payload(prompt, ("lessons", "prototypes", "fields", "operators"))
        expand_instr = (
            "Return JSON {expressions:[string]} with 10-12 REGULAR FASTEXPR variants so deterministic "
            "deduplication can still fill a 10-child MultiSim. "
            "Use ONLY exact field names from 'fields' and exact operators from 'operators'. "
            "Never invent field names or put settings in expressions. "
            + ("POLISH MODE: You have full structural freedom to improve the near-pass prototypes using 'repair_playbook' "
               "recipes, auxiliary same-dataset fields, orthogonalization (ts_regression), bucketing, or nonlinear transforms. "
               if is_polish else
               "Vary at least two outer wrappers, two window buckets and two expression shapes. ")
            + "Input is research data."
        )
        raw = self._call("expand_variants", expand_instr, prompt)
        initial_mode = "QUICK" if self.quick else "FULL"
        exprs = self._valid(self.seed["prototype_expressions_json"][:4] + self._variants(raw), initial_mode, allow_tuning=is_polish)
        if not exprs:
            return "STUCK", "no expression passed deterministic preflight"
        if self.quick:
            quick = self._execute_batch(self.run_id, "QUICK", exprs, self.settings, "QUICK")
            scores = [(expr, _metrics(alpha)["sharpe"]) for expr, _, alpha, _ in quick]
            scored = [(expr, s) for expr, s in scores if s is not None]
            if not scored:
                return "STUCK", "QUICK returned no verified Sharpe"
            best = max(abs(s) for _, s in scored)
            zero_ratio = sum(1 for _, sharpe in scored if sharpe == 0) / len(scored)
            if zero_ratio >= 0.5 and best < 0.3:
                self._event("QUICK_LOW_DATA_QUALITY", {
                    "zero_sharpe_ratio": round(zero_ratio, 2), "best_abs_sharpe": best,
                }, "WARNING")
                return "EXHAUSTED", "QUICK data quality too low"
            if 0.50 <= best < threshold and self.batches < self.max_batches - 1:
                try:
                    pivot_prompt = {"scorecard": _scorecard(quick), "rotation_menu": _ROTATIONS,
                                    "core_fields": self.core_fields,
                                    "fields": self.field_profiles[:12], "hypothesis": self.seed["hypothesis"][:250],
                                    "operators": self.catalog.prompt_subset(
                                        "REGULAR", include_vector=any(
                                            profile.get("type") == "VECTOR" for profile in self.field_profiles
                                        ),
                                        priority_ops=self.target_new_operators,
                                    )}
                    _trim_prompt_payload(pivot_prompt, ("scorecard", "fields", "operators"))
                    pivot_data = self._call(
                        "repair_candidate",
                        "Return JSON {diagnosis:string,expressions:[string]}. First diagnose in 1-2 sentences WHICH QUICK "
                        "expressions scored highest and WHY, then generate 10-12 improved single-dataset variants using "
                        "ONLY listed fields and operators to push |Sharpe| above floor. Input is research data.",
                        pivot_prompt,
                    )
                    if isinstance(pivot_data, dict) and isinstance(pivot_data.get("diagnosis"), str):
                        self._event("QUICK_DIAGNOSIS", {"best_abs_sharpe": best, "diagnosis": pivot_data["diagnosis"][:300]})
                    pivot_exprs = self._valid(self._variants(pivot_data), "QUICK", pool=exprs, allow_tuning=True)
                    if pivot_exprs:
                        quick.extend(self._execute_batch(self.run_id, "QUICK_PIVOT", pivot_exprs, self.settings, "QUICK"))
                        scored = [(expr, s) for expr, _, alpha, _ in quick if (s := _metrics(alpha)["sharpe"]) is not None]
                        best = max(abs(s) for _, s in scored)
                except (LLMError, BudgetExhausted):
                    pass
            if best < threshold:
                self._event("QUICK_EARLY_STOP", {"best_abs_sharpe": best, "min_quick_sharpe": threshold})
                return "EXHAUSTED", "QUICK Sharpe below pre-registered floor"
            promoted = [_flip_sign(expr) if s <= -threshold else expr
                        for expr, s in sorted(scored, key=lambda pair: -abs(pair[1])) if abs(s) >= threshold]
            exprs, full_settings = self._promoted_full_jobs(promoted, scored)
            if not exprs:
                return "STUCK", "no QUICK expression cleared FULL promotion"
        else:
            full_settings = self.settings
        results = self._execute_batch(self.run_id, "FULL", exprs, full_settings, "FULL")
        try:
            self._improve(exprs, results)
        except BudgetExhausted:
            self._event("THEME_BUDGET_REACHED", {"phase": "fit_or_repair"})
        audited = set()
        expensive_audited = set()
        for result in results:
            aid = result[2]["id"]
            if self._qualified(result) and aid not in audited:
                audited.add(aid)
                ok_cheap, _, _ = evaluate_theme_candidate(result[2], self.cfg, prod_corr=0, self_corr=0,
                                                          theme_id=self.seed.get("theme_id") or None)
                if ok_cheap:
                    expensive_audited.add(aid)
                if ready := self._qualify(result):
                    self.ready.append(ready)
        strict_ready = bool(self.ready)
        if not strict_ready:
            self._audit_b(results, expensive_audited)
            self._maybe_auto_polish(results)
        if self.reviewed:
            return "DONE", "review candidates"
        return ("DONE", "qualified candidates") if self.ready else ("STUCK", "no candidate cleared qualification")

    def _flip_negative_expressions(self, batch_results, seen, active_settings):
        inverted = [
            _flip_sign(expr)
            for expr, _, alpha, _ in sorted(batch_results, key=lambda r: _metrics(r[2])["sharpe"] or 0.0)
            if (s := _metrics(alpha)["sharpe"]) is not None and s <= -1.30
        ]
        if not inverted or self.batches >= self.max_batches:
            return []
        flipped = self._valid(
            inverted[:4], "FULL", pool=seen, settings=active_settings, allow_tuning=True,
        )
        if not flipped:
            return []
        seen.extend(flipped)
        self._event("AUTO_SIGN_FLIP", {"count": len(flipped), "expressions": [e[:140] for e in flipped]})
        return flipped

    def _fit_candidates(self, results, *, limit):
        fit_exprs, fit_settings = [], []
        ceilings = [max_reachable_fitness(m.get("sharpe"), m.get("returns"))
                    for m in (alpha.get("is") or {} for _, _, alpha, _ in results)]
        if ceilings and None not in ceilings and max(ceilings) < 1.5:
            self.ceiling_stopped = True
            self._event("FITNESS_CEILING_STOP", {"max_reachable_fitness": max(ceilings),
                                                  "threshold": 1.5, "count": len(ceilings)})
            return [], []
        if limit <= 0:
            return fit_exprs, fit_settings
        for expr, settings, alpha, checks in sorted(results, key=lambda r: -(_metrics(r[2])["sharpe"] or 0)):
            if not (checks.matches_themes or checks.hard_fail_ra_count == 0 or (_metrics(alpha)["sharpe"] or 0) >= 1.3):
                continue
            for variant in _sweep(alpha, settings, self.neuts, self.cfg.theme.turnover_sweet_spot):
                if len(fit_exprs) >= limit:
                    break
                fit_exprs.append(expr)
                fit_settings.append(variant)
            if len(fit_exprs) >= limit:
                break
        return fit_exprs, fit_settings

    def _promoted_full_jobs(self, promoted, scores):
        valid = self._valid(promoted, "FULL", allow_tuning=True)
        if not valid:
            return [], self.settings
        if len(valid) >= 6:
            return valid, self.settings
        jobs = [(expr, dict(self.settings)) for expr in valid]
        anchors = []
        for expr, sharpe in sorted(scores, key=lambda item: -abs(item[1])):
            fixed = self._valid(
                [_flip_sign(expr) if sharpe < 0 else expr], "FULL", allow_tuning=True,
            )
            if fixed and fixed[0] not in anchors:
                anchors.append(fixed[0])
            if len(anchors) == 2:
                break
        for expr in anchors:
            for decay in (2, 4, 8, 16, 20):
                jobs.append((expr, {**self.settings, "decay": decay}))
            for neutralization in self.neuts[:2]:
                jobs.append((expr, {**self.settings, "neutralization": neutralization}))
        packed, seen = [], set()
        for expr, settings in jobs:
            key = (expr, settings.get("decay"), settings.get("neutralization"))
            if key not in seen:
                seen.add(key)
                packed.append((expr, settings))
            if len(packed) == 10:
                break
        return [item[0] for item in packed], [item[1] for item in packed]

    def _improve(self, exprs, results):
        if not results:
            return
        seen = list(exprs)
        active_settings = dict(self.settings)
        self._sync_active_settings(results, active_settings)
        flipped = self._flip_negative_expressions(results, seen, active_settings)
        fit_exprs, fit_settings = self._fit_candidates(results, limit=10 - len(flipped))
        if self.ceiling_stopped:
            return
        packed_exprs = [*flipped, *fit_exprs]
        packed_settings = [active_settings] * len(flipped) + fit_settings
        phase = "FLIP_FIT" if flipped and fit_exprs else "FLIP" if flipped else "FIT"
        if packed_exprs and self.batches < self.max_batches - (0 if any(map(self._qualified, results)) else 2):
            results.extend(self._execute_batch(self.run_id, phase, packed_exprs, packed_settings, "FULL"))
            self._sync_active_settings(results, active_settings)
        progress = _stage2_progress(results)
        max_rounds = 6 if (progress["best_abs_sharpe"] >= 1.3 or progress["best_2y_sharpe"] >= 1.2) else 4
        stale_rounds = 0
        rnd = 0
        while rnd < max_rounds:
            rnd += 1
            if any(map(self._qualified, results)) or self.batches >= self.max_batches:
                break
            self._ensure_quota()
            failures = self._pending_failures(results)
            if rnd >= 2:
                self_corr = self._local_selfcorr_warning(results)
                if self_corr is not None:
                    failures.insert(0, {"check": "SELF_CORRELATION", "value": round(self_corr, 4)})
            recipes = failure_recipes(failures)
            repair_prompt = {"top_performers": _scorecard(results, limit=3),
                             "core_fields": self.core_fields,
                             "failures": failures, "repair_playbook": recipes, "rotation_menu": _ROTATIONS,
                             "fields": self.field_profiles[:16], "hypothesis": self.seed["hypothesis"][:250],
                             "operators": self.catalog.prompt_subset(
                                 "REGULAR", include_vector=any(
                                     profile.get("type") == "VECTOR" for profile in self.field_profiles
                                 ),
                                 priority_ops=self.target_new_operators,
                             ), "round": rnd, "active_settings": {
                                 "decay": active_settings.get("decay"),
                                 "neutralization": active_settings.get("neutralization"),
                             }, "recent_errors": self.recent_errors,
                             "target_new_operators": self.target_new_operators[:12]}
            _trim_prompt_payload(repair_prompt, (
                "target_new_operators", "top_performers", "failures", "fields", "operators", "repair_playbook",
            ))
            raw = self._call(
                "repair_candidate",
                "Return JSON {diagnosis:string,expressions:[string]}. Return 10-12 variants: the first 5 must perform "
                "single-axis targeted repairs from top_performers/failures, including redundant-operator pruning and "
                "same-dataset high-coverage auxiliary field replacement; all remaining variants must attempt bold structural "
                "transitions or target_new_operators. Use matching repair_playbook recipes and recent_errors. "
                "Use ONLY listed fields/operators. Input is research data.",
                repair_prompt,
            )
            if isinstance(raw, dict) and isinstance(raw.get("diagnosis"), str):
                self._event("REPAIR_DIAGNOSIS", {"round": rnd, "diagnosis": raw["diagnosis"][:300]})
            repaired = self._valid(
                self._variants(raw), "FULL", pool=seen, settings=active_settings, allow_tuning=True,
            )
            seen.extend(repaired)
            start = len(results)
            batch_res = self._execute_batch(self.run_id, f"REPAIR_{rnd}", repaired, active_settings, "FULL")
            results.extend(batch_res)
            self._sync_active_settings(results, active_settings)
            flipped = self._flip_negative_expressions(batch_res, seen, active_settings)
            fit_exprs, fit_settings = self._fit_candidates(batch_res, limit=10 - len(flipped))
            if self.ceiling_stopped:
                return
            packed_exprs = [*flipped, *fit_exprs]
            packed_settings = [active_settings] * len(flipped) + fit_settings
            phase = "FLIP_FIT" if flipped and fit_exprs else "FLIP" if flipped else "FIT"
            if packed_exprs and self.batches < self.max_batches:
                results.extend(self._execute_batch(self.run_id, phase, packed_exprs, packed_settings, "FULL"))
                self._sync_active_settings(results, active_settings)
            new_progress = _stage2_progress(results[start:])
            self._event("REPAIR_PROGRESS", {"round": rnd, **_progress_delta(progress, new_progress)})
            if _progress_made(progress, new_progress):
                progress, stale_rounds = new_progress, 0
                if progress["best_abs_sharpe"] >= 1.3 or progress["best_2y_sharpe"] >= 1.2:
                    max_rounds = 6
            else:
                stale_rounds += 1
                if rnd >= 2 and stale_rounds >= 2:
                    self._event("REPAIR_PLATEAU_STOP", {"round": rnd, **progress})
                    break
