from contextlib import nullcontext
from datetime import datetime, timedelta
import json
from subprocess import CompletedProcess
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from wq_autoforge.brain.client import BrainHTTPError, CaptchaRequiredError
from wq_autoforge.cli import main
from wq_autoforge.config import CommanderRefillConfig, load_models_config, load_plan, load_tracks_config
from wq_autoforge.db.store import AutoforgeStore
from wq_autoforge.engine import refiller
from wq_autoforge.engine.refiller import CommanderRefiller
from wq_autoforge.engine.worker import AutoforgeWorker
from wq_autoforge.filelock import file_lock
from wq_autoforge.llm.router import LLMAttempt, LLMError
from test_worker_and_daily_brief import root, seed


@pytest.fixture
def setup(root):
    config = root / "config"
    plan_path = config / "plan.json"
    raw = json.loads(plan_path.read_text(encoding="utf-8"))
    raw.pop("commander_refill", None)
    plan_path.write_text(json.dumps(raw), encoding="utf-8")
    store = AutoforgeStore(root / "data" / "autoforge.sqlite")
    return store, load_plan(plan_path), load_tracks_config(config / "tracks.json"), load_models_config(
        config / "models.json")


def _run(instance, config, **kwargs):
    _, plan, tracks, models = config
    return instance.maybe_refill(plan, tracks, models, **({"total_used": 0, "automatic_limit": 3000} | kwargs))


def _mock_agent(monkeypatch):
    monkeypatch.setattr(refiller.shutil, "which", lambda _: "agentapi.bat")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "mock")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "mock")


def _completed(code=0, stdout="", stderr=""):
    return CompletedProcess([], code, stdout=stdout, stderr=stderr)


@pytest.mark.parametrize(("raw", "expected"), [
    ("USA / D1 fundamental", "USA:D1:fundamental"),
    ("USA|| D1  fundamental//quality", "USA:D1:fundamental:quality"),
    ({"invalid": "object"}, ""),
])
def test_sanitize_pyramid_key(raw, expected):
    cleaned = refiller._sanitize_seed_item({"pyramid_key": raw})
    assert cleaned["pyramid_key"] == expected


def test_guardrails_lock_and_ny_daily_reset(root, setup, monkeypatch):
    store, plan, *_ = setup
    now = datetime(2026, 12, 10, 23, 59)
    monkeypatch.setattr(refiller, "ny_now", lambda: now)
    runner = Mock()
    instance = CommanderRefiller(root, store, subprocess_runner=runner)
    assert plan.commander_refill == CommanderRefillConfig()
    assert CommanderRefillConfig(max_daily_refills=100).max_daily_refills == 100
    assert CommanderRefillConfig(target_seeds_per_refill=100).target_seeds_per_refill == 100
    with pytest.raises(ValidationError):
        CommanderRefillConfig(max_daily_refills=0)
    with pytest.raises(ValidationError):
        CommanderRefillConfig(target_seeds_per_refill=1)
    with pytest.raises(ValidationError, match="must not repeat"):
        CommanderRefillConfig(backends=["antigravity_gemini"] * 2)
    with pytest.raises(ValueError, match="Invalid commander"):
        _run(instance, setup, backend_override="unknown")
    assert _run(instance, setup, total_used=3000)["reason"] == "budget_exhausted"
    for status, reason in [("PAUSED", "worker_not_running"), ("STOPPED", "worker_not_running"),
                           ("PAUSED_CAPTCHA", "paused_captcha")]:
        store.set_runtime_status(status)
        assert _run(instance, setup)["reason"] == reason
        if status != "PAUSED":
            assert _run(instance, setup, force=True)["reason"] == reason
    store.set_runtime_status("RUNNING", confirm_captcha_resolved=True)
    plan.commander_refill.enabled = False
    assert _run(instance, setup)["reason"] == "disabled"
    plan.commander_refill.enabled = True
    with file_lock(root / "data" / ".refill.lock"):
        assert _run(instance, setup)["reason"] == "in_progress"
    for n in range(3):
        seed(store, str(n))
    assert _run(instance, setup) == {"status": "SKIPPED", "reason": "sufficient_ammo", "pending_total": 3}
    store.update_seed_status("0", "CANCELLED")
    store.set_runtime_kv("refill_last_at", refiller.time.time())
    assert _run(instance, setup)["reason"] == "cooldown"
    store.set_runtime_kv("refill_last_at", refiller.time.time() - 4000)
    store.set_runtime_kv("refill_daily_counts", {"2026-12-10": 8})
    assert _run(instance, setup)["reason"] == "daily_cap_reached"
    assert instance.status_snapshot(store, plan)["daily_count"] == 8
    now += timedelta(minutes=1)
    assert instance.status_snapshot(store, plan)["daily_count"] == 0
    runner.assert_not_called()


@pytest.mark.parametrize("existing_state,expected_commands,expected_status,reused", [
    (None, ["new-conversation"], "TRIGGERED", False),
    ('{"archived":false}', ["get-conversation-metadata", "send-message"], "TRIGGERED", True),
    ('{"archived":true}', ["get-conversation-metadata", "new-conversation"], "TRIGGERED", False),
    ("RUN_STATE_RUNNING", ["get-conversation-metadata"], "IN_PROGRESS", None),
])
def test_antigravity_session_reuse(root, setup, monkeypatch, existing_state, expected_commands, expected_status, reused):
    _mock_agent(monkeypatch)
    store, plan, *_ = setup
    plan.commander_refill.antigravity_model = "flash"
    old_id, new_id = str(uuid4()), str(uuid4())
    if existing_state:
        store.set_runtime_kv("refill_antigravity_conv_id", old_id)
    runner = Mock(side_effect=lambda args, **kwargs: (
        _completed(stdout=existing_state) if args[1] == "get-conversation-metadata" else _completed(stderr=new_id)
    ))
    brain = Mock(side_effect=AssertionError("no BRAIN reads"))
    instance = CommanderRefiller(root, store, subprocess_runner=runner, brain_factory=brain)
    result = _run(instance, setup)
    assert result["status"] == expected_status and result["model"] == "flash"
    assert result["conversation_id"] == (new_id if "new-conversation" in expected_commands else old_id)
    assert [c.args[0][1] for c in runner.call_args_list] == expected_commands
    status = instance.status_snapshot(store, plan)
    if expected_status == "TRIGGERED":
        assert result["reused"] is reused and status["last_refill"] == result and status["daily_count"] == 1
        assert _run(instance, setup)["reason"] == "cooldown"
        args = runner.call_args.args[0]
        if reused:
            assert args[1] == "send-message" and "--as-user" not in args
        else:
            assert "--model=flash" in args
        assert "research-memory --limit-runs 40" in args[-1]
        assert "add-seeds-file" in args[-1] and "Never submit any alpha" in args[-1]
    else:
        assert status["daily_count"] == 0 and status["last_refill"] is None
    brain.assert_not_called()


def _proposal(dataset, *, track="theme", expr="rank(signal)", hypothesis="signal hypothesis"):
    return {"track": track, "region": "USA", "universe": "TOP1000", "dataset_id": dataset,
            "hypothesis": hypothesis, "prototype_expressions": [expr], "priority": 90}


def _fake_scout(data):
    brain, router = Mock(), Mock()
    brain.get_themes.return_value = [
        {"id": "theme_low", "name": "USA/D1 TOP500", "multiplier": 1.5},
        {"id": "theme_high", "name": "USA/D1 TOP1000", "multiplier": 3.0},
        {"id": "theme_mid", "name": "USA/D1 TOP3000", "multiplier": 2.0},
    ]
    brain.get_datafields.return_value = {"results": [
        {"dataset": {"id": "dead"}, "id": "dead_field", "type": "MATRIX", "alphaCount": 0},
        {"dataset": {"id": "fresh"}, "id": "other", "type": "MATRIX", "alphaCount": 9},
        {"dataset": {"id": "fresh"}, "id": "signal", "type": "MATRIX", "alphaCount": 1},
    ]}
    cell = {"region": "USA", "category": "model", "delay": 1}
    brain.get_pyramid_alphas.return_value = {"pyramids": [cell | {"alphaCount": 1}]}
    brain.get_pyramid_multipliers.return_value = {"pyramids": [cell | {"multiplier": 2}]}
    brain.get_datasets.side_effect = lambda **kw: {"count": 1, "results": [
        {"id": "fresh" if kw.get("theme") else "pyramid_fresh", "alphaCount": 2}]}
    brain.get_user_alphas.return_value = {"count": 1, "results": [
        {"id": "used", "type": "REGULAR", "dateSubmitted": refiller.current_ny_season()+"T12:00:00Z",
         "regular": {"code": "rank(x)"}}]}
    brain.get_operators.return_value = [
        {"name": name, "scope": ["REGULAR"], "level": "ALL", "definition": f"{name}(x)"}
        for name in ("rank", "reverse", "abs")
    ]
    router.call_json.return_value = Mock(data=data, model="mock-scout")
    return brain, router


def test_gpt_fallback_scouting_preflight_and_evidence(root, setup, monkeypatch):
    _mock_agent(monkeypatch)
    store, plan, tracks, _ = setup
    plan.commander_refill.target_seeds_per_refill = 2
    tracks.pyramid.banned_operators.append("reverse")
    seed(store, "pending")
    memory = dict(dead_datasets_cooldown=[{"region": "USA", "dataset_id": "dead"}],
                  promising_to_iterate=[{"best_sim": {"sharpe": 1.0}, "diagnoses": ["a", "b", "c"]}],
                  lessons=[{"content": "主题" * 4000}] * 8)
    monkeypatch.setattr(refiller, "build_research_memory", lambda *a, **kw: memory)
    brain, router = _fake_scout({"seeds": [
        {},
        _proposal("sample"),
        _proposal("dead"),
        _proposal("broken", expr="rank("),
        _proposal("banned", track="pyramid", expr="reverse(signal)"),
        _proposal("fresh") | {"prototype_expressions": ["rank(", "rank( signal )"]},
        _proposal("fresh"),
        _proposal("pyramid_fresh", track="pyramid"),
    ], "lessons": [{"id": "lesson", "region": "USA", "category": "model", "content": "Use low-usage fields"}]})
    runner = Mock(return_value=_completed(2, stderr="raw subprocess output"))
    instance = CommanderRefiller(root, store, subprocess_runner=runner, brain_factory=lambda **_: nullcontext(brain),
                                 router_factory=lambda *_, **__: nullcontext(router))
    result = _run(instance, setup)
    assert (result["status"], result["added"], result["rejected"]) == ("REPLENISHED", 2, 6)
    role, _, prompt = router.call_json.call_args.args
    assert role == "commander_scout" and len(prompt.encode("utf-8")) <= 50_000
    packet = json.loads(prompt)
    assert [t["id"] for t in packet["active_themes"]] == ["theme_high", "theme_mid"]
    assert packet["theme_blue_ocean_datasets"][0]["fields"][0]["id"] == "signal"
    assert packet["pyramid_target_datasets"][0]["dataset_id"] == "pyramid_fresh"
    assert packet["promising_to_iterate"][0]["diagnoses"] == ["a", "b"]
    assert packet["dead_datasets_cooldown"] == [["USA", "dead"]]
    assert "rank" in packet["operators"] and "reverse" not in packet["operators"]
    first, second = [store.get_idea_seed(sid) for sid in result["seed_ids"]]
    assert first["prototype_expressions_json"] == ["rank(signal)"] and second["track"] == "pyramid"
    assert second["stop_criteria_json"]["target_new_operators"] == ["abs"]
    assert first["priority"] == 65 and first["created_by"] == "refiller:mock-scout"
    assert store.get_lesson("lesson")["stage"] == "hypothesis"
    assert store.get_lesson("lesson")["evidence_runs_json"] == []
    assert store.list_events(event_type="COMMANDER_REFILL_FALLBACK")[0]["payload_json"]["reason"] == "agentapi_exit_2"
    event = store.list_events(event_type="COMMANDER_REFILL_TRIGGERED")[0]["payload_json"]
    assert event["plan_version"] and event["attempts"] == 1
    assert event["reject_reasons"]["scope_filtered"] >= 1


def test_scout_repairs_defects_and_stops_when_target_is_reached(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 3
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    router.call_json.side_effect = [
        Mock(data={"seeds": [
            _proposal("seed1", hypothesis="h1", expr="rank(signal)"),
            _proposal("broken", hypothesis="bad", expr="rank("),
        ]}, model="round-one"),
        Mock(data={"seeds": [
            _proposal("seed1", hypothesis="h2", expr="reverse(rank(signal))"),
            _proposal("seed2", hypothesis="h3", expr="rank(signal)"),
        ]}, model="round-two"),
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["status"] == "REPLENISHED"
    assert result["added"] == 3 and result["attempts"] == 2
    assert result["reject_reasons"]["ast_or_op_preflight"] == 1
    assert router.call_json.call_count == 2
    repair_packet = json.loads(router.call_json.call_args_list[1].args[2])
    assert repair_packet["remaining_needed"] == 2
    assert repair_packet["reject_reasons"]["ast_or_op_preflight"] == 1
    assert any(item["reason"] == "ast_or_op_preflight" for item in repair_packet["defect_list"])
    assert repair_packet["queued_expression_summaries"]["theme:USA:seed1"] == [["rank(signal)"]]


@pytest.mark.parametrize("failure", ["llm_error", "invalid_seeds"])
def test_scout_returns_partial_success_when_repair_round_fails(root, setup, monkeypatch, failure):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 2
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    failed_result = (
        LLMError("temporary model failure")
        if failure == "llm_error"
        else Mock(data={"seeds": "invalid"}, model="mock-scout")
    )
    router.call_json.side_effect = [
        Mock(data={"seeds": [_proposal("seed1", hypothesis="h1")]}, model="mock-scout"),
        failed_result,
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["status"] == "REPLENISHED"
    assert result["added"] == 1 and result["attempts"] == 2
    assert router.call_json.call_count == 2
    assert not store.list_events(event_type="COMMANDER_REFILL_FAILED")


def test_scout_repair_prompt_only_contains_previous_round_defects(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 3
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    router.call_json.side_effect = [
        Mock(data={"seeds": [
            _proposal("seed1", hypothesis="h1"),
            _proposal("bad_one", hypothesis="bad1", expr="rank("),
        ]}, model="mock-scout"),
        Mock(data={"seeds": [
            _proposal("seed2", hypothesis="h2"),
            _proposal("bad_two", hypothesis="bad2", expr="rank("),
        ]}, model="mock-scout"),
        Mock(data={"seeds": [_proposal("seed3", hypothesis="h3")]}, model="mock-scout"),
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["status"] == "REPLENISHED" and result["attempts"] == 3
    second_prompt = json.loads(router.call_json.call_args_list[1].args[2])
    third_prompt = json.loads(router.call_json.call_args_list[2].args[2])
    second_defects = {item["dataset_id"] for item in second_prompt["defect_list"]}
    third_defects = {item["dataset_id"] for item in third_prompt["defect_list"]}
    assert "bad_one" in second_defects
    assert "bad_two" in third_defects
    assert "bad_one" not in third_defects


def test_scout_repair_loop_uses_at_most_five_rounds(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 5
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    router.call_json.side_effect = [
        Mock(data={"seeds": [_proposal(f"seed{i}", hypothesis=f"h{i}")]}, model="mock-scout")
        for i in range(1, 6)
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["status"] == "REPLENISHED"
    assert result["added"] == 5 and result["attempts"] == 5
    assert router.call_json.call_count == 5


def test_scout_repair_loop_stops_after_two_zero_added_rounds(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 3
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    bad = _proposal("broken", hypothesis="bad", expr="rank(")
    router.call_json.side_effect = [
        Mock(data={"seeds": [_proposal("seed1", hypothesis="h1"), bad]}, model="mock-scout"),
        Mock(data={"seeds": [bad]}, model="mock-scout"),
        Mock(data={"seeds": [bad]}, model="mock-scout"),
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["status"] == "REPLENISHED"
    assert result["added"] == 1 and result["attempts"] == 3
    assert router.call_json.call_count == 3


def test_theme_enumerates_past_first_hundred_before_fetching_profiles():
    brain = Mock()
    options = [{"id": f"a{i}", "coverage": .2} for i in range(100)] + [
        {"id": "recent", "dateCreated": "2026-10-30"}, {"id": "z"}, {"id": "dead"},
        {"id": "covered", "coverage": .9}]
    brain.get_datasets.side_effect = lambda offset, limit, **kw: {
        "count": len(options), "results": options[offset:offset+limit]}
    brain.get_datafields.side_effect = lambda dataset_id, **kw: {"results": [
        {"dataset": {"id": dataset_id}, "id": "signal", "type": "MATRIX", "alphaCount": 1}]}
    themes = [{"id": "t", "name": "USA/D1 TOP1000", "recommended_datasets": [{"id":"z"}, {"id":"dead"}]}]
    result = refiller._theme_datasets(brain, themes, {("USA", "dead")})
    assert [c.kwargs["offset"] for c in brain.get_datasets.call_args_list] == [0, 50, 100]
    assert [r["dataset_id"] for r in result[:3]] == ["z", "recent", "covered"]
    assert all(c.kwargs["dataset_id"] != "dead" for c in brain.get_datafields.call_args_list)


def test_pyramid_datasets_filters_inactive_regions_before_remote_reads():
    brain = Mock()
    brain.get_datasets.return_value = {"results": [{"id": "fresh_ds", "alphaCount": 1}]}
    brain.get_datafields.return_value = {"results": [
        {"dataset": {"id": "fresh_ds"}, "id": "signal", "type": "MATRIX", "alphaCount": 1},
    ]}
    targets = {
        "active_regions": ["USA"],
        "half_lit": [
            {"region": "CHN", "category": "other", "delay": 1},
            {"region": "DEU", "category": "analyst", "delay": 1},
            {"region": "AMR", "category": "model", "delay": 1},
            {"region": "APAC", "category": "model", "delay": 1},
            {"region": "USA", "category": "model", "delay": 1},
        ],
        "high_multiplier_unlit": [
            {"region": "DEU", "category": "analyst", "delay": 1},
        ],
    }

    output = refiller._pyramid_datasets(brain, targets, set())

    assert output[0]["region"] == "USA"
    assert [call.kwargs["region"] for call in brain.get_datasets.call_args_list] == ["USA"]
    assert [call.kwargs["region"] for call in brain.get_datafields.call_args_list] == ["USA"]


def test_scout_allows_three_scope_hypotheses_and_rejects_duplicates(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 5
    monkeypatch.setattr(
        refiller, "build_research_memory",
        lambda *args, **kwargs: {"dead_datasets_cooldown": [], "promising_to_iterate": [], "lessons": []},
    )
    brain, router = _fake_scout({})
    router.call_json.side_effect = [
        Mock(data={"seeds": [
            _proposal("fresh", hypothesis="h1", expr="rank(signal)"),
            _proposal("fresh", hypothesis="h2", expr="reverse(rank(signal))"),
            _proposal("fresh", hypothesis="h3", expr="reverse(reverse(rank(signal)))"),
            _proposal("fresh", hypothesis="h4", expr="reverse(reverse(reverse(rank(signal))))"),
            _proposal("fresh", hypothesis="h5", expr="rank(signal)"),
        ]}, model="mock-scout"),
        Mock(data={"seeds": []}, model="mock-scout"),
        Mock(data={"seeds": []}, model="mock-scout"),
    ]
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )

    result = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=3000, force=True)

    assert result["added"] == 3 and result["attempts"] == 3
    assert result["reject_reasons"]["scope_cap_reached"] == 1
    assert result["reject_reasons"]["duplicate_expression"] == 1
    assert router.call_json.call_count == 3


def test_refill_failures_use_exponential_backoff_and_success_resets_it(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    store.set_runtime_status("RUNNING", confirm_captcha_resolved=True)
    fixed_now = 1_800_000_000.0
    monkeypatch.setattr(refiller.time, "time", lambda: fixed_now)
    brain, _ = _fake_scout({})
    brain.get_themes.side_effect = OSError("network unavailable")
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=Mock(side_effect=AssertionError("router should not be reached")),
    )

    for streak, delay in enumerate((30, 90, 270, 600), start=1):
        result = instance.maybe_refill(
            plan, tracks, models, total_used=0, automatic_limit=3000, force=True,
        )
        assert result["status"] == "FAILED"
        status = instance.status_snapshot(store, plan)
        assert status["fail_streak"] == streak
        assert status["backoff_remaining_seconds"] == delay

    skipped = instance.skip_reason(plan, total_used=0, automatic_limit=3000)
    assert skipped == {"reason": "failure_backoff", "backoff_remaining_seconds": 600}

    instance._scout = Mock(return_value={
        "status": "REPLENISHED", "backend": "llm_router_gpt", "model": "mock",
        "added": 1, "seed_ids": ["seed"], "rejected": 0, "attempts": 1, "reject_reasons": {},
    })
    assert instance.maybe_refill(
        plan, tracks, models, total_used=0, automatic_limit=3000, force=True,
    )["status"] == "REPLENISHED"
    status = instance.status_snapshot(store, plan)
    assert status["fail_streak"] == 0
    assert status["backoff_remaining_seconds"] == 0


def test_override_legacy_role_and_zero_valid_response(root, setup):
    store, plan, _, models = setup
    plan.commander_refill.backends = ["antigravity_gemini"]
    models.roles.pop("commander_scout")
    brain, router = _fake_scout({"seeds": [_proposal("bad", expr="unknown(signal)")]})
    runner = Mock(side_effect=AssertionError("override should only try GPT"))
    instance = CommanderRefiller(root, store, subprocess_runner=runner, brain_factory=lambda **_: nullcontext(brain),
                                 router_factory=lambda *_, **__: nullcontext(router))
    result = _run(instance, setup, backend_override="llm_router_gpt")
    assert result == {"status": "FAILED", "errors": [{"backend": "llm_router_gpt",
                                                      "reason": "gpt_produced_zero_valid_seeds"}]}
    assert router.call_json.call_args.args[0] == "expand_variants"
    empty_event = store.list_events(event_type="COMMANDER_REFILL_SCOUT_EMPTY")[0]["payload_json"]
    assert empty_event["attempts"] == 3
    assert empty_event["reject_reasons"]["ast_or_op_preflight"] == 3
    assert instance.status_snapshot(store, plan)["last_refill"] == result
    assert instance.status_snapshot(store, plan)["daily_count"] == 0
    assert store.list_events(event_type="COMMANDER_REFILL_FAILED")
    runner.assert_not_called()


def test_refill_records_sanitized_llm_attempts(root, setup):
    store, *_ = setup
    brain, router = _fake_scout({})
    router.call_json.side_effect = LLMError(
        "Non-retryable failure for commander_scout",
        (LLMAttempt("tianxi", "deepseek-flash", "missing_credentials", "Set WQ_TIANXICODE_API_KEY"),),
    )
    instance = CommanderRefiller(
        root,
        store,
        brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )
    result = _run(instance, setup, backend_override="llm_router_gpt")
    expected = (
        "Non-retryable failure for commander_scout: "
        "tianxi/deepseek-flash [missing_credentials] Set WQ_TIANXICODE_API_KEY"
    )
    assert result["errors"][0]["reason"] == expected
    assert store.list_events(event_type="COMMANDER_REFILL_FALLBACK")[0]["payload_json"]["reason"] == expected


def test_worker_refills_then_claims_in_same_cycle(root, setup, monkeypatch):
    store, plan, *_ = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    (root / "config" / "plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    brain, router = _fake_scout({"seeds": [_proposal("fresh")]})
    run_seed = Mock(return_value={"status": "DONE"})
    monkeypatch.setattr("wq_autoforge.engine.worker.ThemeTrackRunner", Mock(return_value=Mock(run_seed=run_seed)))
    worker = AutoforgeWorker(root, store=store, brain_factory=lambda **_: nullcontext(brain),
                             router_factory=lambda *_, **__: nullcontext(router), notifier_factory=lambda _: None)
    assert worker.run_once() == {"status": "DONE"}
    claimed = run_seed.call_args.args[0]
    assert claimed["dataset_id"] == "fresh" and claimed["status"] == "RUNNING"


def test_worker_pauses_immediately_on_scout_captcha(root, setup, monkeypatch):
    store, plan, *_ = setup
    plan.commander_refill.backends = ["llm_router_gpt", "antigravity_gemini"]
    (root / "config" / "plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    brain, router_factory = Mock(), Mock()
    brain.get_themes.side_effect = CaptchaRequiredError()
    worker = AutoforgeWorker(root, store=store, brain_factory=lambda **_: nullcontext(brain),
                             router_factory=router_factory, notifier_factory=lambda _: None)
    subprocess_runner = worker.refiller.subprocess_runner = Mock()
    assert worker.run_once() == {"status": "PAUSED_CAPTCHA"}
    assert store.get_runtime_status() == "PAUSED_CAPTCHA"
    assert store.list_events(event_type="BRAIN_CAPTCHA")
    router_factory.assert_not_called()
    subprocess_runner.assert_not_called()


def test_cli_refill_flags_and_json(monkeypatch, capsys):
    trigger = Mock(return_value={"status": "REPLENISHED", "added": 2})
    monkeypatch.setattr("wq_autoforge.ops.control.ControlService", Mock(return_value=Mock(trigger_refill=trigger)))
    main(["refill-now", "--backend", "llm_router_gpt", "--force"])
    trigger.assert_called_once_with(backend="llm_router_gpt", force=True)
    assert json.loads(capsys.readouterr().out)["added"] == 2


@pytest.mark.parametrize("chosen", ["gpt-6.3-astra", "deepseek-flash", "qwen4-max"])
def test_scout_model_selection_prioritizes_chosen_model_with_fallback(root, setup, chosen):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.scout_model = chosen
    seen_candidates = []
    brain, router = _fake_scout({"seeds": [_proposal("fresh")]})

    def capture_router(effective_models, **_kwargs):
        seen_candidates.append([c.model for c in effective_models.roles["commander_scout"].candidates])
        return nullcontext(router)

    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain), router_factory=capture_router,
    )
    res = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=100, force=True)
    assert res["status"] == "REPLENISHED" and res["added"] == 1
    assert seen_candidates and seen_candidates[0][0] == chosen
    assert set(seen_candidates[0]) == {c.model for c in models.roles["commander_scout"].candidates}


def test_overview_exposes_available_scout_models_and_persists_choice(root):
    from fastapi.testclient import TestClient
    from wq_autoforge.ops.control import ControlService
    from wq_autoforge.web.app import create_app

    svc = ControlService(root, notifier_factory=lambda _: None)
    with TestClient(create_app(root, service=svc)) as client:
        ov = client.get("/api/overview").json()
        avail = [m["model"] for m in ov["commander_refill_status"]["available_scout_models"]]
        assert {"gpt-6.3-astra", "deepseek-flash", "qwen4-max"} <= set(avail)
        current = ov["latest_plan"]["commander_refill"]
        res = client.post("/api/control/plan", json={"commander_refill": {**current, "scout_model": "qwen4-max"}})
        assert res.status_code == 200
        assert res.json()["commander_refill"]["scout_model"] == "qwen4-max"
        ov2 = client.get("/api/overview").json()
        assert ov2["commander_refill_status"]["scout_model"] == "qwen4-max"


def test_scout_sanitizes_null_optional_fields_and_extra_keys(root, setup):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    dirty_seed = {
        "track": "THEME", "region": "usa", "universe": "top1000", "delay": 1,
        "dataset_id": "fresh", "hypothesis": "clean signal",
        "prototype_expressions": ["rank(signal)"],
        "theme_id": None, "pyramid_key": None, "notes": None, "stop_criteria": "Stop if QUICK Sharpe < 1.0",
        "rationale": "low alphaCount blue ocean", "category": "news", "priority": 120,
    }
    brain, router = _fake_scout({"seeds": [dirty_seed]})
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )
    res = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=100, force=True)
    assert res["status"] == "REPLENISHED" and res["added"] == 1
    saved = store.get_idea_seed(res["seed_ids"][0])
    assert saved["track"] == "theme" and saved["region"] == "USA"
    assert saved["theme_id"] == "" and saved["pyramid_key"] == ""
    assert "low alphaCount" in saved["notes"]


def test_scout_excludes_zero_alpha_pyramid_regions(root, setup):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 1
    brain, router = _fake_scout({"seeds": [
        _proposal("chn_ds", track="pyramid") | {"region": "CHN", "universe": "TOP2000U"},
        _proposal("deu_ds", track="pyramid") | {"region": "DEU", "universe": "TOP500"},
        _proposal("usa_ds", track="pyramid") | {"region": "USA", "universe": "TOP3000"},
    ]})
    brain.get_pyramid_alphas.return_value = {"pyramids": [
        {"region": "USA", "category": "model", "delay": 1, "alphaCount": 3},
        {"region": "CHN", "category": "other", "delay": 1, "alphaCount": 0},
        {"region": "DEU", "category": "analyst", "delay": 1, "alphaCount": 0},
    ]}
    brain.get_pyramid_multipliers.return_value = {"pyramids": [
        {"region": "USA", "category": "model", "delay": 1, "multiplier": 1.5},
        {"region": "CHN", "category": "other", "delay": 1, "multiplier": 2.0},
        {"region": "DEU", "category": "analyst", "delay": 1, "multiplier": 1.8},
    ]}
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )
    res = instance.maybe_refill(plan, tracks, models, total_used=0, automatic_limit=100, force=True)
    assert res["status"] == "REPLENISHED" and res["added"] == 1 and res["rejected"] == 2
    saved = store.get_idea_seed(res["seed_ids"][0])
    assert saved["region"] == "USA"


def test_antigravity_conversation_rotates_after_two_days(root, setup, monkeypatch):
    import time
    _mock_agent(monkeypatch)
    store, plan, *_ = setup
    old_id, new_id = str(uuid4()), str(uuid4())
    store.set_runtime_kv("refill_antigravity_conv_id", old_id)
    store.set_runtime_kv("refill_antigravity_conv_created_at", time.time() - 49 * 3600)
    runner = Mock(side_effect=lambda args, **kwargs: (
        _completed(stdout='{"archived":false}') if args[1] == "get-conversation-metadata" else _completed(stderr=new_id)
    ))
    instance = CommanderRefiller(root, store, subprocess_runner=runner, brain_factory=Mock())
    res = _run(instance, setup)
    assert res["status"] == "TRIGGERED" and res["reused"] is False and res["conversation_id"] == new_id
    assert [c.args[0][1] for c in runner.call_args_list] == ["get-conversation-metadata", "new-conversation"]


def test_theme_datasets_respects_brain_50_limit_and_paginates():
    calls = []
    brain = Mock()

    def fake_get_datasets(**kwargs):
        calls.append(kwargs)
        assert kwargs["limit"] <= 50
        if kwargs["offset"] == 0:
            return {"count": 51, "results": [{"id": f"ds_{i}"} for i in range(50)]}
        return {"count": 51, "results": [{"id": "ds_page2", "coverage": .99}]}

    brain.get_datasets.side_effect = fake_get_datasets
    brain.get_datafields.return_value = {"results": [{"id": "f_p2", "type": "MATRIX", "alphaCount": 0}]}
    out = refiller._theme_datasets(brain, [{"id": "t1", "name": "USA/D1 TOP1000 Theme"}], set())
    assert [c["offset"] for c in calls] == [0, 50]
    assert any(row["dataset_id"] == "ds_page2" for row in out)


def test_refiller_field_profiles_sort_tiers_and_include_cov_and_description():
    rows = [
        {"id": "sparse", "type": "MATRIX", "alphaCount": 0, "coverage": 0.05, "description": "sparse"},
        {"id": "blue", "type": "MATRIX", "alphaCount": 1, "coverage": 0.4,
         "description": "blue   ocean\nmeaning"},
        {"id": "mid", "type": "MATRIX", "alphaCount": 0, "coverage": 0.2, "description": "mid"},
    ]
    fields = refiller._fields(rows)
    assert [row["id"] for row in fields] == ["blue", "mid", "sparse"]
    assert fields[0]["cov"] == 0.4 and fields[0]["desc"] == "blue ocean meaning"


def test_scout_field_meta_preflight_repairs_unwrapped_vector(root, setup, monkeypatch):
    store, plan, tracks, models = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    plan.commander_refill.target_seeds_per_refill = 1
    brain, router = _fake_scout({"seeds": [
        _proposal("fresh", expr="rank(vector_field)"),
        _proposal("fresh", expr="rank(vec_avg(vector_field))"),
    ]})
    brain.get_operators.return_value = [
        {"name": "rank", "scope": ["REGULAR"], "level": "ALL", "definition": "rank(x)"},
        {"name": "vec_avg", "scope": ["REGULAR"], "level": "ALL", "definition": "vec_avg(x)"},
    ]

    def theme_with_meta(_brain, _themes, _dead, field_meta_by_scope, **kwargs):
        field_meta_by_scope[("USA", "TOP1000", 1, "fresh")] = {
            "vector_field": {"id": "vector_field", "type": "VECTOR", "dataset": {"id": "fresh"}},
        }
        return [{"region": "USA", "universe": "TOP1000", "delay": 1, "dataset_id": "fresh",
                 "theme_ids": ["th"], "fields": [{"id": "vector_field"}]}]

    monkeypatch.setattr(refiller, "_theme_datasets", theme_with_meta)
    monkeypatch.setattr(refiller, "_pyramid_datasets", lambda *_args: [])
    instance = CommanderRefiller(
        root, store, brain_factory=lambda **_: nullcontext(brain),
        router_factory=lambda *_, **__: nullcontext(router),
    )
    result = _run(instance, setup)
    assert result["status"] == "REPLENISHED" and result["added"] == 1 and result["rejected"] == 0
    saved = store.get_idea_seed(result["seed_ids"][0])
    assert saved["prototype_expressions_json"] == ["rank(vec_avg(vector_field))"]


def test_refill_logs_brain_http_status_code(root, setup):
    store, plan, *_ = setup
    plan.commander_refill.backends = ["llm_router_gpt"]
    brain = Mock()
    brain.get_themes.side_effect = BrainHTTPError("GET", 400, None)
    instance = CommanderRefiller(root, store, brain_factory=lambda **_: nullcontext(brain))
    res = _run(instance, setup, force=True)
    assert res == {"status": "FAILED", "errors": [{"backend": "llm_router_gpt", "reason": "BrainHTTPError:400"}]}
