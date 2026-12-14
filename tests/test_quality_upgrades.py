from unittest.mock import Mock

import pytest

from wq_autoforge.gates.checks import parse_alpha_checks, signal_anomalies
from wq_autoforge.gates.field_quality import ranked_field_profiles
from wq_autoforge.gates.fingerprint import canonical_settings_dict
from wq_autoforge.gates.operators import OperatorCatalog, _PROMPT_PRIORITY
from wq_autoforge.tracks._common import (
    BudgetExhausted,
    _fingerprint,
    _progress_made,
    _progress_delta,
    _stage2_progress,
    _trim_prompt_payload,
)
from wq_autoforge.tracks.theme_track import _strict_theme
from test_pyramid_track import setup as setup_pyramid
from test_theme_track import operators, setup as setup_theme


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


def test_signal_boundaries_and_progress_on_one_candidate(tmp_path):
    assert signal_anomalies({"turnover": .9}, 0, quick=True)
    assert "ZERO_2Y_SHARPE" in signal_anomalies({"turnover": .89}, 0, quick=True)
    assert "REVERSED_2Y_DIRECTION" in signal_anomalies({"sharpe": -3.89}, .25)
    assert not signal_anomalies({"sharpe": -2.2}, -1.8)
    assert "NONPOSITIVE_2Y_SHARPE" in signal_anomalies({"sharpe": 2.2}, -1.8)
    assert "RECENT_YEARS_FLAT" in signal_anomalies({"yearlyStats": {
        "schema": {"properties": [{"name": k} for k in ("year", "returns", "shortCount", "longCount")]},
        "records": [[2025, 0, 0, 0]]}}, 1)
    assert signal_anomalies({}, -1)
    assert signal_anomalies({"longCount": 25, "shortCount": 24}, 1)
    assert signal_anomalies({"turnover": .95, "checks": [
        {"name": "CONCENTRATED_WEIGHT", "result": "WARNING"}]}, 1)
    assert signal_anomalies({"yearlyStats": [{"returns": 0, "longCount": 0, "shortCount": 0}]}, 1)
    rows = []
    for aid, sh, fit in [("a", 3, 1), ("b", 2, 2.5), ("trap", 20, 20)]:
        alpha = _alpha(aid, sharpe=sh, fitness=fit)
        if aid == "trap":
            alpha["is"]["checks"].append({"name": "CONCENTRATED_WEIGHT", "result": "FAIL"})
        rows.append(("rank(signal)", {}, alpha, parse_alpha_checks(alpha)))
    parent, best = _stage2_progress(rows[:1]), _stage2_progress(rows)
    assert best["alpha_id"] == "b" and best["best_abs_sharpe"] == 2
    assert _progress_delta(parent, best)["delta"]["sharpe"] == -1
    assert _progress_made(parent, best)
    runner, *_ = setup_theme(tmp_path)
    runner._event = Mock()
    rows[0][2]["is"]["returns"] = -.01
    assert runner._fit_candidates(rows[:1], limit=5) == ([], [])
    assert runner._event.call_args.args[0] == "FITNESS_CEILING_STOP"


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
    assert [row["id"] for row in ranked] == ["blue", "mid", "missing_good", "sparse", "miss_backfill"]
    assert ranked[2]["cov"] is None and "UNKNOWN_COVERAGE" in ranked[2]["flags"]
    blue = next(row for row in ranked if row["id"] == "blue")
    assert blue["cov"] == 0.5 and blue["desc"].startswith("economic meaning")
    assert len(blue["desc"]) == 80
    assert "BACKFILL_REQUIRED" in ranked[-1]["flags"]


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


def test_operator_prompt_subset_keeps_all_legal_priority_ops_before_truncation():
    priority = ("priority_one", "priority_two", "vec_avg")
    catalog = OperatorCatalog.from_platform_json([
        {"name": name, "definition": f"{name}(x)", "scope": ["REGULAR"], "level": "ALL"}
        for name in (*_PROMPT_PRIORITY, *priority)
    ])

    subset = catalog.prompt_subset("REGULAR", include_vector=True, priority_ops=priority)

    assert subset[:3] == list(priority)
    assert len(subset) == 45


def _prepare_repair_runner(runner, seed, store, *, track):
    initial_settings = canonical_settings_dict({
        "region": "USA", "universe": "TOP3000", "delay": 1,
        "neutralization": "INDUSTRY", "decay": 0, "truncation": 0.08, "visualization": False,
    })
    result_settings = {**initial_settings, "neutralization": "FAST", "decay": 8}
    runner.seed = seed
    runner.run_id = f"{track}-repair-settings"
    store.upsert_run(
        run_id=runner.run_id, seed_id=seed["seed_id"], track=track,
        objective="repair settings", status="RUNNING", budget_total=10,
    )
    runner.settings = initial_settings
    runner.catalog = OperatorCatalog.from_platform_json(operators())
    runner.field_meta = {
        "signal": {"id": "signal", "type": "MATRIX", "dataset": {"id": "sample"}, "alphaCount": 1},
    }
    runner.field_profiles = []
    runner.target_new_operators = []
    runner.recent_errors = []
    runner.banned = set()
    runner.ppa_status = None
    runner.batches = 0
    runner.max_batches = 4
    runner.is_3x = False
    stale_fingerprint = _fingerprint("rank(signal)", initial_settings, "FULL")
    store.has_fingerprint = Mock(side_effect=lambda fingerprint: fingerprint == stale_fingerprint)
    return result_settings


@pytest.mark.parametrize("track", ["theme", "pyramid"])
def test_repair_valid_uses_active_settings_for_fingerprint(tmp_path, track):
    runner, seed, store, _, _, _ = (
        setup_theme(tmp_path) if track == "theme" else setup_pyramid(tmp_path)
    )
    result_settings = _prepare_repair_runner(runner, seed, store, track=track)
    alpha = _alpha("initial", sharpe=1.5, fitness=1.2)
    results = [("rank(signal)", result_settings, alpha, parse_alpha_checks(alpha))]
    runner._valid = Mock(wraps=runner._valid)
    runner._flip_negative_expressions = Mock(return_value=[])
    runner._fit_candidates = Mock(return_value=([], []))
    runner._qualified = Mock(return_value=False)
    runner._ensure_quota = Mock()
    runner._pending_failures = Mock(return_value=[])
    runner._execute_batch = Mock(side_effect=BudgetExhausted)
    if track == "theme":
        runner._call = Mock(return_value={"diagnosis": "repair", "expressions": ["rank(signal)"]})
    else:
        runner._prompt = Mock(return_value=(["rank(signal)"], None))

    with pytest.raises(BudgetExhausted):
        runner._improve(["rank(signal)"], results)

    repair_call = runner._valid.call_args
    assert repair_call.args[0] == ["rank(signal)"]
    assert repair_call.kwargs["settings"] == result_settings
    assert store.has_fingerprint.call_args.args[0] == _fingerprint(
        "rank(signal)", result_settings, "FULL",
    )


@pytest.mark.parametrize("track", ["theme", "pyramid"])
def test_flip_valid_uses_active_settings(tmp_path, track):
    runner, seed, store, _, _, _ = (
        setup_theme(tmp_path) if track == "theme" else setup_pyramid(tmp_path)
    )
    runner.seed = seed
    runner.run_id = f"{track}-flip-settings"
    runner.batches = 0
    runner.max_batches = 4
    runner._valid = Mock(return_value=[])
    active_settings = {"decay": 8, "neutralization": "FAST"}
    negative = _alpha("negative", sharpe=-1.5, fitness=0.5)
    result = ("rank(signal)", active_settings, negative, parse_alpha_checks(negative))

    assert runner._flip_negative_expressions([result], [], active_settings) == []
    assert runner._valid.call_args.kwargs["settings"] == active_settings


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


def test_pyramid_sweep_missing_margin_uses_risk_neutralization_order(tmp_path):
    runner, _, _, _, _, _ = setup_pyramid(tmp_path)
    settings = canonical_settings_dict({
        "region": "USA", "universe": "TOP3000", "delay": 1,
        "neutralization": "INDUSTRY", "decay": 0, "truncation": 0.08, "visualization": False,
    })
    runner.neuts = ["FAST", "STATISTICAL"]
    alpha = _alpha(
        "missing-margin", sharpe=1.5, fitness=1.0,
        risk={"sharpe": 0.95, "fitness": 0.68, "margin": 0.00047},
    )
    alpha["is"]["margin"] = None

    variants = runner._sweep(settings, alpha, parse_alpha_checks(alpha))

    assert variants[0]["neutralization"] == "STATISTICAL"


def test_stage2_progress_detects_normalized_margin_improvement():
    base = _alpha(
        "base", sharpe=1.5, fitness=1.2,
        risk={"sharpe": 1.0, "fitness": 0.7, "margin": 0.0004},
    )
    better = _alpha(
        "better", sharpe=1.5, fitness=1.2,
        risk={"sharpe": 1.0, "fitness": 0.7, "margin": 0.00049},
    )
    previous = _stage2_progress([
        ("a", {"decay": 0, "neutralization": "INDUSTRY"}, base, parse_alpha_checks(base)),
    ])
    current = _stage2_progress([
        ("b", {"decay": 8, "neutralization": "FAST"}, better, parse_alpha_checks(better)),
    ])

    assert previous["best_risk_neut_gap"] - current["best_risk_neut_gap"] > 0.05
    assert _progress_made(previous, current)


def test_theme_strict_qualification_requires_theme_a_fitness():
    low = _alpha("low", sharpe=2.0, fitness=1.1)
    good = _alpha("good", sharpe=2.0, fitness=2.1)
    seed = {"theme_id": ""}
    assert not _strict_theme(low, parse_alpha_checks(low), seed, False, 2.0)
    assert _strict_theme(good, parse_alpha_checks(good), seed, False, 2.0)


def test_b_review_keeps_warning_and_admits_second_balanced_choice(tmp_path):
    runner, seed, _, *_ = setup_theme(tmp_path)
    runner.seed = {**seed, "theme_id": ""}
    runner.ready = []
    runner.reviewed = []
    runner._event = Mock()
    runner._qualify_b_tier = Mock(side_effect=[None, "balanced"])
    rows = []
    for aid, sh, fit, warn in [("low", 5, .25, False), ("first", 3, .6, True),
                               ("weak", 2.9, .7, True), ("balanced", 2, 1.3, False)]:
        alpha = _alpha(aid, sharpe=sh, fitness=fit)
        if warn:
            alpha["is"]["checks"][1].update(result="WARNING", value=.3)
        rows.append(("rank(signal)", {}, alpha, parse_alpha_checks(alpha)))
    runner._audit_b(rows, set())
    assert [c.args[0][2]["id"] for c in runner._qualify_b_tier.call_args_list] == ["first", "balanced"]
    assert not runner.ready and runner.reviewed == ["balanced"]
    assert {v["alpha_id"] for v in runner._event.call_args.args[1]["skipped"]} == {"low", "weak"}


@pytest.mark.parametrize("setup", [setup_theme, setup_pyramid])
def test_unknown_anchor_outranks_unrelated_fields(tmp_path, setup):
    runner, seed, *_ = setup(tmp_path)
    runner.seed = {**seed, "prototype_expressions_json": ["rank(anchor)"]}
    runner._event = Mock()
    runner.prior = {}
    runner.field_meta = {f"x{i}": {"id": f"x{i}", "type": "MATRIX", "coverage": .8,
                                  "dataset": "ds"} for i in range(30)}
    runner.field_meta["anchor"] = {"id": "anchor", "type": "MATRIX", "dataset": "ds"}
    profiles = runner._profiles(runner.field_meta)
    assert profiles[0]["id"] == "anchor" and profiles[0]["cov"] is None


def test_recipe_uses_actual_gaps_not_keys():
    from wq_autoforge.gates.repair_playbook import REPAIR_PLAYBOOK, failure_recipes, select_repair_recipes
    failures = [{"fitness": 2, "turnover": .15, "2Y_Sharpe": 2, "failed_RA": ["CONCENTRATED_WEIGHT"],
                 "gaps": {"RN_MISSING": "missing"}}]
    assert failure_recipes(failures) == [REPAIR_PLAYBOOK["RN_MISSING"], REPAIR_PLAYBOOK["CONCENTRATED_WEIGHT"]]
    assert REPAIR_PLAYBOOK["LOW_SHARPE"] not in failure_recipes([{"checks": []}])
    assert select_repair_recipes("risk-neutralized evidence missing") == [REPAIR_PLAYBOOK["RN_MISSING"]]


@pytest.mark.parametrize("track", ["theme", "pyramid"])
def test_progress_can_extend_initial_four_rounds(tmp_path, track):
    setup = setup_theme if track == "theme" else setup_pyramid
    runner, seed, store, *_ = setup(tmp_path)
    settings = _prepare_repair_runner(runner, seed, store, track=track)
    runner.max_batches = 12
    runner._local_selfcorr_warning = Mock(return_value=None)
    runner._ensure_quota = Mock()
    runner._qualified = Mock(return_value=False)
    runner._fit_candidates = Mock(return_value=([], []))
    runner._valid = Mock(return_value=["rank(signal)"])
    runner._call = Mock(return_value={"expressions": ["rank(signal)"]})
    runner._prompt = Mock(return_value=(["rank(signal)"], None))

    def result(i):
        alpha = _alpha(str(i), sharpe=1.1 + i * .11, fitness=.6)
        alpha["is"]["checks"][1]["value"] = .8
        return ("rank(signal)", settings, alpha, parse_alpha_checks(alpha))

    runner._execute_batch = Mock(side_effect=[[result(i)] for i in range(1, 7)])
    runner._improve(["rank(signal)"], [result(0)])
    assert runner._execute_batch.call_count == 6
