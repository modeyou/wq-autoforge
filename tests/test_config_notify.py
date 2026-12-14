import base64
import hashlib
import hmac
import json

import httpx
import pytest
from pydantic import ValidationError

from wq_autoforge.config import load_models_config, load_notify_config, load_tracks_config
from wq_autoforge.notify import feishu
from wq_autoforge.notify.feishu import FeishuError, FeishuNotifier


def test_tracks_are_reloaded_and_cannot_enable_automatic_submission(tmp_path):
    path = tmp_path / "tracks.json"
    config = load_tracks_config().model_dump(mode="json")
    path.write_text(json.dumps(config), encoding="utf-8")
    assert load_tracks_config(path).daily_sim_limit == 6000
    config["daily_sim_limit"] = 3900
    path.write_text(json.dumps(config), encoding="utf-8")
    assert load_tracks_config(path).daily_sim_limit == 3900
    config["never_auto_submit"] = False
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValidationError, match="never_auto_submit"):
        load_tracks_config(path)


def test_missing_notification_config_is_disabled(tmp_path):
    assert not load_notify_config(tmp_path / "notify.json").enabled


def test_research_roles_use_tiered_reasoning_effort():
    models = load_models_config()
    for role, effort in {"commander_scout": "high", "expand_variants": "medium",
                         "repair_candidate": "high", "describe_and_summarize": "low"}.items():
        assert {candidate.reasoning_effort for candidate in models.roles[role].candidates} == {effort}


def test_feishu_disabled_keeps_network_idle_and_enabled_signs(monkeypatch):
    calls = []
    secret = "test-only"

    def post(url, *, json, timeout):
        calls.append(json)
        return httpx.Response(200, json={"code": 0})

    monkeypatch.setattr(feishu.time, "time", lambda: 42)
    monkeypatch.setattr(feishu.httpx, "post", post)
    assert not FeishuNotifier("", enabled=False).send_card("Title", "Body")
    assert calls == []
    assert FeishuNotifier("https://example.invalid", secret).send_card("Title", "**Body**", "green")
    payload, = calls
    expected = base64.b64encode(hmac.new(f"42\n{secret}".encode(), b"", hashlib.sha256).digest()).decode()
    assert payload["timestamp"] == "42" and payload["sign"] == expected
    assert payload["msg_type"] == "interactive" and payload["card"]["header"]["template"] == "green"


def test_feishu_application_error_is_not_reported_as_success(monkeypatch):
    monkeypatch.setattr(feishu.httpx, "post", lambda *_a, **_k: httpx.Response(
        200, json={"code": 19021, "msg": "confidential URL"},
    ))
    with pytest.raises(FeishuError, match="19021") as exc:
        FeishuNotifier("https://example.invalid").send_card("Title", "Body")
    assert "confidential" not in str(exc.value)
