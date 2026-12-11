from wq_autoforge.gates.checks import parse_alpha_checks
from wq_autoforge.gates.field_quality import ranked_field_profiles
from wq_autoforge.gates.operators import OperatorCatalog
from wq_autoforge.tracks._common import _progress_made, _stage2_progress, _trim_prompt_payload
from wq_autoforge.tracks.theme_track import _strict_theme
from test_pyramid_track import setup as setup_pyramid
from test_theme_track import setup as setup_theme


def _alpha(alpha_id, *, sharpe, fitness, hard_fail=False, risk=None):
    return {
        "id": alpha_id,
        "regular": {"code": "rank(signal)", "operatorCount": 1},
        "settings": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "is": {
            "sharpe": sharpe, "fitness": fitness, "turnover": 0.12, "margin": 0.001,
            "returns": 0.1, "riskNeutralized": risk or {"sharpe": 1.1, "fitness": 0.8, "margin": 0.0006},
            "checks": [
                {"name": "LOW_SHARPE", "result": "FAIL" if hard_fail else "PASS", "value": sharpe, "limit": 1},
                {"name": "LOW_2Y_SHARPE", "result": "PASS", "value": 1.7},
                {"name": "MATCHES_THEMES", "result": "PASS", "themes": [{"id": "theme"}]},
            ],
        },
        "classifications": [{"id": "DATA_USAGE:SINGLE_DATA_SET"}],
    }


def test_field_quality_tiers_low_alpha_count_description_and_sparse_last():
    rows = [
        {"id": "sparse", "type": "MATRIX", "alphaCount": 0, "coverage": 0.05, "description": " sparse "},
        {"id": "mid", "type": "MATRIX", "alphaCount": 0, "coverage": 0.20, "description": " mid "},
        {"id": "miss_backfill", "type": "EVENT", "alphaCount": 0},
        {"id": "blue", "type": "MATRIX", "alphaCount": 2, "coverage": 0.50,
         "description": "  economic   meaning  " + "x" * 100},
        {"id": "missing_good", "type": "MATRIX", "alphaCount": 0},
    ]
    prior = {"miss_backfill": {"flags": ["BACKFILL_REQUIRED"], "cadence": "monthly"}}
    ranked = ranked_field_profiles(rows, prior_by_id=prior)
    assert [row["id"] for row in ranked] == ["missing_good", "blue", "mid", "sparse", "miss_backfill"]
    blue = next(row for row in ranked if row["id"] == "blue")
    assert blue["cov"] == 0.5 and blue["desc"].startswith("economic meaning")
    assert len(blue["desc"]) == 80
    assert next(row for row in ranked if row["id"] == "miss_backfill")["flags"] == ["BACKFILL_REQUIRED"]


def test_operator_prompt_subset_priority_vector_and_bans():
    catalog = OperatorCatalog.from_platform_json([
        {"name": name, "definition": f"{name}(x)", "scope": ["REGULAR"], "level": "ALL"}
        for name in ("rank", "ts_mean", "group_rank", "vec_avg", "trade_when")
    ])
    regular = catalog.prompt_subset("REGULAR", banned_operators=("rank",), priority_ops=("group_rank",))
    assert "rank" not in regular and "vec_avg" not in regular and "group_rank" in regular
    with_vector = catalog.prompt_subset("REGULAR", include_vector=True, priority_ops=("trade_when",))
    assert "vec_avg" in with_vector and "trade_when" in with_vector
    assert len(with_vector) <= 45


def test_prompt_trim_drops_low_priority_feedback_before_failures():
    payload = {
        "lessons": ["x" * 5000, "y" * 5000],
        "operators": ["rank", "ts_mean", "zscore"],
        "fields": ["signal"],
        "failures": [{"check": "LOW_FITNESS"}],
    }
    _trim_prompt_payload(payload, ("lessons", "operators", "fields", "failures"))
    assert payload["failures"] == [{"check": "LOW_FITNESS"}]
    assert len(payload["lessons"]) < 2


def test_pending_failures_rank_hard_fail_then_positive_sharpe(tmp_path):
    runner, _, _, _, _, _ = setup_pyramid(tmp_path)
    results = [
        ("negative", {"decay": 0, "neutralization": "INDUSTRY"},
         _alpha("negative", sharpe=-3.0, fitness=1.0), None),
        ("positive", {"decay": 4, "neutralization": "FAST"},
         _alpha("positive", sharpe=2.0, fitness=1.1), None),
        ("hard", {"decay": 8, "neutralization": "STATISTICAL"},
         _alpha("hard", sharpe=4.0, fitness=2.0, hard_fail=True), None),
    ]
    results = [(expr, settings, alpha, parse_alpha_checks(alpha)) for expr, settings, alpha, _ in results]
    failures = runner._pending_failures(results)
    assert [row["expr"] for row in failures[:2]] == ["positive", "negative"]
    assert failures[0]["decay"] == 4 and failures[0]["neutralization"] == "FAST"
    assert failures[2]["expr"] == "hard"


def test_active_settings_follow_best_hard_fail_then_fitness_result(tmp_path):
    runner, seed, store, _, _, _ = setup_theme(tmp_path)
    runner.seed, runner.run_id = seed, "settings-run"
    store.upsert_run(run_id="settings-run", seed_id=seed["seed_id"], track="theme",
                     objective="settings", status="RUNNING", budget_total=10)
    weak = _alpha("weak", sharpe=1.8, fitness=1.4)
    strong = _alpha("strong", sharpe=1.8, fitness=2.4)
    results = [
        ("weak", {"decay": 0, "neutralization": "INDUSTRY"}, weak, parse_alpha_checks(weak)),
        ("strong", {"decay": 8, "neutralization": "FAST"}, strong, parse_alpha_checks(strong)),
    ]
    active = {"decay": 0, "neutralization": "INDUSTRY"}
    runner._sync_active_settings(results, active)
    assert active == {"decay": 8, "neutralization": "FAST"}
    assert runner.store.list_events(event_type="ACTIVE_SETTINGS_UPDATED")[0]["payload_json"]["alpha_id"] == "strong"


def test_stage2_progress_counts_hard_fail_fitness_and_risk_gap_improvements():
    base = _alpha("base", sharpe=1.5, fitness=1.2, hard_fail=True,
                  risk={"sharpe": 0.8, "fitness": 0.5, "margin": 0.0003})
    better = _alpha("better", sharpe=1.5, fitness=1.26,
                    risk={"sharpe": 0.9, "fitness": 0.6, "margin": 0.0004})
    first = [("a", {"decay": 0, "neutralization": "INDUSTRY"}, base, parse_alpha_checks(base))]
    second = [("b", {"decay": 4, "neutralization": "FAST"}, better, parse_alpha_checks(better))]
    previous = _stage2_progress(first)
    current = _stage2_progress(second)
    assert current["min_hard_fail_ra"] == 0
    assert current["best_fitness"] > previous["best_fitness"]
    assert current["best_risk_neut_gap"] < previous["best_risk_neut_gap"]
    assert _progress_made(previous, current)


def test_theme_strict_qualification_requires_theme_a_fitness():
    low = _alpha("low", sharpe=2.0, fitness=1.1)
    good = _alpha("good", sharpe=2.0, fitness=2.1)
    seed = {"theme_id": ""}
    assert not _strict_theme(low, parse_alpha_checks(low), seed, False, 2.0)
    assert _strict_theme(good, parse_alpha_checks(good), seed, False, 2.0)
