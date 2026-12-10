"""Audit recent IS Sharpe and drawdowns without platform calls."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, pstdev
from typing import TYPE_CHECKING, Any, Literal

from .checks import _number
from .correlation import pnl_to_daily_returns

if TYPE_CHECKING:
    from ..config import TracksConfig


@dataclass
class RobustnessReport:
    verdict: Literal["PASS", "CONDITIONAL", "REJECT", "UNVERIFIED"] = "UNVERIFIED"
    recent_years: list[int] = field(default_factory=list)
    recent_yearly_sharpes: list[float] = field(default_factory=list)
    recent_3y_cv: float | None = None
    decay_ratio: float | None = None
    flat_years_3y: int | None = None
    max_min_ratio_3y: float | None = None
    quarterly_drawdowns: dict[str, float] = field(default_factory=dict)
    mean_quarterly_drawdown: float | None = None
    max_quarterly_drawdown: float | None = None
    anomalous_quarters: list[str] = field(default_factory=list)
    margin_bp: float | None = None
    turnover: float | None = None
    flags: list[str] = field(default_factory=list)


def _recent_sharpes(yearly_stats: Any) -> tuple[list[int], list[float]]:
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
    years = {}
    for row in rows:
        if isinstance(row, (list, tuple)) and columns is not None and len(row) == len(columns):
            row = dict(zip(columns, row))
        if not isinstance(row, dict):
            raise ValueError("yearly record does not match its schema")
        if str(row.get("stage", "IS")).upper() != "IS":
            continue
        year_label = str(row.get("year"))
        if not year_label.isascii() or not year_label.isdigit() or len(year_label) != 4:
            raise ValueError("IS record is missing a calendar year")
        year = int(year_label)
        if year in years:
            raise ValueError(f"duplicate IS calendar year {year}")
        years[year] = _number(row.get("sharpe"))
    recent = sorted(years)[-3:]
    if len(recent) < 3 or recent[-1] - recent[0] != 2:
        raise ValueError("need three consecutive IS years")
    sharpes = [years[year] for year in recent]
    if None in sharpes:
        raise ValueError("recent IS Sharpe is missing or invalid")
    return recent, sharpes


def _quarterly_drawdowns(pnl_series: Any, years: list[int]) -> dict[str, float]:
    if isinstance(pnl_series, dict) and pnl_series.get("downsampled"):
        raise ValueError("downsampled PnL cannot verify daily drawdowns")
    quarters: dict[tuple[int, int], list[float]] = defaultdict(list)
    for key, value in sorted(pnl_to_daily_returns(pnl_series).items()):
        day = key if isinstance(key, date) else date.fromisoformat(key)
        if day.year in years:
            quarters[day.year, (day.month - 1) // 3 + 1].append(value)
    if any(len(quarters[year, quarter]) < 2 for year in years for quarter in range(1, 5)):
        raise ValueError("daily PnL does not cover all 12 recent IS quarters")
    result = {}
    for (year, quarter), returns in sorted(quarters.items()):
        peak = cumulative = max_drawdown = 0.0
        for daily_pnl in returns:
            cumulative += daily_pnl
            peak = max(peak, cumulative)
            max_drawdown = max(max_drawdown, peak - cumulative)
        result[f"{year}-Q{quarter}"] = max_drawdown
    return result


def audit_recent_3y_robustness(
    yearly_stats: Any, pnl_series: Any, alpha_details: dict[str, Any], cfg: TracksConfig,
    *, reject_on_verified_failure: bool = False,
) -> RobustnessReport:
    """Use the last three consecutive IS years; missing evidence takes precedence."""
    report = RobustnessReport()
    policy = cfg.theme
    missing = False
    reject = False
    conditional = False
    metrics = alpha_details.get("is") or {}
    full_sharpe = _number(metrics.get("sharpe"))
    margin = _number(metrics.get("margin"))
    report.margin_bp = margin * 10_000 if margin is not None else None
    report.turnover = _number(metrics.get("turnover"))
    try:
        report.recent_years, report.recent_yearly_sharpes = _recent_sharpes(yearly_stats)
    except (ValueError, KeyError, TypeError) as exc:
        missing = True
        report.flags.append(f"Yearly stats unavailable: {exc}")

    sharpes = report.recent_yearly_sharpes
    if sharpes:
        mean_sharpe = fmean(sharpes)
        report.recent_3y_cv = pstdev(sharpes) / mean_sharpe if mean_sharpe > 0 else None
        report.max_min_ratio_3y = max(sharpes) / min(sharpes) if min(sharpes) > 0 else None
        report.flat_years_3y = sum(abs(sharpe) < 0.3 for sharpe in sharpes)
        if min(sharpes) <= 0:
            reject = True
            report.flags.append("At least one recent IS year has nonpositive Sharpe")
        if report.recent_3y_cv is not None and report.recent_3y_cv >= min(policy.recent_3y_cv_max, 0.60):
            reject |= report.recent_3y_cv >= 0.60
            conditional = True
            report.flags.append(f"Recent three-year Sharpe CV is {report.recent_3y_cv:.3f}")
        if report.flat_years_3y > 0:
            reject |= report.flat_years_3y >= 2
            conditional = True
            report.flags.append(f"Recent flat years (absolute Sharpe < 0.3): {report.flat_years_3y}")
        if report.max_min_ratio_3y is not None and report.max_min_ratio_3y > 3:
            reject |= report.max_min_ratio_3y > 5
            conditional = True
            report.flags.append(f"Recent max/min Sharpe ratio is {report.max_min_ratio_3y:.3f}")
        if full_sharpe is not None and full_sharpe > 0:
            report.decay_ratio = sharpes[-1] / full_sharpe
            if report.decay_ratio < max(policy.decay_ratio_min, 0.30):
                reject |= report.decay_ratio < 0.30
                conditional = True
                report.flags.append(f"Last-year / full IS Sharpe ratio is {report.decay_ratio:.3f}")
        try:
            report.quarterly_drawdowns = _quarterly_drawdowns(pnl_series, report.recent_years)
        except (ValueError, KeyError, TypeError) as exc:
            missing = True
            report.flags.append(f"Quarterly drawdown unavailable: {exc}")
    if report.quarterly_drawdowns:
        report.mean_quarterly_drawdown = fmean(report.quarterly_drawdowns.values())
        report.max_quarterly_drawdown = max(report.quarterly_drawdowns.values())
        report.anomalous_quarters = [
            quarter for quarter, value in report.quarterly_drawdowns.items()
            if value > 2 * report.mean_quarterly_drawdown
        ]
        if report.anomalous_quarters:
            conditional = True
            report.flags.append(f"Drawdown exceeds twice the quarterly mean: {', '.join(report.anomalous_quarters)}")
    if full_sharpe is None:
        missing = True
        report.flags.append("Full-period IS Sharpe is missing")
    elif full_sharpe <= 0:
        reject = True
        report.flags.append("Full-period IS Sharpe is nonpositive")
    if report.margin_bp is None or report.turnover is None or not 0 <= report.turnover <= 1:
        missing = True
        report.flags.append("Margin or turnover is missing or invalid")
    elif report.turnover > 0.60 and report.margin_bp < 3:
        reject = True
        report.flags.append(f"Margin {report.margin_bp:g} bp at {report.turnover:.1%} turnover fails cost sanity")
    elif report.turnover >= 0.40 and report.margin_bp < 5:
        conditional = True
        report.flags.append(f"Margin {report.margin_bp:g} bp at {report.turnover:.1%} turnover is low")
    if reject and (reject_on_verified_failure or not missing):
        report.verdict = "REJECT"
    else:
        report.verdict = "UNVERIFIED" if missing else "CONDITIONAL" if conditional else "PASS"
    return report
