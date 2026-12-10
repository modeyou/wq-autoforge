"""Tests for cross-run research memory aggregation and persistent lessons."""

from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.ops.research_memory import build_research_memory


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
    )

    # 3. Record persistent lesson via store
    store.record_lesson_with_promotion(
        "jpn-risk68-decay", region="JPN", delay=1, category="risk", field_type="MATRIX",
        content="Use 60d ts_decay_linear on risk68 to lower turnover", evidence_runs=["run_prom"],
    )

    mem = build_research_memory(store, limit_runs=20)
    assert [row["dataset_id"] for row in mem["dead_datasets_cooldown"]] == ["weak_ds"]
    assert [row["dataset_id"] for row in mem["promising_to_iterate"]] == ["risk68"]
    assert mem["promising_to_iterate"][0]["best_abs_sharpe"] == 1.45
    assert len(mem["lessons"]) == 1
    assert "ts_decay_linear" in mem["lessons"][0]["content"]
