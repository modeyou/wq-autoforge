"""Stateless JSON calls with ordered, observable model fallback."""

import json
import logging
import os
import re
from _thread import LockType
from collections.abc import Callable
from dataclasses import asdict, dataclass
from threading import Lock
from time import monotonic, sleep as _default_sleep

import httpx

from wq_autoforge.config import ModelsConfig

_RETRYABLE = {429, 500, 502, 503, 504}
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMAttempt:
    provider: str
    model: str
    status: str
    detail: str


class LLMError(RuntimeError):
    def __init__(self, message: str, attempts: tuple[LLMAttempt, ...] = ()):
        self.attempts = attempts
        detail = "; ".join(f"{a.provider}/{a.model} [{a.status}] {a.detail}" for a in attempts)
        super().__init__(f"{message}: {detail}" if detail else message)


class _Failure(Exception):
    def __init__(self, status: str, detail: str, *, retryable: bool):
        self.status, self.detail, self.retryable = status, detail, retryable


@dataclass(frozen=True)
class LLMJsonResult:
    data: dict | list
    raw_text: str
    model: str
    provider: str
    fallbacks_used: int
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int


def _reject_nonfinite(value: str):
    raise ValueError(f"Nonfinite JSON number: {value}")


def _parse_json(text: str) -> dict | list:
    fence = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", text.strip(), re.IGNORECASE)
    value = json.loads(fence[1] if fence else text, parse_constant=_reject_nonfinite)
    if not isinstance(value, (dict, list)):
        raise ValueError("Expected a JSON object or array")
    return value


def _response_text(payload: dict, wire_api: str) -> str:
    if wire_api == "chat_completions":
        text = payload["choices"][0]["message"]["content"]
        if isinstance(text, str) and text.strip():
            return text
    else:
        text = payload.get("output_text")
        if isinstance(text, str) and text.strip():
            return text
        parts = [
            part["text"]
            for item in payload.get("output", [])
            if item.get("type") == "message"
            for part in item.get("content", [])
            if part.get("type") == "output_text"
        ]
        if parts and "".join(parts).strip():
            return "".join(parts)
    raise ValueError("Response does not contain assistant text")


def _usage(payload: dict, wire_api: str) -> tuple[int | None, int | None]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, None
    keys = ("input_tokens", "output_tokens") if wire_api == "responses" else (
        "prompt_tokens", "completion_tokens"
    )
    a, b = (usage.get(key) for key in keys)
    return (a if type(a) is int and a >= 0 else None, b if type(b) is int and b >= 0 else None)


class LLMRouter:
    def __init__(
        self, config: ModelsConfig, *, client: httpx.Client | None = None,
        on_fallback: Callable[[dict], None] | None = None,
        sleep_fn: Callable[[float], None] = _default_sleep,
        circuit_state: dict[tuple[str, str], float] | None = None,
        circuit_lock: LockType | None = None,
        circuit_cooldown_seconds: float = 300.0,
    ):
        self.config = config
        self._owns_client = client is None
        self._client = httpx.Client(trust_env=False) if client is None else client
        self._on_fallback = on_fallback
        self._sleep = sleep_fn
        self._circuit = {} if circuit_state is None else circuit_state
        self._circuit_lock = Lock() if circuit_lock is None else circuit_lock
        self._circuit_cooldown = max(0.0, float(circuit_cooldown_seconds))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._owns_client:
            self._client.close()

    def _request(self, provider_name: str, method: str, endpoint: str, payload=None) -> dict:
        provider = self.config.providers[provider_name]
        key = os.getenv(provider.api_key_env) or provider.default_api_key
        if not key:
            raise _Failure("missing_credentials", f"Set {provider.api_key_env}", retryable=False)
        url = str(provider.base_url).rstrip("/") + endpoint
        kwargs = {"json": payload} if payload is not None else {}
        try:
            response = self._client.request(
                method, url, timeout=provider.timeout_seconds, follow_redirects=False,
                headers={"Authorization": f"Bearer {key}"}, **kwargs,
            )
        except httpx.TransportError as exc:
            raise _Failure(type(exc).__name__, "Transport failure", retryable=True) from None
        if not response.is_success:
            status = response.status_code
            raise _Failure(str(status), f"HTTP {status}", retryable=status in _RETRYABLE)
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Expected response envelope")
            return data
        except ValueError:
            raise _Failure("malformed_envelope", "Invalid JSON response envelope", retryable=True) from None

    def list_models(self, provider_name: str) -> set[str]:
        try:
            data = self._request(provider_name, "GET", "/models")
            rows = data.get("data")
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows
            ):
                raise _Failure("malformed_envelope", "Invalid model list", retryable=False)
            return {row["id"] for row in rows}
        except _Failure as exc:
            raise LLMError("Could not verify model list", (
                LLMAttempt(provider_name, "/models", exc.status, exc.detail),
            )) from None

    def _generate(self, candidate, system_prompt, user_prompt, repair=False):
        wire = self.config.providers[candidate.provider].wire_api
        if repair:
            system_prompt += (
                "\nThe previous response was invalid JSON. Try again. Return one valid JSON "
                "object or array only, with no prose or Markdown."
            )
        payload = {"model": candidate.model}
        if wire == "responses":
            endpoint = "/responses"
            payload.update(instructions=system_prompt, input=user_prompt)
            if candidate.reasoning_effort:
                payload["reasoning"] = {"effort": candidate.reasoning_effort}
        else:
            endpoint = "/chat/completions"
            payload["messages"] = [
                {"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}
            ]
            if candidate.reasoning_effort:
                payload["reasoning_effort"] = candidate.reasoning_effort
        response = self._request(candidate.provider, "POST", endpoint, payload)
        try:
            text = _response_text(response, wire)
            return _parse_json(text), text, _usage(response, wire)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise _Failure("malformed_json", type(exc).__name__, retryable=True) from None

    def call_json(self, role: str, system_prompt: str, user_prompt: str) -> LLMJsonResult:
        if role not in self.config.roles:
            raise LLMError(f"Unknown LLM role: {role!r}")
        started = monotonic()
        attempts = []
        role_cfg = self.config.roles[role]
        candidates = role_cfg.candidates
        max_tries = role_cfg.max_retries_per_model
        base_backoff = role_cfg.retry_backoff_seconds
        for index, candidate in enumerate(candidates):
            key = (candidate.provider, candidate.model)
            now = monotonic()
            with self._circuit_lock:
                open_until = self._circuit.get(key, 0.0)
            if self._circuit_cooldown > 0 and open_until > now and index + 1 < len(candidates):
                attempts.append(LLMAttempt(candidate.provider, candidate.model, "circuit_open", "Recent upstream failure"))
                continue
            last_exc: _Failure | None = None
            for try_idx in range(max_tries):
                try:
                    try:
                        data, raw, usage = self._generate(candidate, system_prompt, user_prompt)
                    except _Failure as exc:
                        if exc.status not in {"malformed_json", "malformed_envelope"}:
                            raise
                        try:
                            data, raw, usage = self._generate(candidate, system_prompt, user_prompt, repair=True)
                        except _Failure as repair_error:
                            raise _Failure(
                                repair_error.status, f"{exc.detail}; JSON repair: {repair_error.detail}",
                                retryable=repair_error.retryable,
                            ) from None
                except _Failure as exc:
                    last_exc = exc
                    attempt = LLMAttempt(candidate.provider, candidate.model, exc.status, exc.detail)
                    attempts.append(attempt)
                    if not exc.retryable:
                        raise LLMError(f"Non-retryable failure for {role}", tuple(attempts)) from None
                    # Retry transient transport/HTTP failures on the same model before falling back
                    if exc.status not in {"malformed_json", "malformed_envelope"} and try_idx + 1 < max_tries:
                        delay = base_backoff * (2 ** try_idx)
                        _LOG.warning(
                            "LLM retry %d/%d for %s on %s/%s [%s] after %.1fs",
                            try_idx + 1, max_tries, role, candidate.provider, candidate.model, exc.status, delay,
                        )
                        if delay > 0:
                            self._sleep(delay)
                        continue
                    break
                with self._circuit_lock:
                    self._circuit.pop(key, None)
                return LLMJsonResult(
                    data, raw, candidate.model, candidate.provider, index, *usage,
                    round((monotonic() - started) * 1000),
                )
            if last_exc is not None and self._circuit_cooldown > 0 and last_exc.status not in {"malformed_json", "malformed_envelope"}:
                with self._circuit_lock:
                    self._circuit[key] = monotonic() + self._circuit_cooldown
            if last_exc is not None and index + 1 < len(candidates):
                next_model = candidates[index + 1]
                event = {
                    "role": role, **asdict(attempts[-1]),
                    "next_model": next_model.model, "next_provider": next_model.provider,
                }
                _LOG.warning(
                    "LLM fallback for %s: %s/%s [%s] -> %s/%s", role, candidate.provider,
                    candidate.model, last_exc.status, next_model.provider, next_model.model,
                )
                if self._on_fallback is not None:
                    self._on_fallback(event)
        raise LLMError(f"All candidates failed for {role}", tuple(attempts))
