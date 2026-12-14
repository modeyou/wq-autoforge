from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event, Lock
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests

from wq_autoforge.brain import BrainClient, BrainError, BrainHTTPError, CaptchaRequiredError
from wq_autoforge.brain import client as brain
from wq_autoforge.cache import TTLCache
from wq_autoforge.filelock import file_lock
from wq_autoforge.gates.correlation import ProdCorrCooldownError
from wq_autoforge.ops.genius_rank import ny_now


_ORIGIN = "https://wq-test.invalid"


def response(status=200, body=None, **headers):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers)
    result._content = b"" if body is None else json.dumps(body).encode("utf-8")
    return result


class ScriptedSession(requests.Session):
    def __init__(self, steps):
        super().__init__()
        self.steps = iter(steps)
        self.calls = []
        self.cookie = uuid4().hex

    def request(self, method, url, **kwargs):
        expected_method, expected_path, result = next(self.steps)
        path = urlsplit(url).path
        assert (method, path) == (expected_method, expected_path)
        assert kwargs["allow_redirects"] is False
        if path == "/authentication" and result.status_code == 201:
            self.cookies.set("t", self.cookie, domain=urlsplit(url).hostname, secure=True)
        self.calls.append((method, path, kwargs))
        return result


@pytest.fixture(autouse=True)
def environment_credentials(monkeypatch):
    brain.reset_read_coordination()
    monkeypatch.setenv("BRAIN_EMAIL", uuid4().hex + "@example.invalid")
    monkeypatch.setenv("BRAIN_PASSWORD", uuid4().hex)
    yield
    brain.reset_read_coordination()


def client(tmp_path, *steps, **kwargs):
    kwargs.setdefault("result_workers", 1)
    return BrainClient(tmp_path, base_url=_ORIGIN, session=ScriptedSession(steps), **kwargs)


def auth():
    return "POST", "/authentication", response(201)


def test_locked_cache_reuse_expiry_and_401(tmp_path):
    first = client(tmp_path, auth())
    assert first.authenticate()["reused"] is False
    cache_path = tmp_path / ".brain_session.json"
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["expires_at"] == pytest.approx(brain.time.time() + 10800, abs=3)
    assert first.session.cookie not in cache_path.read_text(encoding="utf-8")

    second = client(tmp_path, ("GET", "/operators", response(401)), auth(),
                    ("GET", "/operators", response(body=[])))
    assert second.authenticate()["reused"] is True
    assert second.session.cookies.get("t") == first.session.cookie
    assert second.get_operators() == []
    assert second.session.cookies.get("t") == second.session.cookie
    assert [method for method, *_ in second.session.calls] == ["GET", "POST", "GET"]

    replacement = json.loads(cache_path.read_text(encoding="utf-8"))
    replacement["expires_at"] = 0
    cache_path.write_text(json.dumps(replacement), encoding="utf-8")
    third = client(tmp_path, auth())
    assert third.authenticate()["reused"] is False


def test_auth_uses_windows_locker_only_if_env_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("BRAIN_EMAIL")
    monkeypatch.delenv("BRAIN_PASSWORD")
    reads = []
    values = {name: uuid4().hex for name in ("email", "password")}

    def password(service, name):
        reads.append((service, name))
        return values[name]

    monkeypatch.setattr(brain.keyring, "get_password", password)
    probe = client(tmp_path, auth())
    probe.authenticate()
    assert reads == [("wqb-mcp", "email"), ("wqb-mcp", "password")]
    assert probe.session.calls[0][2]["auth"] == (values["email"], values["password"])


@pytest.mark.parametrize("challenge", [
    response(401, **{"WWW-Authenticate": "persona"}),
    response(302, Location="/biometrics/continue"),
    response(429, {"error": {"code": "CAPTCHA_REQUIRED"}}, **{"Retry-After": "0"}),
    response(200, {"inquiryId": "test"}),
])
def test_challenge_hard_stops_any_endpoint(tmp_path, challenge):
    probe = client(tmp_path, auth(), ("GET", "/operators", challenge))
    with pytest.raises(CaptchaRequiredError, match="manual"):
        probe.get_operators()
    with pytest.raises(CaptchaRequiredError):
        probe.get_operators()
    assert len(probe.session.calls) == 2


def test_authentication_challenge_does_not_post_twice(tmp_path):
    probe = client(tmp_path, ("POST", "/authentication", response(401, **{"WWW-Authenticate": "persona"})))
    with pytest.raises(CaptchaRequiredError):
        probe.authenticate()
    with pytest.raises(CaptchaRequiredError):
        probe.authenticate()
    assert len(probe.session.calls) == 1


def test_get_retry_after_and_pending_recordset(tmp_path, monkeypatch):
    waits = []
    now = [1000.0]
    monkeypatch.setattr(brain.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(brain.time, "sleep", sleep)
    until = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=10), usegmt=True)
    probe = client(tmp_path, auth(),
                   ("GET", "/operators", response(429, **{"Retry-After": "1.25"})),
                   ("GET", "/operators", response(502, **{"Retry-After": until})),
                   ("GET", "/operators", response(body=[])),
                   ("GET", "/alphas/A1/recordsets/pnl", response(200, **{"Retry-After": "0"})),
                   ("GET", "/alphas/A1/recordsets/pnl", response(body={"records": []})))
    assert probe.get_operators() == []
    assert probe.get_alpha_pnl("A1") == {"records": []}
    assert waits == [1.25, pytest.approx(10, abs=2), 0]


def test_read_requests_are_gated_to_four_concurrent_calls(tmp_path):
    probe = BrainClient(tmp_path, session=Mock(), metadata_cache=False)
    probe._auth = Mock(return_value=True)
    state_lock = Lock()
    active = maximum = 0

    def send(method, _path, **_kwargs):
        nonlocal active, maximum
        if method in {"GET", "OPTIONS"}:
            with state_lock:
                active += 1
                maximum = max(maximum, active)
            brain.time.sleep(0.02)
            with state_lock:
                active -= 1
        return response(body=[])

    probe._send = send
    methods = ["GET", "OPTIONS"] * 4
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda method: probe._request(method, "/operators", retry=False), methods))

    assert maximum == 4


@pytest.mark.parametrize("method", ["GET", "OPTIONS"])
def test_read_429_backoff_is_shared_between_clients(tmp_path, monkeypatch, method):
    now = [100.0]
    sleeps = []
    send_order = []

    monkeypatch.setattr(brain.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(brain.time, "sleep", sleep)
    first = BrainClient(tmp_path, session=Mock(), metadata_cache=False)
    first._auth = Mock(return_value=True)
    first._send = Mock(return_value=response(429, **{"Retry-After": "10"}))
    with pytest.raises(BrainHTTPError) as failed:
        first._request(method, "/operators", retry=False)
    assert failed.value.method == method

    second = BrainClient(tmp_path, session=Mock(), metadata_cache=False)
    second._auth = Mock(return_value=True)

    def second_send(sent_method, _path, **_kwargs):
        send_order.append(sent_method)
        return response(body=[])

    second._send = second_send
    second._request(method, "/operators", retry=False)
    assert sleeps == [10]
    assert send_order == [method]


def test_post_bypasses_read_gate_backoff_and_does_not_extend_it(tmp_path, monkeypatch):
    probe = BrainClient(tmp_path, session=Mock(), metadata_cache=False)
    probe._auth = Mock(return_value=True)
    sleeps = []
    monkeypatch.setattr(brain.time, "sleep", sleeps.append)
    with brain._READ_BACKOFF_LOCK:
        brain._READ_BACKOFF_UNTIL = brain.time.monotonic() + 30
    probe._send = Mock(return_value=response(201))
    assert probe._request("POST", "/simulations", retry=False).status_code == 201
    assert sleeps == []
    assert probe._send.call_args.args[0] == "POST"


def test_get_retries_are_bounded_and_long_retry_after_is_respected(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(brain.time, "sleep", waits.append)
    busy = ("GET", "/operators", response(503, **{"Retry-After": "0"}))
    probe = client(tmp_path, auth(), *([busy] * 5),
                   ("GET", "/operators", response(429, **{"Retry-After": "300"})))
    with pytest.raises(BrainHTTPError) as failed:
        probe.get_operators()
    assert failed.value.status_code == 503
    assert waits == [0] * 4
    with pytest.raises(BrainHTTPError) as later:
        probe.get_operators()
    assert later.value.retry_after == 300
    assert waits == [0] * 4


@pytest.mark.parametrize("body, exhausted", [
    ({"error": {"code": "DAILY_SIMULATION_LIMIT_EXCEEDED"}}, True),
    ({"detail": "You have reached your simulation quota for today."}, True),
    ({"detail": "CONCURRENT_SIMULATION_LIMIT_EXCEEDED"}, False),
    ({"detail": "Rate limit exceeded"}, False),
    ({"detail": "Daily quota not reached"}, False),
])
def test_explicit_platform_daily_limit_only(tmp_path, body, exhausted, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("wq_autoforge.brain.client.time.sleep", sleep)
    probe = client(tmp_path, auth(), ("POST", "/simulations", response(429, body)))
    with pytest.raises(BrainHTTPError) as error:
        probe.submit_single_simulation("rank(close)", {})
    assert error.value.daily_sim_limit_reached is exhausted
    sleep.assert_not_called()
    assert str(error.value) == "BRAIN POST returned HTTP 429"


def test_submission_check_uses_read_only_endpoint(tmp_path):
    payload = {"is": {"checks": [{"name": "REGULAR_SUBMISSION", "result": "PENDING"}]}}
    probe = client(tmp_path, auth(), ("GET", "/alphas/a/check", response(200, payload)))
    assert probe.get_submission_check("a") == payload


@pytest.mark.parametrize("status", [401, 429, 502])
def test_post_simulation_is_never_replayed(tmp_path, status):
    probe = client(tmp_path, auth(), ("POST", "/simulations", response(status, **{"Retry-After": "0"})))
    with pytest.raises(BrainHTTPError) as failed:
        probe.submit_single_simulation("rank(close)", {})
    assert failed.value.status_code == status
    assert failed.value.method == "POST"
    assert [method for method, *_ in probe.session.calls] == ["POST", "POST"]


def test_platform_read_paths_and_theme_query_encoding(tmp_path):
    endpoints = [
        (lambda c: c.get_themes(), "/users/self/themes"),
        (lambda c: c.get_consultant_summary(), "/users/self/consultant/summary"),
        (lambda c: c.get_leaderboard(user_id="u1"), "/consultant/boards/leader"),
        (lambda c: c.get_pyramid_multipliers(), "/users/self/activities/pyramid-multipliers"),
        (lambda c: c.get_pyramid_alphas(), "/users/self/activities/pyramid-alphas"),
        (lambda c: c.get_datasets("USA", "TOP3000", theme=True), "/data-sets"),
        (lambda c: c.get_datafields("USA", "TOP3000", theme="true", dataset_id="ds10"), "/data-fields"),
        (lambda c: c.get_alpha_details("AbC"), "/alphas/AbC"),
        (lambda c: c.get_alpha_yearly_stats("AbC"), "/alphas/AbC/recordsets/yearly-stats"),
        (lambda c: c.get_alpha_pnl("AbC"), "/alphas/AbC/recordsets/pnl"),
        (lambda c: c.get_performance_comparison("AbC"), "/users/self/alphas/AbC/before-and-after-performance"),
        (lambda c: c.get_user_alphas(), "/users/self/alphas"),
        (lambda c: c.get_messages(), "/users/self/messages"),
        (lambda c: c.get_user_competitions("u1"), "/users/u1/competitions"),
    ]
    probe = client(tmp_path, auth(), *(("GET", url, response(body={})) for _, url in endpoints))
    for invoke, _ in endpoints:
        assert invoke(probe) == {}
    params = {path: opts.get("params") for _, path, opts in probe.session.calls}
    assert params["/data-sets"]["theme"] == params["/data-fields"]["theme"] == "true"
    assert params["/data-fields"]["dataset.id"] == "ds10"
    assert params["/users/self/messages"]["limit"] == 30
    assert params["/consultant/boards/leader"]["user"] == "u1"


def test_mocked_simulation_flow_and_properties(tmp_path):
    mode = {"actions": {"POST": {"simulationMode": {"choices": [{"value": "QUICK"}]}}}}
    probe = client(tmp_path, auth(),
                   ("OPTIONS", "/simulations", response(body=mode)),
                   ("POST", "/simulations", response(201, Location="/simulations/parent")),
                   ("GET", "/simulations/parent", response(body={"children": ["regular", "failed"]})),
                   ("GET", "/simulations/regular", response(body={"alpha": "AbC"})),
                   ("GET", "/alphas/AbC", response(body={"id": "AbC"})),
                   ("GET", "/simulations/failed", response(body={"status": "ERROR"})),
                   ("POST", "/simulations", response(201, Location="/simulations/super")),
                   ("PATCH", "/alphas/AbC", response(204)))
    location = probe.submit_multi_simulation(["rank(close)", "rank(open)"], {}, simulation_mode="QUICK")
    results = probe.fetch_multi_simulation_result(location)
    assert results[0]["alpha"] == {"id": "AbC"}
    assert results[1]["simulation"]["status"] == "ERROR" and results[1]["alpha"] is None
    assert probe.submit_single_simulation(settings={}, type="SUPER", selection="1", combo="1") == "/simulations/super"
    assert probe.set_alpha_properties("AbC", tags=[], description="note", combo_description="combo") is None
    payloads = [options["json"] for method, _, options in probe.session.calls if "json" in options]
    assert payloads[0] == [
        {"type": "REGULAR", "settings": {}, "regular": expr, "simulationMode": "QUICK"}
        for expr in ("rank(close)", "rank(open)")
    ]
    assert payloads[1] == {"type": "SUPER", "settings": {}, "selection": "1", "combo": "1"}
    assert payloads[2] == {"tags": [], "regular": {"description": "note"}, "combo": {"description": "combo"}}


def test_fetch_multi_simulation_results_concurrently_preserves_child_order(tmp_path):
    probe = BrainClient(tmp_path, session=requests.Session(), result_workers=4, metadata_cache=False)
    children = ["slow", "fast", "middle", "last"]
    barrier = Barrier(len(children))
    state_lock = Lock()
    active = maximum = 0

    def check(path):
        nonlocal active, maximum
        if path == "/simulations/parent":
            return {"children": children}
        with state_lock:
            active += 1
            maximum = max(maximum, active)
        barrier.wait(timeout=2)
        delay = {"slow": 0.04, "fast": 0.01, "middle": 0.02, "last": 0.03}[path.rsplit("/", 1)[-1]]
        brain.time.sleep(delay)
        with state_lock:
            active -= 1
        return {"alpha": path.rsplit("/", 1)[-1].upper(), "status": "COMPLETE"}

    probe.check_simulation = check
    probe.get_alpha_details = lambda alpha_id: {"id": alpha_id}
    results = probe.fetch_multi_simulation_result("/simulations/parent")
    assert [row["location"] for row in results] == [
        "/simulations/slow", "/simulations/fast", "/simulations/middle", "/simulations/last",
    ]
    assert [row["alpha"]["id"] for row in results] == ["SLOW", "FAST", "MIDDLE", "LAST"]
    assert maximum == 4


def test_fetch_multi_simulation_result_propagates_captcha_from_worker(tmp_path):
    probe = BrainClient(tmp_path, session=requests.Session(), result_workers=4, metadata_cache=False)
    slow_started = Event()
    release_slow = Event()

    def check(path):
        if path == "/simulations/parent":
            return {"children": ["slow", "challenge", "good-2"]}
        if path.endswith("/challenge"):
            raise CaptchaRequiredError()
        if path.endswith("/slow"):
            slow_started.set()
            assert release_slow.wait(2)
        return {"alpha": path.rsplit("/", 1)[-1], "status": "COMPLETE"}

    probe.check_simulation = check
    probe.get_alpha_details = lambda alpha_id: {"id": alpha_id}
    try:
        with pytest.raises(CaptchaRequiredError):
            probe.fetch_multi_simulation_result("/simulations/parent")
        assert slow_started.is_set()
    finally:
        release_slow.set()


def test_metadata_cache_is_shared_and_returns_isolated_copies(tmp_path):
    cache = TTLCache(ttl_seconds=60)
    probe = client(
        tmp_path, auth(), ("GET", "/operators", response(body=[{"name": "rank"}])),
        metadata_cache=cache,
    )
    first = probe.get_operators()
    first.append({"name": "mutated"})
    assert probe.get_operators() == [{"name": "rank"}]
    assert [path for method, path, _ in probe.session.calls if path == "/operators"] == ["/operators"]


def test_metadata_ttl_seconds_overrides_cache_default_and_lock_stripes_are_bounded(tmp_path):
    now = [0.0]
    cache = TTLCache(ttl_seconds=3600, clock=lambda: now[0])
    loader = Mock(return_value={"name": "rank"})
    probe = BrainClient(
        tmp_path, session=Mock(), metadata_cache=cache,
        metadata_ttl_seconds=5,
    )
    assert probe._metadata("test", loader) == {"name": "rank"}
    assert probe._metadata("test", loader) == {"name": "rank"}
    assert loader.call_count == 1
    now[0] = 5.1
    assert probe._metadata("test", loader) == {"name": "rank"}
    assert loader.call_count == 2
    assert len(brain._METADATA_LOCK_STRIPES) == 64
    locks = {id(brain._metadata_lock((f"key-{index}",))) for index in range(512)}
    assert len(locks) <= 64


def test_concurrent_401_refreshes_shared_generation_once(tmp_path):
    bootstrap = client(tmp_path, auth())
    assert bootstrap.authenticate()["reused"] is False
    barrier = Barrier(2)
    auth_lock = Lock()
    auth_posts = 0

    class RefreshingSession(requests.Session):
        def __init__(self):
            super().__init__()
            self.first_operators = True
            self.operator_calls = 0

        def request(self, method, url, **kwargs):
            nonlocal auth_posts
            path = urlsplit(url).path
            assert kwargs["allow_redirects"] is False
            if path == "/operators":
                self.operator_calls += 1
                if self.first_operators:
                    self.first_operators = False
                    barrier.wait(timeout=2)
                    return response(401)
                return response(body=[])
            if method == "POST" and path == "/authentication":
                with auth_lock:
                    auth_posts += 1
                self.cookies.set("t", uuid4().hex, domain=urlsplit(url).hostname, secure=True)
                return response(201)
            raise AssertionError((method, path))

    sessions = [RefreshingSession(), RefreshingSession()]
    probes = [
        BrainClient(tmp_path, base_url=_ORIGIN, session=session, metadata_cache=False)
        for session in sessions
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda probe: probe.get_operators(), probes))
    assert results == [[], []]
    assert [session.operator_calls for session in sessions] == [2, 2]
    assert auth_posts == 1


def test_no_request_for_invalid_location_and_unsupported_mode(tmp_path):
    probe = client(tmp_path, auth(), ("OPTIONS", "/simulations", response(body={})))
    with pytest.raises(BrainError, match="off-origin"):
        probe.check_simulation("https://fake.invalid/simulations/parent")
    assert not probe.session.calls
    with pytest.raises(BrainError, match="does not advertise"):
        probe.submit_multi_simulation(["close"], {}, simulation_mode="QUICK")
    assert [method for method, *_ in probe.session.calls] == ["POST", "OPTIONS"]


def test_prodcorr_cooldown_between_clients_even_when_first_fails(tmp_path):
    first = client(tmp_path, auth(), ("GET", "/alphas/AbC/correlations/prod", response(502)))
    with pytest.raises(BrainHTTPError):
        first.check_prod_correlation("AbC")
    second = client(tmp_path)
    with pytest.raises(ProdCorrCooldownError) as blocked:
        second.check_prod_correlation("abc")
    assert blocked.value.retry_after == pytest.approx(15, abs=2)
    assert second.session.calls == []


def test_file_lock_contends_between_processes(tmp_path):
    path = tmp_path / "test.lock"
    expr = ("from pathlib import Path\nimport sys\nfrom wq_autoforge.filelock import file_lock\n"
            "with file_lock(Path(sys.argv[1]), timeout=0.1): pass")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    args = [sys.executable, "-B", "-X", "utf8", "-c", expr, str(path)]
    with file_lock(path):
        blocked = subprocess.run(args, env=env, capture_output=True, encoding="utf-8", timeout=10)
    acquired = subprocess.run(args, env=env, capture_output=True, encoding="utf-8", timeout=10)
    assert blocked.returncode != 0 and "TimeoutError" in blocked.stderr
    assert acquired.returncode == 0, acquired.stderr
