"""Empirical metric-targeted repair recipes injected into REPAIR and POLISH prompts."""

from __future__ import annotations

REPAIR_PLAYBOOK: dict[str, str] = {
    "RN_MISSING": (
        "Risk-neutralized evidence is missing, not a measured failure. Preserve the signal and flag "
        "the missing metrics for verification under an eligible setting; do not infer style exposure."
    ),
    "PROD_CORRELATION": (
        "Lower ProdCorr: orthogonalize via ts_regression(main, log(aux_or_size), 126..252, rettype=0), "
        "switch to bucket(rank(aux), range='0,1,0.2') grouping, or apply ts_quantile/signed_power nonlinear transforms."
    ),
    "SELF_CORRELATION": (
        "Lower SelfCorr: shift horizon bucket (e.g. 5-20d -> 63-252d), condition on an auxiliary same-dataset field, "
        "or swap cross-sectional group (industry <-> subindustry <-> bucket). Use FAST/CROWDING styles when margin "
        "is the binding constraint, and SLOW/STATISTICAL styles when extreme-year or risk-neutralized stability is weak."
    ),
    "LOW_FITNESS": (
        "Lift Fitness = Sharpe*sqrt(|Returns|/max(Turnover,0.125)): compress turnover toward 12.5%-14% via "
        "ts_decay_linear(x, 21..63) + hump(x, hump=0.05..0.15), and sharpen cross-sectional spread with group_zscore or signed_power. "
        "Avoid long-window ts_decay_linear on sparse/event fields, and avoid hump when the signal already has low turnover."
    ),
    "LOW_2Y_SHARPE": (
        "Lift 2Y Sharpe: replace stale level signals with adaptive relative transforms (ts_zscore/ts_rank over 63-126d), "
        "condition on recent dispersion/volatility field in same dataset, or shorten over-smoothed 252d lags."
    ),
    "HIGH_TURNOVER": (
        "Cut Turnover: replace fast 5d deltas with 21-63d trends, wrap with ts_decay_linear(x, 21..63) or "
        "ts_mean(x, 21..63), and apply hump(x, hump=0.05..0.15) to suppress small daily rebalances."
    ),
    "LOW_TURNOVER": (
        "Raise Turnover above floor: use shorter lookback windows (5-21d) or ts_delta/ts_zscore instead of slow 252d averages."
    ),
    "LOW_MARGIN": (
        "Lift Margin (>5bp): lower turnover (margin scales inversely with turnover) via 42-126d ts_decay_linear + hump, "
        "and avoid overly tight neutralization that cancels raw signal magnitude. Prefer FAST/CROWDING neutralizations for margin."
    ),
    "RISK_NEUTRALIZED": (
        "Fix Risk-Neutralized collapse: signal relies on style/sector beta; wrap with group_neutralize(x, subindustry/industry), "
        "group_zscore within beta/size buckets, or regress out risk/size factor via ts_regression(..., 126, rettype=0)."
    ),
    "CONCENTRATED_WEIGHT": (
        "Fix Concentrated Weight: wrap outer expression with rank(), zscore(), winsorize(x, std=3), or group_scale(), "
        "and remove unbounded raw divisions or high exponents."
    ),
    "LOW_SUB_UNIVERSE_SHARPE": (
        "Lift Sub-Universe Sharpe: avoid small-cap/sparse-field artifacts; standardize with group_zscore or ts_rank "
        "and prefer higher-coverage fields in the dataset."
    ),
    "LOW_SHARPE": (
        "Lift Sharpe: combine the primary field with a complementary same-dataset auxiliary field (ratio/residual/bucket conditioning), "
        "test sign flip or nonlinear rank/quantile compression, and align horizon with data cadence."
    ),
}

_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("RN_MISSING", ("rn_missing", "risk-neutralized evidence missing", "risk-neutralized sharpe is missing")),
    ("PROD_CORRELATION", ("prod_corr", "prodcorr", "prod_correlation")),
    ("SELF_CORRELATION", ("self_corr", "selfcorr", "self_correlation", "mutual_corr")),
    ("LOW_FITNESS", ("low_fitness", "fitness")),
    ("LOW_2Y_SHARPE", ("low_2y_sharpe", "2y_sharpe", "2y=")),
    ("HIGH_TURNOVER", ("high_turnover", "turnover")),
    ("LOW_TURNOVER", ("low_turnover",)),
    ("LOW_MARGIN", ("margin",)),
    ("RISK_NEUTRALIZED", ("risk_neut", "riskneutralized")),
    ("CONCENTRATED_WEIGHT", ("concentrated_weight",)),
    ("LOW_SUB_UNIVERSE_SHARPE", ("sub_universe", "robust_universe")),
    ("LOW_SHARPE", ("low_sharpe", "sharpe")),
)


def failure_recipes(failures: list[dict], *, max_recipes: int = 3) -> list[str]:
    """Prioritize the leading candidate's observed gaps, never metric key names."""
    targets = {}
    for row in failures:
        labels = [row.get("check"), *row.get("gaps", ()), *row.get("failed_RA", ())]
        labels.extend(c["name"] for c in row.get("checks", ()) if c.get("result") in ("FAIL", "WARNING"))
        for label in labels:
            if label in REPAIR_PLAYBOOK:
                targets[label] = REPAIR_PLAYBOOK[label]
            elif label and label.startswith(("LOW_ROBUST_UNIVERSE", "LOW_ASI_JPN", "LOW_GLB_")):
                targets["LOW_SUB_UNIVERSE_SHARPE"] = REPAIR_PLAYBOOK["LOW_SUB_UNIVERSE_SHARPE"]
    if not targets:
        return ["Insufficient diagnostic evidence: keep the prototype as control and isolate one change."][:max_recipes]
    return list(targets.values())[:max_recipes]


def select_repair_recipes(context_text: str, *, max_recipes: int = 4) -> list[str]:
    """Match failing/warning checks or gap notes to targeted quantitative repair recipes."""
    lowered = context_text.lower()
    selected: list[str] = []
    for key, needles in _KEYWORDS:
        if any(needle in lowered for needle in needles):
            selected.append(REPAIR_PLAYBOOK[key])
            if len(selected) >= max_recipes:
                break
    if not selected:
        selected.append(REPAIR_PLAYBOOK["LOW_SHARPE"])
    return selected
