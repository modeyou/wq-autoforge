"""WebDataScope counts and deterministic qualification for the three tracks."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import TYPE_CHECKING, Any

from .ast_corrector import inspect_expression

if TYPE_CHECKING:
    from ..config import TracksConfig

RA_CHECK_NAMES = frozenset("""
HIGH_TURNOVER LOW_TURNOVER LOW_FITNESS LOW_RETURNS LOW_SHARPE
LOW_GLB_AMER_SHARPE LOW_GLB_APAC_SHARPE LOW_GLB_EMEA_SHARPE LOW_ASI_JPN_SHARPE
IS_LADDER_SHARPE LOW_2Y_SHARPE LOW_SUB_UNIVERSE_SHARPE LOW_ROBUST_UNIVERSE_SHARPE
LOW_AFTER_COST_ILLIQUID_UNIVERSE_SHARPE LOW_INVESTABILITY_CONSTRAINED_SHARPE
LOW_ROBUST_UNIVERSE_RETURNS CONCENTRATED_WEIGHT
""".split())
PPA_CHECK_NAMES = frozenset("""
LOW_TURNOVER HIGH_TURNOVER LOW_SUB_UNIVERSE_SHARPE LOW_ROBUST_UNIVERSE_SHARPE
LOW_ROBUST_UNIVERSE_SHARPE.WITH_RATIO LOW_ROBUST_UNIVERSE_RETURNS
LOW_INVESTABILITY_CONSTRAINED_SHARPE
""".split())
_WARNING_TRAPS = frozenset({"CONCENTRATED_WEIGHT", "LOW_2Y_SHARPE", "LOW_SHARPE", "IS_LADDER_SHARPE"})
_NON_FAILURE_STATES = {"PASS", "PENDING"}


def pure_ppa_evidence(regular, atom, powerpool, *, local_ppa=False, ra_failed=False):
    if atom == "PASS" or regular == "PASS" or powerpool == "FAIL":
        return False
    return ((regular == "FAIL" or ra_failed) and
            (local_ppa or (powerpool == "PASS" and atom == "FAIL")))


@dataclass(frozen=True)
class ParsedChecks:
    failed_ra_count: int
    failed_ppa_count: int
    failed_items: list[dict[str, Any]]
    warning_traps: list[str]
    matches_themes: bool
    single_dataset: bool
    operator_count: int | None
    two_year_sharpe: float | None
    risk_neutralized: dict[str, Any] | None
    themes: list[dict[str, Any]]
    checks_available: bool
    hard_fail_ra_count: int = 0
    warning_ra_items: list[dict[str, Any]] = field(default_factory=list)
    unmatched_themes: list[dict[str, Any]] = field(default_factory=list)
    atom_status: str = "UNKNOWN"
    regular_status: str = "UNKNOWN"
    powerpool_status: str = "UNKNOWN"
    ra_pending: bool = False
    ra_available: bool = False
    local_ppa: bool = False

    @property
    def matched_themes(self):
        return self.themes

    @property
    def pure_ppa(self):
        return pure_ppa_evidence(self.regular_status, self.atom_status, self.powerpool_status,
                                 local_ppa=self.local_ppa, ra_failed=self.hard_fail_ra_count > 0)

    def qualification(self, alpha, theme_id=None, *, default_type="REGULAR"):
        multipliers = [_number(t.get("multiplier")) for t in self.themes
                       if not theme_id or t.get("id") == theme_id]
        return dict(alpha_type=alpha.get("type", default_type), atom_status=self.atom_status,
                    regular_status=self.regular_status, powerpool_status=self.powerpool_status,
                    theme_multiplier=max((m for m in multipliers if m is not None), default=None))


def check_evidence(alpha_id, rows):
    return [dict(alpha_id=alpha_id, check_name=r["name"], result=r.get("result") or "MISSING",
                 limit_val=_number(r.get("limit")), actual_val=_number(r.get("value")),
                 raw_json=r if r["name"] == "MATCHES_THEMES" else None) for r in rows]


def _status(rows, names):
    states = {r.get("result") for r in rows if r["name"] in names}
    for state in ("FAIL", "PENDING"):
        if state in states:
            return state
    return "PASS" if states == {"PASS"} else "UNKNOWN"


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def parse_alpha_checks(alpha_details: dict[str, Any]) -> ParsedChecks:
    is_metrics = alpha_details.get("is") or {}
    checks = is_metrics.get("checks")
    if checks is not None and (not isinstance(checks, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in checks
    )):
        raise ValueError("is.checks must be a list of named check objects")
    ra_count = ppa_count = hard_fail_ra = 0
    failed_items = []
    warning_ra_items = []
    warning_traps = []
    theme_matches = []
    unmatched = []
    confirmed_match = False
    two_year_sharpes = []
    for row in checks or []:
        name, state = row["name"], row.get("result")
        is_failure = state not in _NON_FAILURE_STATES
        value = _number(row.get("value"))
        ra_fail = name in RA_CHECK_NAMES and is_failure
        if name in RA_CHECK_NAMES and state not in {"PASS", "PENDING", "WARNING"}:
            hard_fail_ra += 1
        if name in RA_CHECK_NAMES and state == "WARNING":
            warning_ra_items.append(row)
        ppa_fail = (name in PPA_CHECK_NAMES and is_failure) or (
            name == "LOW_SHARPE" and value is not None and value < 1
        )
        if ra_fail or ppa_fail:
            ra_count += ra_fail
            ppa_count += ppa_fail
            failed_items.append({**row, "failed_ra": ra_fail, "failed_ppa": ppa_fail})
        if name in _WARNING_TRAPS and state == "WARNING" and name not in warning_traps:
            warning_traps.append(name)
        if name == "LOW_2Y_SHARPE" and value is not None:
            two_year_sharpes.append(value)
        if name == "MATCHES_THEMES" and state in {"PASS", "WARNING"}:
            themes = row.get("themes") or []
            if not isinstance(themes, list) or any(not isinstance(theme, dict) for theme in themes):
                raise ValueError("MATCHES_THEMES.themes must be a list of theme objects")
            if state == "PASS":
                theme_matches.extend(themes)
                confirmed_match = True
            else:
                unmatched.extend(themes)

    classifications = alpha_details.get("classifications") or []
    labels = {
        re.sub(r"[^A-Z0-9]", "", value.rsplit(":", 1)[-1].upper())
        for classification in classifications
        for value in ((classification.get("id"), classification.get("name"))
                      if isinstance(classification, dict) else (classification,))
        if isinstance(value, str)
    }
    single_dataset = bool(labels & {"ATOM", "SINGLEDATASET"})
    atom = _status(checks or [], {"ATOM", "ATOM_SUBMISSION"})
    if labels & {"MULTIDATASET", "MULTIPLEDATASETS", "MULTIDATASETS"}:
        atom = "FAIL"
    if any(r["name"] in {"CONCENTRATED_WEIGHT", "LOW_2Y_SHARPE", "LOW_SHARPE"}
           and r.get("result") == "FAIL" for r in checks or []):
        atom = "FAIL"
    powerpool = _status(checks or [], {"POWER_POOL_SUBMISSION", "POWERPOOL_SUBMISSION"})
    correlation = _status(checks or [], {"POWER_POOL_CORRELATION"})
    if correlation == "FAIL" or (ppa_count and powerpool != "PENDING"):
        powerpool = "FAIL"
    elif powerpool != "FAIL" and (correlation == "PENDING" or any(
            r["name"] in PPA_CHECK_NAMES and r.get("result") == "PENDING" for r in checks or [])):
        powerpool = "PENDING"
    operators = (alpha_details.get("regular") or {}).get("operatorCount")
    ppa_rows = [r for r in checks or [] if r["name"] in PPA_CHECK_NAMES]
    local_ppa = (not ppa_count and (_number(is_metrics.get("sharpe")) or 0) >= 1
                 and type(operators) is int and 0 <= operators <= 8
                 and powerpool != "FAIL" and (ppa_rows or correlation == "PASS" or powerpool == "PASS")
                 and all(r.get("result") == "PASS" for r in ppa_rows))
    risk_neutralized = is_metrics.get("riskNeutralized")
    return ParsedChecks(
        failed_ra_count=ra_count, failed_ppa_count=ppa_count, failed_items=failed_items,
        warning_traps=warning_traps, matches_themes=confirmed_match, single_dataset=single_dataset,
        operator_count=operators if type(operators) is int and operators >= 0 else None,
        two_year_sharpe=min(two_year_sharpes) if two_year_sharpes else None,
        risk_neutralized=risk_neutralized if isinstance(risk_neutralized, dict) else None,
        themes=theme_matches, checks_available=bool(checks),
        unmatched_themes=unmatched, atom_status=atom, local_ppa=local_ppa,
        regular_status=_status(checks or [], {"REGULAR_SUBMISSION"}), powerpool_status=powerpool,
        ra_available=any(r["name"] in RA_CHECK_NAMES for r in checks or []),
        ra_pending=any(r["name"] in RA_CHECK_NAMES and r.get("result") == "PENDING" for r in checks or []),
        hard_fail_ra_count=hard_fail_ra, warning_ra_items=warning_ra_items,
    )


def max_reachable_fitness(sharpe, returns) -> float | None:
    if _number(sharpe) is None or _number(returns) is None:
        return None
    return abs(sharpe) * math.sqrt(abs(returns) / 0.125)


def yearly_rows(yearly_stats):
    """Accept named rows or the BRAIN schema and positional records."""
    columns = None
    rows = yearly_stats
    if isinstance(yearly_stats, dict):
        rows = yearly_stats.get("records")
        properties = (yearly_stats.get("schema") or {}).get("properties")
        if properties is not None:
            columns = [prop["name"] for prop in properties]
            if len(columns) != len(set(columns)):
                raise ValueError("yearly schema has duplicate columns")
    if not isinstance(rows, list):
        raise ValueError("yearly records are missing")
    for row in rows:
        if isinstance(row, (list, tuple)) and columns is not None and len(row) == len(columns):
            row = dict(zip(columns, row))
        if not isinstance(row, dict):
            raise ValueError("yearly record does not match its schema")
        if str(row.get("stage", "IS")).upper() != "IS":
            continue
        yield row


def signal_anomalies(metrics: dict, two_year_sharpe, *, quick=False) -> list[str]:
    """Apply the same veto to fresh IS summaries and historical simulation evidence."""
    reasons = []
    concentration = {row.get("result") for row in metrics.get("checks") or []
                     if row.get("name") == "CONCENTRATED_WEIGHT"}
    if "FAIL" in concentration:
        reasons.append("CONCENTRATED_WEIGHT")
    long, short = _number(metrics.get("longCount")), _number(metrics.get("shortCount"))
    sparse = long is not None and short is not None and long + short < 50
    if sparse:
        reasons.append("HOLDINGS_BELOW_50")
    yearly = metrics.get("yearlyStats") or metrics.get("yearly") or []
    if yearly:
        years = yearly_rows(yearly)
        recent = sorted(years, key=lambda row: str(row.get("year", "")))[-3:]
        if recent and all(_number(row.get("longCount")) == _number(row.get("shortCount")) == 0
                          and _number(row.get("returns")) == 0 for row in recent):
            reasons.append("RECENT_YEARS_FLAT")
    turnover = _number(metrics.get("turnover"))
    sharpe = _number(metrics.get("sharpe"))
    if two_year_sharpe == 0:
        reasons.append("ZERO_2Y_SHARPE")
    elif two_year_sharpe is not None and two_year_sharpe < 0 and (sharpe is None or sharpe >= 0):
        reasons.append("NONPOSITIVE_2Y_SHARPE")
    elif two_year_sharpe is not None and two_year_sharpe > 0 and sharpe is not None and sharpe < 0:
        reasons.append("REVERSED_2Y_DIRECTION")
    if turnover is not None and turnover >= 0.95 and (sparse or concentration & {"FAIL", "WARNING"}):
        reasons.append("HIGH_TURNOVER_CONCENTRATION")
    return reasons


def signal_evidence(alpha, parsed, *, quick=False):
    metrics = alpha.get("is") or {}
    return {
        "checks_available": parsed.checks_available,
        "signal_anomalies": signal_anomalies(metrics, parsed.two_year_sharpe, quick=quick),
        "longCount": _number(metrics.get("longCount")),
        "shortCount": _number(metrics.get("shortCount")),
        "max_reachable_fitness": None if quick else max_reachable_fitness(metrics.get("sharpe"), metrics.get("returns")),
    }


def compute_expected_fitness(sharpe: float, returns: float, turnover: float) -> float:
    """Expected fitness for nonnegative returns and turnover, supplied as fractions."""
    if any(_number(value) is None for value in (sharpe, returns, turnover)):
        raise ValueError("fitness inputs must be finite numbers")
    if returns < 0 or turnover < 0:
        raise ValueError("fitness requires nonnegative returns and turnover")
    return sharpe * math.sqrt(returns / max(turnover, 0.125))


def _check_bounds(reasons, name, value, *, lo=None, hi=None, strict_lo=False) -> None:
    if (value := _number(value)) is None:
        reasons.append(f"{name} is missing or invalid")
    elif lo is not None and value < lo:
        reasons.append(f"{name} {value:g} is below {lo:g}")
    elif strict_lo and value == lo:
        reasons.append(f"{name} must exceed {lo:g}")
    elif hi is not None and value > hi:
        reasons.append(f"{name} {value:g} exceeds {hi:g}")


def _check_ra(reasons, checks: ParsedChecks, require_zero: bool) -> None:
    if require_zero and not checks.ra_available:
        reasons.append("RA checks are missing")
    if require_zero and checks.ra_pending:
        reasons.append("RA checks are pending")
    if checks.regular_status == "FAIL" and checks.atom_status != "PASS":
        reasons.append("Regular submission failed")
    if require_zero and checks.failed_ra_count:
        reasons.append(f"Failed RA: {checks.failed_ra_count}")
    if checks.warning_traps:
        reasons.append(f"WARNING traps: {', '.join(checks.warning_traps)}")


def _margin_bp(metrics: dict[str, Any]) -> float | None:
    margin = _number(metrics.get("margin"))
    return margin * 10_000 if margin is not None else None


def _ppa_theme(theme: dict[str, Any]) -> bool:
    label = f"{theme.get('type', '')} {theme.get('name', '')}"
    return bool(re.search(r"\b(?:power[ _-]+pool|ppa)\b", label, re.IGNORECASE))


def evaluate_theme_candidate(
    alpha_details: dict[str, Any], cfg: TracksConfig, *,
    prod_corr: float | None = None, self_corr: float | None = None, theme_id: str | None = None,
) -> tuple[bool, str, list[str]]:
    """Require the platform theme match; 3X and low ProdCorr determine the top tiers."""
    policy = cfg.theme
    parsed = parse_alpha_checks(alpha_details)
    metrics = alpha_details.get("is") or {}
    reasons: list[str] = []
    _check_ra(reasons, parsed, policy.require_failed_ra_zero)
    themes = [theme for theme in parsed.themes if theme_id is None or theme_id == theme.get("id")]
    weighted_themes = [
        multiplier * (policy.ppa_theme_weight if _ppa_theme(theme) else 1.0)
        for theme in themes if (multiplier := _number(theme.get("multiplier"))) is not None
    ]
    matches = any(not _ppa_theme(theme) or policy.ppa_theme_weight > 0 for theme in themes)
    if theme_id is None and not parsed.themes:
        matches = parsed.matches_themes
    if policy.require_matches_themes and not matches:
        reasons.append("No eligible MATCHES_THEMES match")
    is_3x = max(weighted_themes, default=0.0) >= 3.0
    if is_3x and policy.require_single_dataset_for_3x and not parsed.single_dataset:
        reasons.append("3X theme requires a single-dataset classification")
    if policy.require_risk_neutralized and _number((parsed.risk_neutralized or {}).get("sharpe")) is None:
        reasons.append("Risk-neutralized metrics are missing")
    fitness = _number(metrics.get("fitness"))
    _check_bounds(reasons, "fitness", fitness, lo=policy.star_a_fitness)
    _check_bounds(reasons, "ProdCorr", prod_corr, lo=-1, hi=policy.max_prod_corr)
    _check_bounds(reasons, "SelfCorr", self_corr, lo=-1, hi=policy.max_self_corr)
    if reasons:
        return False, "REJECT", reasons
    if fitness >= policy.star_s_fitness and prod_corr <= policy.star_s_prod_corr:
        return True, "S+" if policy.prefer_3x and is_3x else "S", []
    return True, "A", []


def evaluate_pyramid_candidate(
    alpha_details: dict[str, Any], cfg: TracksConfig, *, field_count: int | None = None,
    operators_used: list[str] | None = None, prod_corr: float | None = None,
    self_corr: float | None = None, mutual_corr: float | None = None, ppa_status: int | None = None,
) -> tuple[bool, str, list[str]]:
    """Allow the larger operator budget only with an explicit PPA HTTP 403."""
    policy = cfg.pyramid
    parsed = parse_alpha_checks(alpha_details)
    metrics = alpha_details.get("is") or {}
    settings = alpha_details.get("settings") or {}
    reasons: list[str] = []
    _check_ra(reasons, parsed, policy.require_failed_ra_zero)
    region = settings.get("region")
    if not isinstance(region, str) or not region:
        reasons.append("Region is missing")
    is_chn = isinstance(region, str) and region.upper() == "CHN"
    _check_bounds(reasons, "Sharpe", metrics.get("sharpe"),
                  lo=policy.chn_min_sharpe if is_chn else policy.min_sharpe, strict_lo=not is_chn)
    if is_chn:
        _check_bounds(reasons, "returns", metrics.get("returns"), lo=policy.chn_min_returns)
    _check_bounds(reasons, "fitness", metrics.get("fitness"), lo=policy.min_fitness, strict_lo=True)
    _check_bounds(reasons, "2Y Sharpe", parsed.two_year_sharpe, lo=policy.min_2y_sharpe, strict_lo=True)
    _check_bounds(reasons, "margin (bp)", _margin_bp(metrics), lo=policy.min_margin_bp, strict_lo=True)
    turnover_lo, turnover_hi = policy.turnover_range
    _check_bounds(reasons, "turnover", metrics.get("turnover"), lo=turnover_lo, hi=turnover_hi)
    warnings = []
    if policy.require_risk_neutralized and metrics.get("riskNeutralized") is None:
        warnings.append("RN_UNAVAILABLE")
    elif policy.require_risk_neutralized:
        risk = parsed.risk_neutralized or {}
        _check_bounds(reasons, "risk-neutralized Sharpe", risk.get("sharpe"), lo=policy.risk_neut_min_sharpe)
        _check_bounds(reasons, "risk-neutralized fitness", risk.get("fitness"), lo=policy.risk_neut_min_fitness)
        _check_bounds(reasons, "risk-neutralized margin (bp)", _margin_bp(risk), lo=policy.risk_neut_min_margin_bp)
    fallback = type(ppa_status) is int and ppa_status == 403
    op_limit = policy.ppa_403_fallback_max_operators if fallback else policy.max_operators
    _check_bounds(reasons, "operator count", parsed.operator_count, lo=0, hi=op_limit)
    field_lo, field_hi = policy.field_count_range
    _check_bounds(reasons, "distinct field count", field_count if type(field_count) is int else None,
                  lo=field_lo, hi=field_hi)
    if policy.require_single_dataset and not parsed.single_dataset:
        reasons.append("Single-dataset classification is required")
    if settings.get("maxTrade") != policy.max_trade:
        reasons.append(f"maxTrade must be {policy.max_trade}")
    if policy.banned_operators:
        if operators_used is None:
            expr = (alpha_details.get("regular") or {}).get("code")
            if isinstance(expr, str) and expr.strip():
                inspection = inspect_expression(expr)
                if not inspection.ok:
                    reasons.append(f"Invalid expression: {inspection.errors[0]}")
                operators_used = inspection.operators_used
            elif parsed.operator_count != 0:
                reasons.append("Operator names are missing")
        banned = sorted(set(operators_used or []) & set(policy.banned_operators))
        if banned:
            reasons.append(f"Banned operators: {', '.join(banned)}")
    for name, value, limit in (
        ("ProdCorr", prod_corr, policy.max_prod_corr),
        ("SelfCorr", self_corr, policy.max_self_corr),
        ("MutualCorr", mutual_corr, policy.max_mutual_corr),
    ):
        _check_bounds(reasons, name, value, lo=-1, hi=limit)
    if reasons:
        return False, "REJECT", reasons
    if fallback and parsed.operator_count > policy.max_operators:
        return True, "A", [*warnings, "PPA HTTP 403: extended operator allowance"]
    return True, "A" if warnings else "S", warnings


def is_platform_submittable_ra(
    parsed: ParsedChecks, alpha_details: dict[str, Any], *, min_sharpe: float = 1.58, min_fitness: float = 0.50,
) -> tuple[bool, list[str]]:
    """True when platform RA checks have zero hard FAILs (WARNINGs allowed) and basic strength holds."""
    metrics = alpha_details.get("is") or {}
    checks = metrics.get("checks") or []
    reasons: list[str] = []
    if not parsed.ra_available:
        reasons.append("RA checks are missing")
    if (parsed.hard_fail_ra_count or parsed.regular_status == "FAIL" and parsed.atom_status != "PASS") and not parsed.pure_ppa:
        reasons.append(f"Hard Failed RA: {parsed.hard_fail_ra_count}")
    if any(row["name"] in RA_CHECK_NAMES and row.get("result") == "PENDING" for row in checks):
        reasons.append("RA checks are pending")
    if parsed.pure_ppa:
        return not reasons, reasons
    _check_bounds(reasons, "Sharpe", metrics.get("sharpe"), lo=min_sharpe, strict_lo=True)
    _check_bounds(reasons, "fitness", metrics.get("fitness"), lo=min_fitness)
    return not reasons, reasons


def evaluate_theme_b_tier(
    alpha_details: dict[str, Any], cfg: TracksConfig, *,
    prod_corr: float | None = None, self_corr: float | None = None, theme_id: str | None = None,
) -> tuple[bool, list[str]]:
    """Capture platform-submittable 0-hard-FAIL Theme candidates with explicit shortfall notes."""
    policy = cfg.theme
    parsed = parse_alpha_checks(alpha_details)
    ok_sub, sub_reasons = is_platform_submittable_ra(parsed, alpha_details, min_sharpe=1.50, min_fitness=0.50)
    reasons = list(sub_reasons)
    themes = [theme for theme in parsed.themes if theme_id is None or theme_id == theme.get("id")]
    matches = any(not _ppa_theme(theme) or policy.ppa_theme_weight > 0 for theme in themes)
    if theme_id is None and not parsed.themes:
        matches = parsed.matches_themes
    if policy.require_matches_themes and not matches and not (parsed.pure_ppa and themes):
        reasons.append("No eligible MATCHES_THEMES match")
    _check_bounds(reasons, "ProdCorr", prod_corr, lo=-1, hi=policy.max_prod_corr)
    _check_bounds(reasons, "SelfCorr", self_corr, lo=-1, hi=policy.max_self_corr)
    if reasons:
        return False, reasons
    _, _, strict_gaps = evaluate_theme_candidate(alpha_details, cfg, prod_corr=prod_corr, self_corr=self_corr,
                                                 theme_id=theme_id)
    return True, strict_gaps


def evaluate_pyramid_b_tier(
    alpha_details: dict[str, Any], cfg: TracksConfig, *, field_count: int | None = None,
    operators_used: list[str] | None = None, prod_corr: float | None = None,
    self_corr: float | None = None, mutual_corr: float | None = None, ppa_status: int | None = None,
) -> tuple[bool, list[str]]:
    """Capture platform-submittable 0-hard-FAIL Pyramid candidates with explicit shortfall notes."""
    policy = cfg.pyramid
    parsed = parse_alpha_checks(alpha_details)
    metrics = alpha_details.get("is") or {}
    settings = alpha_details.get("settings") or {}
    region = settings.get("region")
    is_chn = isinstance(region, str) and region.upper() == "CHN"
    min_sharpe = policy.chn_min_sharpe if is_chn else policy.min_sharpe
    ok_sub, sub_reasons = is_platform_submittable_ra(parsed, alpha_details, min_sharpe=min_sharpe, min_fitness=0.50)
    reasons = list(sub_reasons)
    if not isinstance(region, str) or not region:
        reasons.append("Region is missing")
    _check_bounds(reasons, "turnover", metrics.get("turnover"), lo=0.01, hi=0.70)
    fallback = type(ppa_status) is int and ppa_status == 403
    op_limit = policy.ppa_403_fallback_max_operators if fallback else policy.max_operators
    _check_bounds(reasons, "operator count", parsed.operator_count, lo=0, hi=op_limit)
    field_lo, field_hi = policy.field_count_range
    _check_bounds(reasons, "distinct field count", field_count if type(field_count) is int else None,
                  lo=field_lo, hi=field_hi)
    if policy.require_single_dataset and not parsed.single_dataset and not parsed.pure_ppa:
        reasons.append("Single-dataset classification is required")
    if settings.get("maxTrade") != policy.max_trade:
        reasons.append(f"maxTrade must be {policy.max_trade}")
    if policy.banned_operators and operators_used is not None:
        banned = sorted(set(operators_used) & set(policy.banned_operators))
        if banned:
            reasons.append(f"Banned operators: {', '.join(banned)}")
    for name, value, limit in (
        ("ProdCorr", prod_corr, policy.max_prod_corr),
        ("SelfCorr", self_corr, policy.max_self_corr),
        ("MutualCorr", mutual_corr, policy.max_mutual_corr),
    ):
        _check_bounds(reasons, name, value, lo=-1, hi=limit)
    if reasons:
        return False, reasons
    _, _, strict_gaps = evaluate_pyramid_candidate(
        alpha_details, cfg, field_count=field_count, operators_used=operators_used,
        prod_corr=prod_corr, self_corr=self_corr, mutual_corr=mutual_corr, ppa_status=ppa_status,
    )
    return True, strict_gaps


def pyramid_repair_gaps(metrics, parsed, policy):
    gaps = {}
    lo, hi = policy.turnover_range
    turnover = _number(metrics.get("turnover"))
    if turnover is not None and not lo <= turnover <= hi:
        gaps["LOW_TURNOVER" if turnover < lo else "HIGH_TURNOVER"] = f"turnover={turnover:.2%} outside {lo:.1%}-{hi:.1%}"
    if policy.require_risk_neutralized and metrics.get("riskNeutralized") is not None:
        risk = parsed.risk_neutralized or {}
        targets = {"sharpe": policy.risk_neut_min_sharpe, "fitness": policy.risk_neut_min_fitness,
                   "margin": policy.risk_neut_min_margin_bp / 10000}
        missing = [k for k in targets if _number(risk.get(k)) is None]
        if missing:
            gaps["RN_MISSING"] = "risk-neutralized evidence missing: " + "/".join(missing)
        if any(_number(risk.get(k)) is not None and risk[k] < target for k, target in targets.items()):
            gaps["RISK_NEUTRALIZED"] = "risk-neutralized metrics below target"
    margin = _margin_bp(metrics)
    if margin is not None and margin <= policy.min_margin_bp:
        gaps["LOW_MARGIN"] = f"margin={margin:.2f}bp"
    if parsed.two_year_sharpe is not None and parsed.two_year_sharpe <= policy.min_2y_sharpe:
        gaps["LOW_2Y_SHARPE"] = f"2Y={parsed.two_year_sharpe:g}"
    if (fit := _number(metrics.get("fitness"))) is not None and fit <= policy.min_fitness:
        gaps["LOW_FITNESS"] = f"fitness={fit:g}"
    return gaps


def near_pass_polish_summary(alpha_details: dict[str, Any], parsed: ParsedChecks, *, policy=None) -> str | None:
    """Return concise polish target gaps when an alpha is 0-hard-FAIL (>=1.50) or 1-2 hard FAIL (>=1.58)."""
    if not parsed.checks_available or signal_anomalies(alpha_details.get("is") or {}, parsed.two_year_sharpe):
        return None
    metrics = alpha_details.get("is") or {}
    sharpe = _number(metrics.get("sharpe"))
    if sharpe is None:
        return None
    if sharpe <= -1.50:
        return f"inverted strong signal (Sharpe={sharpe:.2f}): flip sign and tune turnover/fitness"
    if not ((parsed.hard_fail_ra_count == 0 and sharpe >= 1.50)
            or (1 <= parsed.hard_fail_ra_count <= 2 and sharpe >= 1.58)):
        return None
    gaps = list(pyramid_repair_gaps(metrics, parsed, policy).values()) if policy else []
    for row in parsed.failed_items:
        if row.get("failed_ra"):
            val = _number(row.get("value"))
            lim = _number(row.get("limit"))
            label = f"{row['name']}({row.get('result')})"
            if val is not None and lim is not None:
                label += f"={val:.2f}/{lim:.2f}"
            gaps.append(label)
    if not policy and (margin := _margin_bp(metrics)) is not None and margin < 5.0:
        gaps.append(f"margin={margin:.2f}bp<5bp")
    if not policy and (fit := _number(metrics.get("fitness"))) is not None and fit < 1.0 and not any("LOW_FITNESS" in g for g in gaps):
        gaps.append(f"fitness={fit:.2f}<1.0")
    if not policy and parsed.two_year_sharpe is not None and parsed.two_year_sharpe < 1.6 and not any("2Y" in g for g in gaps):
        gaps.append(f"2Y={parsed.two_year_sharpe:.2f}<1.6")
    return ", ".join(gaps[:6]) if gaps else "polish metrics toward S/A tier"


def evaluate_super_alpha_candidate(
    alpha_details: dict[str, Any], cfg: TracksConfig, *,
    prod_corr: float | None = None, mutual_corr: float | None = None,
) -> tuple[bool, str, list[str]]:
    policy = cfg.super_alpha
    metrics = alpha_details.get("is") or {}
    reasons: list[str] = []
    for name in ("sharpe", "fitness"):
        _check_bounds(reasons, name, metrics.get(name))
    _check_bounds(reasons, "ProdCorr", prod_corr, lo=-1, hi=1)
    if reasons:
        return False, "REJECT", reasons
    for tier, thresholds in (("36", policy.tier_36), ("35", policy.tier_35)):
        if (metrics["sharpe"] > thresholds.min_sharpe and metrics["fitness"] > thresholds.min_fitness
                and prod_corr < thresholds.max_prod_corr):
            return True, tier, []
    _check_bounds(reasons, "ProdCorr", prod_corr, lo=-1, hi=policy.tier_a.max_prod_corr)
    _check_bounds(reasons, "MutualCorr", mutual_corr, lo=-1, hi=policy.tier_a.max_mutual_corr)
    if reasons:
        return False, "REJECT", reasons
    shortfall = (
        f"Below 35/36 SuperAlpha target (Sh={metrics['sharpe']:.2f}, Fit={metrics['fitness']:.2f}, PC={prod_corr:.3f})"
    )
    return True, "B", [shortfall]
