"""Feishu interactive cards; credentials stay out of diagnostics."""

import base64
import hashlib
import hmac
import time
from typing import Literal
from urllib.parse import urlsplit

import httpx

Color = Literal["green", "red", "blue", "orange"]


class FeishuError(RuntimeError):
    pass


class FeishuNotifier:
    def __init__(self, webhook_url: str, secret: str = "", enabled: bool = True):
        self._url = webhook_url
        self._secret = secret
        self.enabled = enabled

    def build_card(self, title: str, markdown: str, color: Color = "blue") -> dict:
        if color not in {"green", "red", "blue", "orange"}:
            raise ValueError("Unsupported Feishu header color")
        payload = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "markdown", "content": markdown}],
            },
        }
        if self._secret:
            timestamp = str(int(time.time()))
            key = f"{timestamp}\n{self._secret}".encode("utf-8")
            signature = base64.b64encode(hmac.digest(key, b"", hashlib.sha256)).decode("ascii")
            payload.update(timestamp=timestamp, sign=signature)
        return payload

    def send_card(self, title: str, markdown: str, color: Color = "blue") -> bool:
        if not self.enabled:
            return False
        try:
            url = urlsplit(self._url)
            valid = url.scheme == "https" and url.hostname and not (
                url.username or url.password or url.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise FeishuError("Configure a valid HTTPS Feishu webhook")
        try:
            response = httpx.post(self._url, json=self.build_card(title, markdown, color), timeout=10)
        except httpx.HTTPError as exc:
            raise FeishuError(f"Feishu request failed ({type(exc).__name__})") from None
        if not response.is_success:
            raise FeishuError(f"Feishu returned HTTP {response.status_code}")
        try:
            result = response.json()
        except ValueError:
            raise FeishuError("Feishu response was not JSON") from None
        if not isinstance(result, dict):
            raise FeishuError("Feishu response was not an object")
        code = result.get("code", result.get("StatusCode"))
        if type(code) is not int or code != 0:
            raise FeishuError(f"Feishu rejected the card (code {code if type(code) is int else 'unknown'})")
        return True
