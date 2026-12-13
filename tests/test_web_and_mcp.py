import asyncio
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from wq_autoforge.brain.client import CaptchaRequiredError
from wq_autoforge.mcp_bridge.server import create_server
from wq_autoforge.ops.control import ControlService
from wq_autoforge.web.app import create_app, serve
from test_genius_rank import row
from test_worker_and_daily_brief import root


@pytest.fixture
def web(root):
    brain = Mock()
    brain.get_self_id.return_value = "mock-self"
    brain.get_genius_board_page.return_value = {"results": [row("mock-self")], "count": 1}
    factory = Mock(side_effect=lambda **_: nullcontext(brain))
    service = ControlService(root, brain_factory=factory, notifier_factory=lambda _: Mock())
    with TestClient(create_app(root, service=service)) as client:
        yield client, service, brain, factory


def test_web_overview_status_and_plan(web):
    client, svc, _, _ = web
    page = client.get("/")
    assert page.status_code == 200 and "Autoforge 指挥台" in page.text
    assert "MultiSim 槽位" in page.text and "activity-list" in page.text
    assert client.get("/pool.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/favicon.ico").status_code == 204
    assert 'name="max_daily_refills" min="1" max="24"' not in page.text
    assert 'name="target_seeds_per_refill" min="2" max="30"' not in page.text
    for key in ("overview", "seeds", "candidates", "runs", "events", "genius", "reports"):
        assert client.get(f"/api/{key}").status_code == 200
    assert client.get("/api/overview").json()["daily_sim_limit"] == 6000
    svc.store.update_worker_activity("run-a", {"run_id": "run-a", "seed_id": "seed-a", "phase": "FULL"})
    svc.store.update_worker_activity("run-b", {"run_id": "run-b", "seed_id": "seed-b", "phase": "REPAIR"})
    svc.store.upsert_run(run_id="throughput-run", track="theme", objective="overview",
                         status="RUNNING", budget_total=100)
    svc.store.upsert_batch(batch_id="running", run_id="throughput-run", phase="FULL", sim_mode="FULL",
                           status="RUNNING", expression_count=10, settings_json={})
    svc.store.upsert_batch(batch_id="not-sent", run_id="throughput-run", phase="FULL", sim_mode="FULL",
                           status="NOT_SENT", expression_count=10, settings_json={})
    overview = client.get("/api/overview").json()
    assert {row["run_id"] for row in overview["worker_activities"]} == {"run-a", "run-b"}
    assert overview["worker_activity"]["active_runs"] == 2
    assert overview["max_concurrent_multisim"] == 8
    assert overview["running_multisim_count"] == 1
    assert overview["throughput_2h"] == {
        "window_hours": 2, "batch_count": 1, "avg_batch_size": 10.0,
        "total_simulations": 10, "sims_per_hour": 5.0,
    }
    assert client.post("/api/control/status", json={"status": "PAUSED"}).json()["status"] == "PAUSED"
    svc.store.set_runtime_status("PAUSED_CAPTCHA")
    for body in ({"status": "RUNNING"}, {"status": "PAUSED"}, {"status": "STOPPED"},
                 {"status": "RUNNING", "confirm_captcha_resolved": "true"}):
        assert client.post("/api/control/status", json=body).status_code == 422
    assert client.post("/api/control/status", json={"status": "RUNNING", "confirm_captcha_resolved": True}).is_success
    assert client.post("/api/control/plan", json={"daily_sim_limit": 6001}).status_code == 422
    assert client.post("/api/control/plan", json={"daily_sim_limit": 6000}).is_success
    assert client.post("/api/control/plan", json={"track_weights": {"theme": 1}}).status_code == 422
    updated = client.post("/api/control/plan", json={"daily_sim_limit": 3500, "notes": "tune"}).json()
    assert updated["daily_sim_limit"] == 3500
    assert svc.store.get_latest_plan()["payload_json"]["notes"] == "tune"
    assert client.get("/api/overview").json()["daily_sim_limit"] == 3500
    assert client.post("/api/control/status", data={"status": "STOPPED"}).status_code == 403
    assert client.post("/api/control/status", headers={"Origin": "https://other.invalid"},
                       json={"status": "STOPPED"}).status_code == 403
    assert client.get("/", headers={"Host": "other.invalid"}).status_code == 400
    with pytest.raises(ValueError):
        serve(host="0.0.0.0")


def test_refill_plan_hot_reload_and_same_origin_control(web, monkeypatch):
    client, svc, _, factory = web
    path = "/api/control/refill"
    assert "自动补弹（路线 B）" in client.get("/").text
    initial = client.get("/api/overview").json()["commander_refill_status"]
    assert initial["enabled"] and initial["daily_count"] == 0
    assert client.post("/api/control/plan", json={"commander_refill": {"backends": []}}).status_code == 422
    update = {"enabled": False, "backends": ["llm_router_gpt", "antigravity_gemini"], "min_pending_total": 4,
              "max_daily_refills": 100, "target_seeds_per_refill": 100,
              "antigravity_model": "flash", "reuse_conversation": False}
    res = client.post("/api/control/plan", json={"commander_refill": update})
    assert res.is_success
    assert update.items() <= client.get("/api/overview").json()["commander_refill_status"].items()
    assert client.post(path, json={"force": False}).json()["reason"] == "disabled"
    factory.assert_not_called()

    invoke = Mock(return_value={"status": "REPLENISHED", "added": 2})
    monkeypatch.setattr("wq_autoforge.ops.control.CommanderRefiller.maybe_refill", invoke)
    assert client.post(path, json={"backend": "unknown"}).status_code == 422
    assert client.post(path, json={}, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post(path, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post(path, data={}).status_code == 403
    invoke.assert_not_called()
    response = client.post(path, json={"backend": "llm_router_gpt"}, headers={"Origin": "http://testserver"})
    assert response.json() == {"status": "REPLENISHED", "added": 2}
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert invoke.call_args.args[0].commander_refill.antigravity_model == "flash"
    assert invoke.call_args.kwargs == {"backend_override": "llm_router_gpt", "force": True,
                                       "total_used": 0, "automatic_limit": 6000}
    invoke.side_effect = CaptchaRequiredError()
    assert client.post(path, json={}).status_code == 409
    assert svc.store.get_runtime_status() == "PAUSED_CAPTCHA"
    assert client.post(path, json={}).status_code == 409
    assert invoke.call_count == 2


def test_web_seed_candidate_and_report_endpoints(web):
    client, svc, _, _ = web
    body = dict(region="USA", universe="TOP3000", delay=1, dataset_id="sample", hypothesis="test a signal",
                prototype_expressions=["rank(signal)"], stop_criteria={"min_quick_sharpe": 1})
    assert client.post("/api/seeds", json=body | {"region": "../"}).status_code == 422
    added = client.post("/api/seeds", json=body)
    assert added.status_code == 201
    sid = added.json()["seed_id"]
    assert client.get("/api/seeds?status=PENDING").json()[0]["seed_id"] == sid
    assert client.post(f"/api/seeds/{sid}/status", json={"status": "CANCELLED"}).json()["status"] == "CANCELLED"
    assert client.post("/api/seeds/missing/status", json={"status": "PENDING"}).status_code == 404
    svc.store.upsert_candidate(alpha_id="fixture", track="theme", tier="S", region="USA", universe="TOP3000",
                               delay=1, expression="rank(signal)", settings_json={}, metrics_json={}, atom_status="PASS",
                               robustness_verdict="PASS", robustness_json={})
    assert len(client.get("/api/candidates?status=READY").json()) == 1
    assert client.post("/api/candidates/fixture/status", json={"status": "SUBMITTED"}).json()["status"] == "SUBMITTED"
    assert client.post("/api/candidates/missing/status", json={"status": "READY"}).status_code == 404
    assert client.get("/api/reports/2026-10-01").status_code == 404
    svc.save_report("2026-10-01", "# locally saved", {"ready": 1}, False)
    assert client.get("/api/reports").json()[0]["report_date"] == "2026-10-01"
    assert client.get("/api/reports/2026-10-01").json()["markdown"] == "# locally saved"


def test_web_genius_get_is_offline_and_explicit_refresh(web):
    client, svc, brain, factory = web
    assert client.get("/api/genius").json()["status"] == "cache_missing"
    assert client.get("/api/genius?what_if=operatorAvg%3Dnan").status_code == 422
    factory.assert_not_called()
    assert client.post("/api/genius/refresh", json={}).json()["status"] == "ok"
    assert client.get("/api/genius?what_if=operatorCount%3D50").json()["self"]["operatorCount"] == 50
    brain.get_genius_board_page.assert_called_once()
    svc.store.set_runtime_status("PAUSED_CAPTCHA")
    assert client.post("/api/genius/refresh", json={}).status_code == 409
    factory.assert_called_once()


def test_pyramid_overview_seed_filter_candidates_and_explicit_targets(web):
    client, svc, brain, factory = web
    store = svc.store
    store.set_runtime_kv("pyramid_batch_counter", 10)
    store.log_event("PYRAMID_DIVERSITY_REVIEW", {"batch_counter": 10}, track="pyramid")
    status = client.get("/api/overview").json()
    assert status["automatic_total_limit"] == 6000 and status["reserve_sim_buffer"] == 0
    expected = {k: int(status["automatic_total_limit"] * v) for k, v in status["track_weights"].items()}
    assert status["track_base_limits"] == expected
    assert status["track_sim_counts"] == {"theme": 0, "pyramid": 0, "super_alpha": 0}
    assert status["pyramid_batch_counter"] == status["latest_diversity_review"]["batch_counter"] == 10
    fields = dict(region="USA", universe="TOP3000", delay=1, dataset_id="sample")
    body = dict(**fields, hypothesis="test a signal", prototype_expressions=["rank(signal)"])
    assert client.post("/api/seeds", json=body).status_code == 201
    pyramid = client.post("/api/seeds", json=body | {"track": "pyramid", "pyramid_key": "USA:1:model"}).json()
    assert client.get("/api/seeds?track=pyramid").json() == [pyramid]
    store.upsert_candidate(**fields, alpha_id="p", track="pyramid", tier="S", expression="rank(signal)",
                           pyramid_key="USA:1:model", mutual_corr=0.25, settings_json={}, metrics_json={}, atom_status="PASS",
                           robustness_verdict="PASS", robustness_json={})
    [candidate] = client.get("/api/candidates?track=pyramid").json()
    assert candidate["pyramid_key"] == "USA:1:model" and candidate["mutual_corr"] == 0.25
    assert client.get("/api/candidates?track=theme").json() == []
    assert client.get("/").is_success
    assert client.get("/api/pyramids?season=invalid").status_code == 422
    assert client.get("/api/pyramids", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    factory.assert_not_called()
    cell = {"region": "USA", "delay": 1, "category": {"id": "model", "owner": "PRIVATE"}}
    brain.get_pyramid_alphas.return_value = {"pyramids": [{**cell, "alphaCount": 2}]}
    brain.get_pyramid_multipliers.return_value = {"pyramids": [{**cell, "multiplier": 2}]}
    targets = client.get("/api/pyramids?season=2026-10-01")
    assert targets.status_code == 200 and "PRIVATE" not in targets.text
    assert targets.json()["half_lit"][0]["remaining"] == 1
    brain.get_pyramid_alphas.assert_called_once_with("2026-10-01", "2026-12-31")
    brain.get_pyramid_multipliers.assert_called_once()
    store.set_runtime_status("PAUSED_CAPTCHA")
    assert client.get("/api/pyramids").status_code == 409
    factory.assert_called_once()


def test_super_alpha_seed_and_explicit_account_ops_endpoint(web):
    client, svc, brain, factory = web
    sa_body = dict(track="super_alpha", region="EUR", universe="TOP2500", delay=1, dataset_id="",
                   hypothesis="EUR 3-5 search", prototype_expressions=[], stop_criteria={"max_sims": 4})
    assert client.post("/api/seeds", json=sa_body | {"region": "ALL"}).status_code == 422
    assert client.post("/api/seeds", json=sa_body | {"track": "theme"}).status_code == 422
    created = client.post("/api/seeds", json=sa_body)
    assert created.status_code == 201 and created.json()["track"] == "super_alpha"
    assert len(client.get("/api/seeds?track=super_alpha").json()) == 1
    assert client.get("/api/account-ops", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    factory.assert_not_called()
    brain.get_user_alphas.return_value = {"count": 1, "results": [
        {"id": "a1", "stage": "OS", "status": "ACTIVE", "type": "REGULAR", "osmosisPoints": 0,
         "settings": {"region": "EUR", "delay": 1}, "user": "PRIVATE"}]}
    brain.get_base_payment.return_value = {
        "currency": "USD", "yesterday": 20.0, "current": 200.0, "previous": 180.0, "ytd": 1200.0, "total": 2400.0,
        "records": [["2026-12-08", 20.0]], "email": "PRIVATE",
    }
    ops = client.get("/api/account-ops")
    assert ops.status_code == 200 and "PRIVATE" not in ops.text
    assert ops.json()["osmosis"]["total_os_alphas"] == 1
    assert ops.json()["payment"]["yesterday"] == 20.0
    svc.store.set_runtime_status("PAUSED_CAPTCHA")
    assert client.get("/api/account-ops").status_code == 409
    factory.assert_called_once()


def test_fastmcp_registers_exact_surface_and_executes_local_tools(root):
    service = ControlService(root, brain_factory=Mock(side_effect=AssertionError("no real transport")))
    server = create_server(root, service=service)

    async def verify():
        tools = await server.list_tools()
        assert {t.name for t in tools} == {"autoforge_" + op for op in (
            "overview", "daily_brief", "genius_rank", "list_themes", "dataset_brief", "list_seeds", "add_seed",
            "update_plan", "list_candidates", "mark_candidate", "save_daily_report", "control_worker")}
        for name, args in (("overview", {}), ("control_worker", {"status": "PAUSED"}),
                           ("list_seeds", {}), ("genius_rank", {})):
            await server.call_tool(f"autoforge_{name}", args)

    asyncio.run(verify())
    assert service.store.get_runtime_status() == "PAUSED"
