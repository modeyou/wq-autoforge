from unittest.mock import Mock

from test_web_and_mcp import root, web  # noqa: F401 - root is required by the web fixture
from test_quality_upgrades import setup_theme
from wq_autoforge.ops.genius_rank import current_ny_season
from wq_autoforge.gates.ast_corrector import expression_inventory, validate_fields
from wq_autoforge.ops.season_inventory import _season


def candidate(store, aid, expr, tier="A"):
    store.upsert_candidate(alpha_id=aid, track="theme", tier=tier, region="USA", universe="TOP3000", atom_status="PASS",
                           delay=1, expression=expr, settings_json={}, metrics_json={"margin": .00061},
                           robustness_verdict="PASS", robustness_json={})


def test_nan_is_not_a_field_in_inventory_or_preflight():
    meta = {"nan_score": {"type": "MATRIX", "dataset_id": "test"}}
    for literal in ("nan", "NaN", "NAN"):
        expr = f"if_else(nan_score > 0, rank(nan_score), {literal})"
        assert expression_inventory(expr).fields_used == ["nan_score"]
        result = validate_fields(expr, meta)
        assert result.ok and result.fields_used == ["nan_score"]
    assert not validate_fields("if_else(nan_score > 0, nan_score, nan_other)", meta).ok


def test_inventory_and_projection(web):
    client, svc, brain, factory = web
    candidate(svc.store, "a", "rank(ts_mean(x,5))")
    candidate(svc.store, "b", "ts_mean(x,10)")
    assert _season("2026-10-01T03:59:00Z") == "2026-07-01"
    assert client.post("/api/pool/search", json={}).json()["baseline"]["issues"]
    factory.assert_not_called()
    cache = svc.data / "genius_cache"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"inventory_{current_ny_season()}.json").write_text("{", encoding="utf-8")
    assert client.post("/api/pool/search", json={}).json()["baseline"]["issues"] == [
        "当季基准缓存损坏，请重新同步"
    ]
    brain.get_user_alphas.return_value = {"count": 2, "results": [
        {"id": "existing", "type": "REGULAR", "dateSubmitted": current_ny_season()+"T12:00:00Z",
         "regular": {"code": "v=rank(y); group_rank(v, industry)"}},
        {"id": "old", "type": "REGULAR", "dateSubmitted": "2012-01-01T12:00:00Z"}]}
    own = brain.get_genius_board_page.return_value["results"][0]
    own.update(alphaCount=1, fieldCount=1, operatorCount=2, operatorAvg=2, fieldAvg=1)
    assert client.post("/api/pool/refresh", json={}).json()["issues"] == []
    result = client.post("/api/pool/basket", json={"ids": ["a", "b"]}).json()
    assert result["added"] == {"operators": ["ts_mean"], "fields": ["x"]}
    assert result["after"]["values"]["operatorAvg"] == 5/3
    assert result["after"]["values"]["fieldCount"] == 2
    assert client.post("/api/pool/basket", json={"ids": ["a", "a"]}).status_code == 422
    assert svc.store.get_candidate("a")["status"] == "READY"
    factory.assert_called_once()
    own.update(fieldCount=2)
    assert client.post("/api/pool/refresh", json={}).json()["issues"]
    assert "after" not in client.post("/api/pool/basket", json={"ids": ["a"]}).json()


def test_qualification_tabs_and_no_manual_promotion(web):
    client, svc, _, factory = web
    candidate(svc.store, "a", "rank(x)")
    candidate(svc.store, "b", "rank(y)", tier="B")
    svc.store.upsert_candidate(alpha_id="p", track="theme", tier="B", region="USA", universe="TOP3000",
                               delay=1, expression="rank(z)", settings_json={}, metrics_json={},
                               robustness_verdict="PASS", robustness_json={}, regular_status="FAIL",
                               atom_status="FAIL", powerpool_status="PASS")
    for status, aid in (("READY", "a"), ("REVIEW_B", "b"), ("PURE_PPA", "p")):
        rows = client.post("/api/pool/search", json={"view": status}).json()["rows"]
        assert len(rows) == 1 and rows[0]["alpha_id"] == aid and rows[0]["research_status"] == status
    assert client.post("/api/candidates/b/status", json={"status": "READY"}).status_code == 422
    factory.assert_not_called()


def test_review_filters_and_history(web):
    client, svc, _, factory = web
    candidate(svc.store, "test", "rank(ts_mean(x,10))", tier="B")
    with svc.store._connection() as db:
        db.execute("""WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<201)
                    INSERT INTO candidates(alpha_id,track,tier,region,universe,delay,expression,settings_json,
                    metrics_json,robustness_verdict,robustness_json,created_at,updated_at)
                    SELECT 'other'||n,'theme','B','USA','T',1,'rank(y)','{}','{}','PASS','{}','2099','2099'
                    FROM seq""")
    assert client.post("/api/pool/search", json={}).json()["counts"]["all"] == 202
    response = client.post("/api/pool/search", json={"ranges": {"margin": [6, 7]}, "filters": {"tier": "B"}})
    assert response.json()["total"] == 1 and response.json()["counts"]["all"] == 1
    assert client.get("/api/pool/detail/test").json()["fields"] == ["x"]
    assert client.post("/api/pool/search", json={"ranges": {"margin": [7, 6]}}).status_code == 422
    factory.assert_not_called()


def test_history_view_keeps_rejected_simulation_outside_candidates(web):
    client, svc, _, _ = web
    svc.store.upsert_run(run_id="run", track="pyramid", objective="history", status="DONE",
                         budget_total=1, budget_used=1, region="USA", universe="TOP3000", delay=1)
    svc.store.record_simulation(
        run_id="run", alpha_id="history", fingerprint="history-fp", expression="rank(x)",
        settings_json={}, status="DONE", sharpe=1.7, fitness=.9, turnover=.04, margin=.0006,
        returns=.08, drawdown=.03, two_year_sharpe=1.7, operator_count=1, single_dataset=1,
    )
    svc.store.log_event("CANDIDATE_REJECTED", {
        "alpha_id": "history", "gate": "pyramid_checks",
        "reasons": ["turnover 0.04 is below 0.05"],
    }, track="pyramid", run_id="run")
    candidate(svc.store, "ready", "rank(y)")
    svc.store.record_check(alpha_id="ready", check_name="LOW_2Y_SHARPE", actual_val=1.8, result="PASS")
    svc.store.record_check(alpha_id="history", check_name="LOW_SUB_UNIVERSE_SHARPE", actual_val=.9, result="FAIL")
    svc.store.record_check(alpha_id="history", check_name="CONCENTRATED_WEIGHT", result="WARNING")
    svc.store.record_check(alpha_id="unrelated", check_name="OTHER", result="FAIL")
    ready = client.post("/api/pool/search", json={}).json()["rows"]
    assert len(ready) == 1 and ready[0]["two_year"] == 1.8 and not ready[0]["warnings"]
    result = client.post("/api/pool/search", json={"view": "history"}).json()
    assert result["rows"][0]["sub"] == .9
    assert result["rows"][0]["warnings"] == ["LOW_SUB_UNIVERSE_SHARPE", "CONCENTRATED_WEIGHT"]
    assert result["total"] == 1 and result["counts"]["history"] == 1
    assert result["rows"][0]["reason"] == "低于换手下限"
    assert svc.store.get_candidate("history") is None


def test_theme_profile_sign_and_strategy(tmp_path):
    runner, seed, *_ = setup_theme(tmp_path)
    runner._event = Mock()
    runner.seed = {**seed, "prototype_expressions_json": ["rank(aux)"]}
    runner.is_3x, runner.theme_fields, runner.prior = True, {"signal"}, {}
    runner.field_meta = {k: {"id": k, "type": "MATRIX", "dataset": "ds"} for k in ("aux", "signal")}
    profiles = runner._profiles(runner.theme_fields)
    assert [p["theme_eligible"] for p in profiles] == [True, False]
    runner.origins, runner.generation = {"-rank(aux)": {"position": 1}}, {}
    runner._origin("rank(aux)", Mock(fixed_expr="rank(aux)"))
    assert runner.origins["rank(aux)"]["sign_flipped"]
    runner._wait_ready = Mock()
    runner.router = Mock()
    runner.router.call_json.return_value.data = {"expressions": [f"rank(x{i})" for i in range(14)]}
    result = runner._call("repair_candidate", "repair", {"round": 1})
    assert len(result["expressions"]) == 12
    assert runner.generation["rank(x5)"]["requested_strategy"] == "structural"
    assert expression_inventory("group_rank(x, industry)").fields_used == ["x"]
