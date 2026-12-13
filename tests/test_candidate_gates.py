from copy import deepcopy

import pytest

from wq_autoforge.config import load_tracks_config
from wq_autoforge.gates.checks import (
    PPA_CHECK_NAMES, RA_CHECK_NAMES, compute_expected_fitness, evaluate_pyramid_candidate,
    evaluate_super_alpha_candidate, evaluate_theme_candidate, parse_alpha_checks,
)
from wq_autoforge.gates.robustness import audit_recent_3y_robustness


@pytest.fixture
def cfg():
    return load_tracks_config()


@pytest.fixture
def regular():
    return {
        "settings": {"region": "USA", "maxTrade": "ON"},
        "classifications": [{"id": "DATA_USAGE:SINGLE_DATA_SET"}],
        "regular": {"operatorCount": 4, "code": "rank(ts_mean(close, 20))"},
        "is": {
            "sharpe": 2.0, "fitness": 3.0, "turnover": 0.125, "margin": 0.0005, "returns": 0.10,
            "riskNeutralized": {"sharpe": 1.1, "fitness": 0.75, "margin": 0.0005},
            "checks": [
                {"name": "LOW_SHARPE", "result": "PASS", "value": 2.0},
                {"name": "LOW_2Y_SHARPE", "result": "PASS", "value": 1.6},
                {"name": "MATCHES_THEMES", "result": "PASS", "themes": [{"id": "example", "multiplier": 3.0}]},
            ],
        },
    }


def test_failed_counts_and_warning_traps(regular):
    assert (len(RA_CHECK_NAMES), len(PPA_CHECK_NAMES)) == (17, 7)
    rows = regular["is"]["checks"]
    rows[0]["value"] = 0.99  # Display PASS does not bypass the extra PPA condition.
    rows.extend([
        {"name": "CONCENTRATED_WEIGHT", "result": "WARNING", "limit": 0.10, "value": 0.11},
        {"name": "IS_LADDER_SHARPE", "result": "WARNING"},
        {"name": "LOW_ROBUST_UNIVERSE_SHARPE.WITH_RATIO", "result": "FAIL"},
        {"name": "LOW_SUB_UNIVERSE_SHARPE", "result": "PENDING"},
        {"name": "LOW_2Y_SHARPE", "result": "WARNING", "value": 1.5},
        {"name": "NOT_AN_RA_CHECK", "result": "FAIL"},
    ])
    outcome = parse_alpha_checks(regular)
    assert (outcome.failed_ra_count, outcome.failed_ppa_count) == (3, 2)
    assert outcome.warning_traps == ["CONCENTRATED_WEIGHT", "IS_LADDER_SHARPE", "LOW_2Y_SHARPE"]
    weighted = next(row for row in outcome.failed_items if row["name"] == "CONCENTRATED_WEIGHT")
    assert (weighted["limit"], weighted["value"], weighted["failed_ra"], weighted["failed_ppa"]) == (
        0.10, 0.11, True, False,
    )
    assert outcome.matches_themes and outcome.single_dataset
    assert outcome.operator_count == 4
    assert outcome.two_year_sharpe == 1.5
    assert outcome.risk_neutralized["sharpe"] == 1.1


def test_fitness_turnover_floor():
    assert compute_expected_fitness(2, 0.125, 0.04) == 2
    assert compute_expected_fitness(2, 0.125, 0.50) == 1
    with pytest.raises(ValueError, match="nonnegative"):
        compute_expected_fitness(2, -0.01, 0.15)


def test_theme_tiers_and_weighted_ppa(regular, cfg):
    evaluate = evaluate_theme_candidate
    assert evaluate(regular, cfg, prod_corr=0.30, self_corr=0.50)[:2] == (True, "S+")
    assert evaluate(regular, cfg, prod_corr=0.31, self_corr=0.45)[:2] == (True, "A")
    regular["classifications"] = [{"id": "OTHER", "description": "not a single dataset"}]
    result = evaluate(regular, cfg, prod_corr=0.30, self_corr=0.50)
    assert result[:2] == (False, "REJECT") and any("single-dataset" in gap for gap in result[2])
    theme = regular["is"]["checks"][2]["themes"][0]
    theme["multiplier"] = 2.0
    regular["is"]["checks"].append({"name": "REGULAR_SUBMISSION", "result": "PASS"})
    assert evaluate(regular, cfg, prod_corr=0.30, self_corr=0.50)[:2] == (True, "S")
    theme["name"] = "Example Power Pool"
    assert evaluate(regular, cfg, prod_corr=0.30, self_corr=0.50)[:2] == (False, "REJECT")


def test_mixed_theme_evidence_and_pending_eligibility(regular, cfg):
    rows = regular["is"]["checks"]
    rows.extend([
        {"name": "MATCHES_THEMES", "result": "WARNING", "themes": [{"id": "other", "multiplier": 9}]},
        {"name": "POWER_POOL_CORRELATION", "result": "PENDING"},
        {"name": "REGULAR_SUBMISSION", "result": "PENDING"},
    ])
    parsed = parse_alpha_checks(regular)
    assert parsed.matched_themes == rows[2]["themes"] and parsed.unmatched_themes == rows[3]["themes"]
    assert parsed.regular_status == parsed.powerpool_status == "PENDING"
    assert parsed.qualification(regular)["theme_multiplier"] == 3
    assert not evaluate_theme_candidate(regular, cfg, theme_id="other", prod_corr=.1, self_corr=.1)[0]
    rows.pop(2)
    assert not parse_alpha_checks(regular).matches_themes
    assert not evaluate_theme_candidate(regular, cfg, prod_corr=.1, self_corr=.1)[0]


def test_theme_rejects_absent_platform_checks(regular, cfg):
    del regular["is"]["checks"]
    passed, _, reasons = evaluate_theme_candidate(regular, cfg, prod_corr=0.2, self_corr=0.2)
    assert not passed and "RA checks are missing" in reasons


@pytest.mark.parametrize("expr", ["close + open", "close * open"])
def test_pyramid_evaluator_rejects_banned_infix_operator(regular, cfg, expr):
    regular["regular"]["code"] = expr
    passed, _, reasons = evaluate_pyramid_candidate(
        regular, cfg, field_count=2, prod_corr=0.3, self_corr=0.3, mutual_corr=0.3,
    )
    assert not passed and any("Banned operators:" in reason for reason in reasons)


def test_pyramid_evaluates_risk_trade_fields_and_403_budget(regular, cfg):
    regular["is"]["margin"] = 0.0006
    regular["is"]["checks"][1]["value"] = 1.61
    constraints = dict(field_count=1, prod_corr=0.70, self_corr=0.50, mutual_corr=0.40)
    assert evaluate_pyramid_candidate(regular, cfg, **constraints)[:2] == (True, "S")
    regular["regular"]["operatorCount"] = 12
    assert evaluate_pyramid_candidate(regular, cfg, **constraints, ppa_status=401)[:2] == (False, "REJECT")
    assert evaluate_pyramid_candidate(regular, cfg, **constraints, ppa_status=403)[:2] == (True, "A")
    regular["regular"]["code"] = "trade_when(close, ts_mean(close, 20), 0)"
    regular["is"]["riskNeutralized"]["margin"] = 0.00049
    regular["settings"].update(region="CHN", maxTrade="OFF")
    regular["is"]["returns"] = 0.079
    passed, _, reasons = evaluate_pyramid_candidate(regular, cfg, **constraints, ppa_status=403)
    assert not passed
    assert any("2.08" in reason for reason in reasons)
    assert any("returns" in reason for reason in reasons)
    assert any("risk-neutralized margin" in reason for reason in reasons)
    assert "maxTrade must be ON" in reasons
    assert "Banned operators: trade_when" in reasons


@pytest.mark.parametrize("sharpe,fitness,prod,mutual,expected", [
    (6, 6, 0.60, None, "REJECT"), (5, 5, 0.50, None, "REJECT"),
    (6.1, 6.1, 0.60, 0.1, "B"), (5.1, 5.1, 0.50, 0.1, "B"),
    (6, 6.1, 0.55, 0.1, "B"), (6.1, 6, 0.55, 0.1, "B"),
    (5, 5.1, 0.45, 0.1, "B"), (5.1, 5, 0.45, 0.1, "B"),
    (6.1, 6.1, 0.59, None, "36"), (5.1, 5.1, 0.49, None, "35"),
    (5, 5, 0.51, 0.50, "B"), (5, 5, 0.51, 0.501, "REJECT"),
    (6, 6, 0.66, 0.2, "REJECT"), (6, None, 0.40, 0.2, "REJECT"),
])
def test_super_track_uses_tier_correlation_limits(cfg, sharpe, fitness, prod, mutual, expected):
    result = evaluate_super_alpha_candidate(
        {"is": {"sharpe": sharpe, "fitness": fitness}}, cfg, prod_corr=prod, mutual_corr=mutual,
    )
    assert result[:2] == (expected != "REJECT", expected)


def _yearly(sharpes):
    return {
        "schema": {"properties": [{"name": name} for name in ("stage", "year", "sharpe")]},
        "records": [["OS", "2025", 99], ["IS", "2018", -5],
                    *[["IS", str(year), sharpe] for year, sharpe in zip(range(2021, 2024), sharpes)]],
    }


def _cumulative_pnl(anomaly=False):
    value = 1000
    records = [["2020-12-31", value]]
    for year in range(2021, 2024):
        for month in (1, 4, 7, 10):
            value += 7
            records.append([f"{year}-{month:02d}-04", value])
            value -= 75 if anomaly and (year, month) == (2023, 10) else 5
            records.append([f"{year}-{month:02d}-05", value])
    return {"records": records}


def test_robustness_recent_years_decay_and_absolute_drawdown(regular, cfg):
    report = audit_recent_3y_robustness(_yearly([1.3, 1.2, 1.1]), _cumulative_pnl(), regular, cfg)
    assert report.verdict == "PASS"
    assert report.recent_years == [2021, 2022, 2023]
    assert report.recent_3y_cv == pytest.approx(0.06804138)
    assert report.decay_ratio == pytest.approx(0.55)
    assert report.flat_years_3y == 0
    assert report.max_min_ratio_3y == pytest.approx(1.3 / 1.1)
    assert len(report.quarterly_drawdowns) == 12
    assert report.mean_quarterly_drawdown == report.max_quarterly_drawdown == 5
    assert report.margin_bp == 5


def test_robustness_conditionals_and_hard_limits(regular, cfg):
    report = audit_recent_3y_robustness(_yearly([1.2, 1.1, 0.8]), _cumulative_pnl(anomaly=True), regular, cfg)
    assert report.verdict == "CONDITIONAL"
    assert report.decay_ratio == pytest.approx(0.4)
    assert report.anomalous_quarters == ["2023-Q4"]
    assert report.max_quarterly_drawdown == 75
    bad_margin = deepcopy(regular)
    bad_margin["is"].update(turnover=0.61, margin=0.00029)
    assert audit_recent_3y_robustness(_yearly([1.3, 1.2, 1.1]), _cumulative_pnl(), bad_margin, cfg).verdict == "REJECT"
    assert audit_recent_3y_robustness(_yearly([1.3, 0, 1.1]), _cumulative_pnl(), regular, cfg).verdict == "REJECT"


def test_robustness_missing_data_is_unverified(regular, cfg):
    pnl = _cumulative_pnl()
    pnl["records"].pop()
    outcome = audit_recent_3y_robustness(_yearly([1.3, 1.2, 1.1]), pnl, regular, cfg)
    assert outcome.verdict == "UNVERIFIED"
    assert "12 recent IS quarters" in str(outcome.flags)
    outcome = audit_recent_3y_robustness(_yearly([1, 2, None]), _cumulative_pnl(), regular, cfg)
    assert outcome.verdict == "UNVERIFIED"
    assert "recent IS Sharpe" in str(outcome.flags)
