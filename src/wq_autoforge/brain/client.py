"""Synchronous WorldQuant BRAIN REST client with bounded read retries."""

from __future__ import annotations

from concurrent.futures import as_completed, ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import ssl
from threading import BoundedSemaphore, Lock, RLock
import time
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import keyring
import requests

from ..cache import TTLCache
from ..filelock import atomic_write_json, file_lock
from ..gates.correlation import ProdCorrRateLimiter
from ._cookie_cache import decode_cookies, encode_cookies

BRAIN_BASE_URL = "https://api.worldquantbrain.com"
SESSION_TTL_SECONDS = 3 * 60 * 60
RETRYABLE = {429, 500, 502, 503, 504}
_CHALLENGE = re.compile(r"\b(?:persona|biometrics?|captcha|inquir(?:y|ies))\b", re.I)
_CHALLENGE_KEYS = {"challenge", "error", "errors", "code", "type", "detail", "status", "message"}
_AUTH_LOCKS: dict[Path, RLock] = {}
_AUTH_LOCKS_GUARD = Lock()
_METADATA_LOCK_STRIPES = tuple(Lock() for _ in range(64))
_METADATA_CACHE = TTLCache()
_CACHE_MISS = object()
_READ_METHODS = frozenset({"GET", "OPTIONS"})
_READ_SEMAPHORE = BoundedSemaphore(4)
_READ_BACKOFF_UNTIL = 0.0
_READ_BACKOFF_LOCK = Lock()


def reset_read_coordination() -> None:
    """Reset shared read throttling state between isolated test cases."""
    global _READ_BACKOFF_UNTIL
    with _READ_BACKOFF_LOCK:
        _READ_BACKOFF_UNTIL = 0.0


def _process_auth_lock(cache_path: Path) -> RLock:
    key = cache_path.resolve()
    with _AUTH_LOCKS_GUARD:
        return _AUTH_LOCKS.setdefault(key, RLock())


def _metadata_lock(key: tuple) -> Lock:
    return _METADATA_LOCK_STRIPES[hash(key) % len(_METADATA_LOCK_STRIPES)]


class BrainError(RuntimeError):
    """Sanitized BRAIN client error."""


class _BrainTransportError(BrainError):
    """Retryable transport-layer failure for idempotent requests."""


class BrainHTTPError(BrainError):
    def __init__(self, method: str, status_code: int, retry_after: float | None, *,
                 daily_sim_limit_reached: bool = False):
        self.method = method
        self.status_code = status_code
        self.retry_after = retry_after
        self.daily_sim_limit_reached = daily_sim_limit_reached
        super().__init__(f"BRAIN {method} returned HTTP {status_code}")


def _daily_sim_rejection(value) -> bool:
    """Only classify explicit day-limit evidence; never retain the response body."""
    if isinstance(value, dict):
        return any(_daily_sim_rejection(v) for k, v in value.items() if k.casefold() in _CHALLENGE_KEYS)
    if isinstance(value, list):
        return any(_daily_sim_rejection(v) for v in value)
    if not isinstance(value, str):
        return False
    words = set(re.findall(r"[a-z]+", value.casefold()))
    return bool(words & {"day", "daily", "today"}
                and words & {"limit", "quota", "cap"}
                and words & {"exceeded", "reached", "exhausted", "depleted"}
                and not words & {"concurrent", "concurrency", "rate", "not"})


class CaptchaRequiredError(BrainError):
    def __init__(self):
        super().__init__("BRAIN requires manual CAPTCHA or biometric verification")


class CaptchaReadGuard:
    def __init__(self, store, brain):
        self.store = store
        self.brain = brain

    def __getattr__(self, name):
        method = getattr(self.brain, name)

        def guarded(*args, **kwargs):
            if self.store.get_runtime_status() == "PAUSED_CAPTCHA":
                raise CaptchaRequiredError()
            return method(*args, **kwargs)

        return guarded


class _WindowsTLSAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, *, pool_connections: int = 4, pool_maxsize: int = 4):
        self._context = ssl.create_default_context()
        self._context.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        super().__init__(pool_connections=pool_connections, pool_maxsize=pool_maxsize)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self._context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy, **kwargs):
        kwargs["ssl_context"] = self._context
        return super().proxy_manager_for(proxy, **kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, pool = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True:
            pool["ssl_context"] = self._context
        return host, pool


def _credentials() -> tuple[str, str]:
    email, password = os.environ.get("BRAIN_EMAIL"), os.environ.get("BRAIN_PASSWORD")
    if email or password:
        if not email or not password:
            raise BrainError("Set both BRAIN_EMAIL and BRAIN_PASSWORD")
        return email, password
    try:
        email = keyring.get_password("wqb-mcp", "email")
        password = keyring.get_password("wqb-mcp", "password")
    except keyring.errors.KeyringError:
        raise BrainError("BRAIN credentials are unavailable in Windows Credential Locker") from None
    if not email or not password:
        raise BrainError("Missing BRAIN credentials: set the environment pair or use Windows Credential Locker (wqb-mcp)")
    return email, password


def _challenge_payload(value) -> bool:
    if isinstance(value, str):
        return bool(_CHALLENGE.search(value.replace("_", " ")))
    if isinstance(value, list):
        return any(_challenge_payload(item) for item in value)
    if isinstance(value, dict):
        return any(
            (bool(val) and bool(_CHALLENGE.search(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key).replace("_", " "))))
            or (key.casefold() in _CHALLENGE_KEYS and _challenge_payload(val))
            for key, val in value.items()
        )
    return False


def _has_challenge(response: requests.Response) -> bool:
    if any(_CHALLENGE.search(response.headers.get(key, "")) for key in ("WWW-Authenticate", "Location")):
        return True
    if not response.content:
        return False
    try:
        body = response.json()
    except ValueError:
        return bool(response.status_code in {401, 403, 429, 503} and _CHALLENGE.search(response.text))
    return isinstance(body, dict) and _challenge_payload(body)


def _retry_after(response: requests.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        delay = float(header)
    except ValueError:
        try:
            at = parsedate_to_datetime(header)
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            delay = (at - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(delay, 0.0) if math.isfinite(delay) else None


def _segment(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("Expected an identifier, not a path")
    return quote(value, safe="")


def _mode_field(options: dict, mode: str) -> str | None:
    """Return the payload level that advertises simulationMode for this value."""
    post = options.get("actions", {}).get("POST", {})
    for level, fields in (("top", post), ("settings", post.get("settings", {}).get("children", {}))):
        spec = fields.get("simulationMode", {})
        choices = spec.get("choices") or []
        if isinstance(choices, list) and any(
            (choice.get("value") if isinstance(choice, dict) else choice) == mode
            for choice in choices
        ):
            return level
    return None


def supports_simulation_mode(options: dict, mode: str = "QUICK") -> bool:
    return _mode_field(options, mode) is not None


class BrainClient:
    def __init__(self, data_dir: Path = Path("data"), *, base_url: str = BRAIN_BASE_URL,
                 session: requests.Session | None = None, timeout: float = 30,
                 max_get_retries: int = 4, result_workers: int = 4,
                 metadata_cache: TTLCache | bool = True, metadata_ttl_seconds: float = 1800.0):
        data_dir = Path(data_dir)
        if not 0 <= max_get_retries <= 4:
            raise ValueError("max_get_retries must be in [0, 4]")
        if type(result_workers) is not int or not 1 <= result_workers <= 4:
            raise ValueError("result_workers must be in [1, 4]")
        if type(metadata_ttl_seconds) not in (int, float) or not math.isfinite(metadata_ttl_seconds) \
                or metadata_ttl_seconds <= 0:
            raise ValueError("metadata_ttl_seconds must be positive and finite")
        self.base_url = base_url.rstrip("/")
        self.session = session if session is not None else requests.Session()
        if session is None and os.name == "nt" and hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            pool_size = max(4, result_workers)
            self.session.mount("https://", _WindowsTLSAdapter(
                pool_connections=pool_size, pool_maxsize=pool_size,
            ))
        elif session is None:
            pool_size = max(4, result_workers)
            adapter = requests.adapters.HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
            self.session.mount("http://", adapter)
            self.session.mount("https://", adapter)
        self.timeout = timeout
        self.max_get_retries = max_get_retries
        self.result_workers = result_workers
        self.metadata_ttl_seconds = float(metadata_ttl_seconds)
        if metadata_cache is True:
            self._metadata_cache = _METADATA_CACHE
        elif metadata_cache is False:
            self._metadata_cache = None
        elif isinstance(metadata_cache, TTLCache):
            self._metadata_cache = metadata_cache
        else:
            raise TypeError("metadata_cache must be a bool or TTLCache")
        self._cache_path = data_dir / ".brain_session.json"
        self._lock_path = data_dir / ".brain_session.lock"
        self._prod_corr = ProdCorrRateLimiter(data_dir / ".prod_corr.lock", data_dir / ".prod_corr.json")
        self._expires = 0.0
        self._generation: str | None = None
        self._captcha = False
        self._auth_lock = _process_auth_lock(self._cache_path)
        self._self_id: str | None = None

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> BrainClient:
        return self

    def __exit__(self, *_):
        self.close()

    def _send(self, method: str, path: str, **kwargs) -> requests.Response:
        url = urljoin(self.base_url + "/", path)
        if urlsplit(url)[:2] != urlsplit(self.base_url)[:2]:
            raise BrainError("Refusing off-origin BRAIN request")
        try:
            response = self.session.request(method, url, allow_redirects=False, timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            raise _BrainTransportError(f"BRAIN {method} transport failed ({type(exc).__name__})") from None
        if _has_challenge(response):
            self._captcha = True
            raise CaptchaRequiredError()
        return response

    def _read_cache(self) -> dict | None:
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, OSError):
            raise BrainError("BRAIN session cache is unreadable; use an explicit forced authentication") from None
        if not isinstance(data, dict):
            raise BrainError("BRAIN session cache has invalid structure")
        return data

    def _audience(self) -> str:
        email = os.environ.get("BRAIN_EMAIL")
        origin = self.base_url + "\n" + (email.casefold() if email else "")
        return hashlib.sha256(origin.encode("utf-8")).hexdigest()

    def _auth(self, force: bool = False) -> bool:
        """Return True when an existing session was reused."""
        with self._auth_lock:
            return self._auth_locked(force)

    def _auth_locked(self, force: bool) -> bool:
        if self._captcha and not force:
            raise CaptchaRequiredError()
        if not force and self._expires > time.time():
            return True
        with file_lock(self._lock_path, timeout=self.timeout + 5):
            cached = None if force else self._read_cache()
            if cached is not None and cached.get("audience") == self._audience():
                expires = cached.get("expires_at")
                if not isinstance(expires, (int, float)) or not math.isfinite(expires):
                    raise BrainError("BRAIN session cache has invalid expiration")
                if expires > time.time():
                    generation = cached.get("generation")
                    if not isinstance(generation, str):
                        raise BrainError("BRAIN session cache has invalid generation")
                    try:
                        cookies = decode_cookies(cached["cookies"])
                        jar = requests.cookies.RequestsCookieJar()
                        for cookie in cookies:
                            jar.set(**cookie)
                        if not jar:
                            raise ValueError("empty cookie jar")
                    except (KeyError, TypeError, ValueError, OSError):
                        raise BrainError("BRAIN session cookies are unreadable; use an explicit forced authentication") from None
                    self.session.cookies.clear()
                    self.session.cookies.update(jar)
                    self._expires, self._generation = expires, generation
                    return True

            self.session.cookies.clear()
            self._expires, self._generation = 0.0, None
            response = self._send("POST", "/authentication", auth=_credentials())
            self._ensure_success("POST", response)
            rows = [
                {key: getattr(cookie, key) for key in ("name", "value", "domain", "path", "secure", "expires")}
                for cookie in self.session.cookies if not cookie.is_expired()
            ]
            if not rows:
                raise BrainError("BRAIN authentication succeeded without a session cookie")
            issued = time.time()
            expires = min(issued + SESSION_TTL_SECONDS, *(row["expires"] or math.inf for row in rows))
            generation = uuid4().hex
            atomic_write_json(self._cache_path, {
                "audience": self._audience(), "generation": generation, "expires_at": expires,
                "cookies": encode_cookies(rows),
            })
            self._expires, self._generation = expires, generation
            self._captcha = False
            return False

    def authenticate(self, force: bool = False) -> dict:
        return {"status": "authenticated", "reused": self._auth(force)}

    def _invalidate(self) -> None:
        with self._auth_lock:
            self._invalidate_locked()

    def _invalidate_locked(self) -> None:
        generation = self._generation
        self._expires, self._generation = 0.0, None
        self.session.cookies.clear()
        with file_lock(self._lock_path, timeout=self.timeout + 5):
            cached = self._read_cache()
            if cached is not None and cached.get("generation") == generation:
                self._cache_path.unlink()

    @staticmethod
    def _ensure_success(method: str, response: requests.Response) -> None:
        if not 200 <= response.status_code < 300:
            raise BrainHTTPError(method, response.status_code, _retry_after(response))

    @staticmethod
    def _wait_for_read_backoff() -> None:
        with _READ_BACKOFF_LOCK:
            remaining = _READ_BACKOFF_UNTIL - time.monotonic()
        if remaining > 0:
            time.sleep(min(30.0, remaining))

    @staticmethod
    def _extend_read_backoff(wait: float) -> None:
        global _READ_BACKOFF_UNTIL
        until = time.monotonic() + wait
        with _READ_BACKOFF_LOCK:
            _READ_BACKOFF_UNTIL = max(_READ_BACKOFF_UNTIL, until)

    def _request(self, method: str, path: str, *, retry: bool = True, pending_json: bool = False,
                 **kwargs) -> requests.Response:
        self._auth()
        read_request = method in _READ_METHODS
        renewed = False
        retries = 0
        while True:
            try:
                if read_request:
                    self._wait_for_read_backoff()
                    with _READ_SEMAPHORE:
                        response = self._send(method, path, **kwargs)
                else:
                    response = self._send(method, path, **kwargs)
            except _BrainTransportError:
                if retry and read_request and retries < self.max_get_retries:
                    time.sleep(2 ** retries)
                    retries += 1
                    continue
                raise
            if response.status_code == 401:
                self._invalidate()
                if retry and read_request and not renewed:
                    self._auth()
                    renewed = True
                    continue
            wait = _retry_after(response)
            if method == "POST" and path == "/simulations" and 400 <= response.status_code < 500:
                try:
                    body = response.json()
                except ValueError:
                    body = response.text
                if _daily_sim_rejection(body):
                    raise BrainHTTPError(method, response.status_code, wait, daily_sim_limit_reached=True)
            if read_request and response.status_code == 429 and wait is not None and wait <= 30:
                self._extend_read_backoff(wait)
            pending = pending_json and 200 <= response.status_code < 300 and not response.content and wait is not None
            if retry and method == "GET" and (response.status_code in RETRYABLE or pending) and retries < self.max_get_retries:
                wait = 2 ** retries if wait is None else wait
                if wait <= 30:
                    retries += 1
                    time.sleep(wait)
                    continue
            self._ensure_success(method, response)
            return response

    @staticmethod
    def _json(response: requests.Response):
        try:
            return response.json()
        except ValueError:
            raise BrainError("BRAIN returned missing or malformed JSON") from None

    def _get(self, path: str, *, pending_json: bool = False, **params):
        return self._json(self._request("GET", path, pending_json=pending_json,
                                       params={k: v for k, v in params.items() if v is not None}))

    def _metadata(self, namespace: str, loader, **params):
        if self._metadata_cache is None:
            return loader()
        key = (
            self.base_url, self._audience(), namespace,
            json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
        with _metadata_lock(key):
            cached = self._metadata_cache.get(key, _CACHE_MISS)
            if cached is not _CACHE_MISS:
                return deepcopy(cached)
            value = loader()
            self._metadata_cache.set(key, deepcopy(value), ttl_seconds=self.metadata_ttl_seconds)
            return deepcopy(value)

    def get_themes(self):
        return self._get("/users/self/themes")

    def get_consultant_summary(self):
        return self._get("/users/self/consultant/summary")

    def get_base_payment(self) -> dict:
        return self._get("/users/self/activities/base-payment")

    def get_leaderboard(self, user_id: str | None = None):
        user_id = user_id or self.get_self_id()
        return self._get("/consultant/boards/leader", user=user_id)

    def get_self_id(self) -> str:
        with self._auth_lock:
            if self._self_id is None:
                body = self._get("/users/self")
                identity = body.get("id") if isinstance(body, dict) else None
                if not isinstance(identity, str) or not identity:
                    raise BrainError("BRAIN user response has no identifier")
                self._self_id = identity
            return self._self_id

    def get_genius_board_page(self, season: str, *, offset: int = 0, limit: int = 100) -> dict:
        return self._get("/consultant/boards/genius", date=season, aggregate="user", limit=limit, offset=offset)

    def get_pyramid_multipliers(self):
        return self._get("/users/self/activities/pyramid-multipliers")

    def get_pyramid_alphas(self, start_date: str | None = None, end_date: str | None = None):
        return self._get("/users/self/activities/pyramid-alphas", startDate=start_date, endDate=end_date)

    def get_operators(self):
        return self._metadata("operators", lambda: self._get("/operators"))

    def get_platform_setting_options(self) -> dict:
        return self._metadata(
            "simulation_options",
            lambda: self._json(self._request("OPTIONS", "/simulations")),
        )

    @staticmethod
    def _theme(theme: bool | str | None) -> str | None:
        if theme is None:
            return None
        if theme is True or theme == "true":
            return "true"
        if theme is False or theme == "false":
            return "false"
        raise ValueError("theme must be a boolean, 'true', or 'false'")

    def get_datasets(self, region: str, universe: str, delay: int = 1, *, category: str | None = None,
                     theme: bool | str | None = None, search: str | None = None, limit: int = 50, offset: int = 0):
        return self._get("/data-sets", region=region, universe=universe, delay=delay, category=category,
                         theme=self._theme(theme), search=search, limit=limit, offset=offset)

    def get_datafields(self, region: str, universe: str, delay: int = 1, *, instrument_type: str = "EQUITY",
                       dataset_id: str | None = None, data_type: str | None = None, theme: bool | str | None = None,
                       search: str | None = None, limit: int = 50, offset: int = 0):
        params = {
            "region": region, "universe": universe, "delay": delay,
            "instrumentType": instrument_type, "type": None if data_type == "ALL" else data_type,
            "dataset.id": dataset_id, "theme": self._theme(theme), "search": search,
            "limit": limit, "offset": offset,
        }
        return self._metadata(
            "datafields",
            lambda: self._get("/data-fields", **params),
            **params,
        )

    def get_alpha_details(self, alpha_id: str):
        return self._get(f"/alphas/{_segment(alpha_id)}")

    def get_submission_check(self, alpha_id: str):
        return self._get(f"/alphas/{_segment(alpha_id)}/check", pending_json=True)

    def get_alpha_yearly_stats(self, alpha_id: str):
        return self._get(f"/alphas/{_segment(alpha_id)}/recordsets/yearly-stats", pending_json=True)

    def get_alpha_pnl(self, alpha_id: str):
        return self._get(f"/alphas/{_segment(alpha_id)}/recordsets/pnl", pending_json=True)

    def get_performance_comparison(self, alpha_id: str, competition: str | None = None, team_id: str | None = None):
        owner = f"/competitions/{_segment(competition)}" if competition else "/users/self"
        return self._get(f"{owner}/alphas/{_segment(alpha_id)}/before-and-after-performance", pending_json=True, teamId=team_id)

    def get_user_alphas(self, *, limit: int = 50, offset: int = 0, **filters):
        return self._get("/users/self/alphas", limit=limit, offset=offset, **filters)

    def get_messages(self, limit: int = 30, offset: int = 0):
        return self._get("/users/self/messages", limit=limit, offset=offset)

    def get_user_competitions(self, user_id: str | None = None):
        user_id = user_id or self._get("/users/self")["id"]
        return self._get(f"/users/{_segment(user_id)}/competitions")

    def _simulation_location(self, location: str) -> str:
        parsed = urlsplit(location)
        if parsed.fragment or not re.fullmatch(r"/simulations/[A-Za-z0-9_-]+/?", parsed.path):
            raise BrainError("BRAIN returned an invalid simulation location")
        if urlsplit(urljoin(self.base_url + "/", location))[:2] != urlsplit(self.base_url)[:2]:
            raise BrainError("BRAIN returned an off-origin simulation location")
        return location

    def _start_simulation(self, payload: dict | list) -> str:
        response = self._request("POST", "/simulations", json=payload)
        return self._simulation_location(response.headers.get("Location", ""))

    @staticmethod
    def _code(value: str | None) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Simulation expressions must be nonempty strings")
        return value

    def submit_multi_simulation(self, expressions: list[str], settings: dict | list[dict], *,
                                simulation_mode: str | None = None) -> str:
        if not expressions:
            raise ValueError("A multi-simulation needs at least one REGULAR expression")
        if isinstance(settings, list):
            if len(settings) != len(expressions):
                raise ValueError("Per-child settings list must match expressions length")
            payload = [{"type": "REGULAR", "settings": dict(cfg), "regular": self._code(expr)}
                       for expr, cfg in zip(expressions, settings)]
        else:
            payload = [{"type": "REGULAR", "settings": dict(settings), "regular": self._code(expr)}
                       for expr in expressions]
        if simulation_mode is not None:
            if simulation_mode not in {"QUICK", "FULL"}:
                raise ValueError("simulation_mode must be QUICK or FULL")
            location = _mode_field(self.get_platform_setting_options(), simulation_mode)
            if location is None:
                raise BrainError(f"Platform does not advertise simulationMode {simulation_mode}")
            for job in payload:
                (job["settings"] if location == "settings" else job)["simulationMode"] = simulation_mode
        # The platform requires 2–10 children for an array; a singleton still uses the same polling API.
        return self._start_simulation(payload[0] if len(payload) == 1 else payload)

    def submit_single_simulation(self, expression: str | None = None, settings: dict | None = None, *,
                                 type: str = "REGULAR", selection: str | None = None, combo: str | None = None) -> str:
        if settings is None:
            raise ValueError("Simulation settings are required")
        payload = {"type": type, "settings": dict(settings)}
        if type == "REGULAR" and selection is None and combo is None:
            payload["regular"] = self._code(expression)
        elif type == "SUPER" and expression is None:
            payload.update(selection=self._code(selection), combo=self._code(combo))
        else:
            raise ValueError("REGULAR needs an expression; SUPER needs selection and combo")
        return self._start_simulation(payload)

    def check_simulation(self, location: str) -> dict:
        response = self._request("GET", self._simulation_location(location))
        wait = _retry_after(response)
        data = self._json(response) if response.content else {}
        if not isinstance(data, dict) or (not data and wait is None):
            raise BrainError("BRAIN simulation status response is missing or invalid")
        if wait is not None:
            data["retry_after"] = wait
            if wait > 0 and not data.get("status"):
                data["status"] = "IN_PROGRESS"
        return data

    def cancel_simulation(self, location: str) -> bool:
        """Best-effort DELETE on a stuck BRAIN simulation to release remote concurrency slots."""
        try:
            response = self._request("DELETE", self._simulation_location(location), retry=False)
            return response.status_code in {200, 202, 204, 404}
        except CaptchaRequiredError:
            raise
        except BrainHTTPError as exc:
            if exc.status_code == 404:
                return True
            return False
        except BrainError:
            return False

    def fetch_multi_simulation_result(self, location: str) -> list[dict]:
        parent = self.check_simulation(location)
        if not parent.get("retry_after") and isinstance(parent.get("alpha"), str):
            return [{"location": location, "simulation": parent, "alpha": self.get_alpha_details(parent["alpha"])}]
        children = parent.get("children")
        if parent.get("retry_after", 0) > 0 or not isinstance(children, list) or not children:
            raise BrainError("BRAIN multi-simulation has no ready child results")
        terminal = {"COMPLETE", "ERROR", "CANCELLED", "FAIL", "FAILED"}

        def fetch_child(child: str) -> dict:
            if not isinstance(child, str):
                raise BrainError("Invalid BRAIN child simulation identifier")
            path = child if child.startswith(("/", "https://")) else f"/simulations/{_segment(child)}"
            data = self.check_simulation(path)
            alpha_id = data.get("alpha")
            if data.get("retry_after", 0) > 0 or (not alpha_id and data.get("status") not in terminal):
                raise BrainError("BRAIN multi-simulation still has unfinished children")
            return {"location": path, "simulation": data,
                    "alpha": self.get_alpha_details(alpha_id) if alpha_id else None}

        pool = ThreadPoolExecutor(max_workers=min(self.result_workers, len(children)),
                                  thread_name_prefix="brain-multisim-result")
        futures = [pool.submit(fetch_child, child) for child in children]
        succeeded = False
        try:
            results = [None] * len(children)
            indexes = {future: index for index, future in enumerate(futures)}
            for future in as_completed(futures):
                results[indexes[future]] = future.result()
            succeeded = True
            return results
        except CaptchaRequiredError:
            for future in futures:
                future.cancel()
            raise
        finally:
            pool.shutdown(wait=succeeded, cancel_futures=not succeeded)

    def _apply_prod_corr_rate_headers(self, response: requests.Response) -> float:
        rem_raw = response.headers.get("RateLimit-Remaining") or response.headers.get("X-RateLimit-Remaining-Minute")
        reset_raw = response.headers.get("RateLimit-Reset")
        try:
            rem = int(float(rem_raw)) if rem_raw is not None else None
            reset = float(reset_raw) if reset_raw is not None else None
        except (TypeError, ValueError):
            return 0.0
        if rem is not None and rem <= 5:
            wait = max(3.0, min(60.0, reset if (reset is not None and math.isfinite(reset) and reset > 0) else 15.0))
            self._prod_corr.backoff(wait)
            return wait
        return 0.0

    def check_prod_correlation(self, alpha_id: str) -> dict:
        path = f"/alphas/{_segment(alpha_id)}/correlations/prod"
        self._auth()
        self._prod_corr.acquire()
        response = self._request("GET", path, retry=False)
        self._apply_prod_corr_rate_headers(response)
        wait = _retry_after(response)
        if not response.content and wait is not None:
            return {"status": "pending", "max": None, "retry_after": wait}
        return self._json(response)

    def poll_prod_correlation(self, alpha_id: str, *, poll_timeout: float = 1800.0,
                              sleep_fn=time.sleep) -> dict:
        if not math.isfinite(poll_timeout) or poll_timeout <= 0:
            raise ValueError("Poll timeout must be positive and finite")
        path = f"/alphas/{_segment(alpha_id)}/correlations/prod"
        self._auth()
        self._prod_corr.acquire()
        remaining = poll_timeout
        while remaining > 0:
            started = time.monotonic()
            response = self._request("GET", path, retry=False)
            rl_wait = self._apply_prod_corr_rate_headers(response)
            body = self._json(response) if response.content else {}
            value = body.get("max") if isinstance(body, dict) else None
            if type(value) in (int, float) and math.isfinite(value):
                return body
            remaining -= time.monotonic() - started
            retry = _retry_after(response)
            wait = min(remaining, max(rl_wait, 2, min(60, 5 if retry is None else retry)))
            if wait > 0:
                sleep_fn(wait)
                remaining -= wait
        return {"status": "pending", "max": None, "timed_out": True}

    def set_alpha_properties(self, alpha_id: str, name: str | None = None, color: str | None = None,
                             tags: list[str] | None = None, description: str | None = None,
                             selection_description: str | None = None, combo_description: str | None = None):
        payload = {key: value for key, value in {"name": name, "color": color, "tags": tags}.items()
                   if value is not None}
        for section, value in (("regular", description), ("selection", selection_description), ("combo", combo_description)):
            if value is not None:
                payload[section] = {"description": value}
        if not payload:
            raise ValueError("At least one alpha property is required")
        response = self._request("PATCH", f"/alphas/{_segment(alpha_id)}", json=payload)
        return self._json(response) if response.content else None
