import json
from threading import Lock

import httpx
import pytest

from wq_autoforge.config import load_models_config
from wq_autoforge.llm.router import LLMError, LLMRouter


@pytest.fixture(autouse=True)
def _project_tianxi_key(monkeypatch):
    monkeypatch.setenv("WQ_TIANXICODE_API_KEY", "test-placeholder")


def _answer(text='{"ok":true}'):
    return httpx.Response(200, json={
        "output": [{"type": "reasoning"}, {"type": "message", "content": [
            {"type": "output_text", "text": text},
        ]}],
        "usage": {"input_tokens": 10, "output_tokens": 4},
    })


@pytest.mark.parametrize("failures", [1, 2])
def test_http_fallback_uses_configured_order_and_reports_actual_model(failures):
    requests, events, sleeps = [], [], []
    chain = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "deepseek-flash", "qwen4-max"]
    expected_models = chain[:failures + 1]
    expected_calls = [m for m in chain[:failures] for _ in range(3)] + [expected_models[-1]]

    def handler(request):
        body = json.loads(request.content)
        assert request.url.path == "/v1/responses"
        assert body["reasoning"] == {"effort": "medium"}
        requests.append(body["model"])
        return httpx.Response(502) if len(requests) <= failures * 3 else _answer()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = LLMRouter(
            load_models_config(), client=client, on_fallback=events.append, sleep_fn=sleeps.append,
        ).call_json("expand_variants", "system", "user")
    assert requests == expected_calls
    assert sleeps == [1.0, 2.0] * failures
    assert [event["status"] for event in events] == ["502"] * failures
    assert [event["next_model"] for event in events] == expected_models[1:]
    assert result.data == {"ok": True} and result.model == expected_models[-1]
    assert result.fallbacks_used == failures
    assert (result.input_tokens, result.output_tokens) == (10, 4)


def test_transient_failure_retries_same_model_before_falling_back():
    requests, events, sleeps = [], [], []

    def handler(request):
        requests.append(json.loads(request.content)["model"])
        return httpx.Response(502) if len(requests) <= 2 else _answer()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = LLMRouter(
            load_models_config(), client=client, on_fallback=events.append, sleep_fn=sleeps.append,
        ).call_json("expand_variants", "system", "user")
    assert requests == ["gpt-6.3-astra", "gpt-6.3-astra", "gpt-6.3-astra"]
    assert sleeps == [1.0, 2.0]
    assert events == []
    assert result.model == "gpt-6.3-astra" and result.fallbacks_used == 0


@pytest.mark.parametrize("repair_succeeds", [False, True])
def test_malformed_json_gets_one_repair_attempt(repair_succeeds):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1 or (len(requests) == 2 and not repair_succeeds):
            return _answer('{"broken"')
        return _answer()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = LLMRouter(load_models_config(), client=client, sleep_fn=lambda _: None).call_json(
            "describe_and_summarize", "system", "user",
        )
    first = "gpt-6.3-astra"
    assert [item["model"] for item in requests] == ([first, first] if repair_succeeds else
                                                    [first, first, "gpt-6.2-astra"])
    assert "previous response was invalid JSON" in requests[1]["instructions"]
    assert result.fallbacks_used == (0 if repair_succeeds else 1)


def test_describe_and_summarize_full_fallback_order():
    requests, events = [], []

    def handler(request):
        model = json.loads(request.content)["model"]
        requests.append(model)
        return _answer() if model == "deepseek-flash" else httpx.Response(502)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = LLMRouter(
            load_models_config(), client=client, on_fallback=events.append, sleep_fn=lambda _: None,
        ).call_json("describe_and_summarize", "system", "user")
    assert [e["model"] for e in events] == ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "qwen4-max"]
    assert [e["next_model"] for e in events] == ["gpt-6.2-astra", "gpt-6.2-sol", "qwen4-max", "deepseek-flash"]
    assert result.model == "deepseek-flash" and result.fallbacks_used == 4


def test_all_model_failures_report_http_timeout_and_connection_errors():
    def handler(request):
        model = json.loads(request.content)["model"]
        if model in {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"}:
            return httpx.Response(429)
        if model == "deepseek-flash":
            raise httpx.ReadTimeout("untrusted diagnostic", request=request)
        raise httpx.ConnectError("untrusted diagnostic", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMError) as err:
            LLMRouter(load_models_config(), client=client, sleep_fn=lambda _: None).call_json(
                "repair_candidate", "system", "user",
            )
    assert [attempt.status for attempt in err.value.attempts] == (
        ["429"] * 9 + ["ReadTimeout"] * 3 + ["ConnectError"] * 3
    )
    assert "untrusted diagnostic" not in str(err.value)


def test_chat_completions_reads_chat_content_and_usage(monkeypatch):
    cfg = load_models_config()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-placeholder")
    cfg.roles["repair_candidate"].candidates[0].provider = "deepseek"

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["messages"] == [
            {"role": "system", "content": "instructions"}, {"role": "user", "content": "request"},
        ]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ideas":[]}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = LLMRouter(cfg, client=client).call_json("repair_candidate", "instructions", "request")
    assert result.provider == "deepseek" and result.data == {"ideas": []}
    assert (result.input_tokens, result.output_tokens) == (4, 3)


def test_non_retryable_auth_failure_halts_with_sanitized_diagnostics():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(401, text="remote confidential message")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMError, match="Non-retryable") as err:
            LLMRouter(load_models_config(), client=client).call_json("expand_variants", "system", "user")
    assert len(requests) == 1
    assert err.value.attempts[0].status == "401"
    assert "confidential" not in str(err.value)


def test_circuit_breaker_skips_recently_failed_model_across_calls():
    requests = []
    shared_circuit = {}

    def handler(request):
        model = json.loads(request.content)["model"]
        requests.append(model)
        return httpx.Response(502) if model == "gpt-6.3-astra" else _answer()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        r1 = LLMRouter(
            load_models_config(), client=client, sleep_fn=lambda _: None,
            circuit_state=shared_circuit, circuit_cooldown_seconds=300.0,
        ).call_json("expand_variants", "system", "user")
        r2 = LLMRouter(
            load_models_config(), client=client, sleep_fn=lambda _: None,
            circuit_state=shared_circuit, circuit_cooldown_seconds=300.0,
        ).call_json("expand_variants", "system", "user")
    assert r1.model == "gpt-6.2-astra" and r2.model == "gpt-6.2-astra"
    # First call retries gpt-6.3-astra 3 times then falls back; second call skips it immediately.
    assert requests == ["gpt-6.3-astra", "gpt-6.3-astra", "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-astra"]


def test_router_uses_supplied_shared_circuit_lock():
    shared_lock = Lock()
    first = LLMRouter(load_models_config(), circuit_lock=shared_lock)
    second = LLMRouter(load_models_config(), circuit_lock=shared_lock)
    try:
        assert first._circuit_lock is shared_lock
        assert second._circuit_lock is shared_lock
    finally:
        first.close()
        second.close()
