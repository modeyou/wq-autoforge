"""Tests for cross-run research memory aggregation and persistent lessons."""

from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.ops.research_memory import build_research_memory


def test_control_comparison_excludes_quick_and_multi_axis_changes():
    from wq_autoforge.ops.research_memory import _paired_settings

    def sim(aid, decay, neut, sharpe):
        return dict(alpha_id=aid, fingerprint=aid, expression="rank(x)", sharpe=sharpe,
                    settings_json={"decay": decay, "neutralization": neut})

    sims = [sim("QUICK:1", 2, "FAST", 3), sim("two", 4, "SLOW", 2),
            sim("one", 8, "FAST", 1.5), sim("base", 0, "FAST", 1)]
    assert list(_paired_settings(sims)) == [
        {"axis": "decay", "from": 0, "to": 8, "control": "base", "variant": "one",
         "delta": {"sharpe": .5}}]


def test_research_memory_classifies_promising_dead_and_lessons(tmp_path):
    store = AutoforgeStore(tmp_path / "mem.sqlite")

    # 1. Dead dataset: exhausted with weak Sharpe
    store.upsert_idea_seed(
        seed_id="dead_seed", track="theme", priority=60, region="USA", universe="TOP3000", delay=1,
        dataset_id="weak_ds", hypothesis="weak idea", prototype_expressions_json=["rank(a)"],
        stop_criteria_json={},
    )
    store.update_seed_status("dead_seed", "EXHAUSTED")
    store.upsert_run(
        run_id="run_dead", seed_id="dead_seed", track="theme", objective="weak",
        status="EXHAUSTED", budget_total=8, budget_used=8,
    )
    store.record_simulation(
        fingerprint="fp_dead", run_id="run_dead", expression="rank(a)",
        settings_json={}, status="COMPLETE",
        alpha_id="a_dead", sharpe=0.25, fitness=0.1, turnover=0.1, margin=0.001, raw_summary_json={},
    )

    # 2. Promising dataset: stuck with strong Sharpe needing iteration
    store.upsert_idea_seed(
        seed_id="prom_seed", track="pyramid", priority=80, region="JPN", universe="TOP1600", delay=1,
        dataset_id="risk68", hypothesis="risk dispersion", prototype_expressions_json=["rank(b)"],
        stop_criteria_json={}, pyramid_key="JPN:D1:risk",
    )
    store.update_seed_status("prom_seed", "STUCK")
    store.upsert_run(
        run_id="run_prom", seed_id="prom_seed", track="pyramid", objective="risk",
        status="STUCK", budget_total=16, budget_used=16,
    )
    store.record_simulation(
        fingerprint="fp_prom", run_id="run_prom", expression="rank(b)",
        settings_json={}, status="COMPLETE",
        alpha_id="a_prom", sharpe=1.45, fitness=0.72, turnover=0.35, margin=0.002, raw_summary_json={},
        returns=0.1, two_year_sharpe=1.2, failed_ra_count=1,
    )

    for aid, gaps, ret in [("trap", 0, .5), ("weak_returns", 0, .00001), ("too_many_fails", 4, .5)]:
        store.record_simulation(fingerprint=aid, run_id="run_prom", expression="rank(x)",
                                settings_json={}, status="COMPLETE", alpha_id=aid, sharpe=10,
                                returns=ret, two_year_sharpe=2.5, failed_ra_count=gaps)
    store.record_check(alpha_id="trap", check_name="CONCENTRATED_WEIGHT", result="FAIL")

    # 3. Record persistent lesson via store
    store.record_lesson_with_promotion(
        "jpn-risk68-decay", region="JPN", delay=1, category="risk", field_type="MATRIX",
        content="Use 60d ts_decay_linear on risk68 to lower turnover", evidence_runs=["run_prom"],
    )

    mem = build_research_memory(store, limit_runs=20)
    assert mem["dead_datasets_cooldown"] == []
    assert [row["dataset_id"] for row in mem["needs_second_angle"]] == ["weak_ds"]
    assert [row["dataset_id"] for row in mem["promising_to_iterate"]] == ["risk68"]
    assert mem["promising_to_iterate"][0]["best_abs_sharpe"] == 1.45
    assert len(mem["lessons"]) == 1
    assert "ts_decay_linear" in mem["lessons"][0]["content"]


def test_dead_dataset_requires_two_runs_and_real_repeated_evidence(tmp_path):
    store = AutoforgeStore(tmp_path / "cooldown.sqlite")
    for run_id in ("weak_1", "weak_2"):
        seed_id = f"seed_{run_id}"
        store.upsert_idea_seed(
            seed_id=seed_id, track="theme", region="USA", universe="TOP3000", delay=1,
            dataset_id="weak_repeat", hypothesis="weak", prototype_expressions_json=[],
            stop_criteria_json={},
        )
        store.upsert_run(run_id=run_id, seed_id=seed_id, track="theme", objective="weak",
                         status="EXHAUSTED", budget_total=8, budget_used=8)
    for index in range(8):
        store.record_simulation(
            fingerprint=f"weak_fp_{index}", run_id="weak_1" if index < 4 else "weak_2",
            expression=f"rank(a{index})", settings_json={}, status="COMPLETE",
            alpha_id=f"weak_{index}", sharpe=0.2, fitness=0.1, raw_summary_json={},
        )
    for run_id in ("error_1", "error_2"):
        seed_id = f"seed_{run_id}"
        store.upsert_idea_seed(
            seed_id=seed_id, track="theme", region="USA", universe="TOP3000", delay=1,
            dataset_id="error_repeat", hypothesis="errors", prototype_expressions_json=[],
            stop_criteria_json={},
        )
        store.upsert_run(run_id=run_id, seed_id=seed_id, track="theme", objective="errors",
                         status="STUCK", budget_total=10, budget_used=10)
    for index in range(10):
        store.record_simulation(
            fingerprint=f"error_fp_{index}", run_id="error_1" if index < 5 else "error_2",
            expression=f"rank(e{index})", settings_json={}, status="ERROR",
            alpha_id=f"error_{index}", raw_summary_json={},
        )
    memory = build_research_memory(store, limit_runs=20)
    assert {row["dataset_id"] for row in memory["dead_datasets_cooldown"]} == {
        "weak_repeat", "error_repeat",
    }


def test_recommendations_ignore_historical_anomalies_and_need_complete_evidence(tmp_path):
    store = AutoforgeStore(tmp_path / "mem.sqlite")
    store.upsert_run(run_id="r", track="theme", status="STUCK", objective="test", budget_total=6)

    def record(aid, **metrics):
        fields = dict(sharpe=5, returns=.125, failed_ra_count=0, two_year_sharpe=2)
        store.record_simulation(fingerprint=aid, alpha_id=aid, run_id="r", expression="rank(x)",
                                settings_json={}, status="COMPLETE", **{**fields, **metrics})

    record("bad")
    store.record_check(alpha_id="bad", check_name="CONCENTRATED_WEIGHT", result="FAIL")
    record("missing", two_year_sharpe=None)
    record("flat", two_year_sharpe=0)
    record("low", returns=.001)
    record("unknown", failed_ra_count=None)
    assert not build_research_memory(store)["promising_to_iterate"]
    record("strong", sharpe=2.5, failed_ra_count=2)
    record("better", sharpe=2, failed_ra_count=0)
    assert build_research_memory(store)["promising_to_iterate"][0]["best_sim"]["alpha_id"] == "better"
