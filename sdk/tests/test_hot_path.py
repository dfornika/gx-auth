"""SDK 0.3.0's hot path: one reused client, short timeouts, typed failures."""

import dataclasses
import socket
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import gx_auth_sdk
import gx_auth_sdk.config as config_mod
import pytest
import urllib3
from gx_auth_sdk import EngineMisconfigured, EngineUnavailable, ListTruncated, check, list_objects
from gx_auth_sdk import client as engine
from openfga_sdk import ListObjectsResponse
from openfga_sdk.exceptions import (
    ApiException,
    ForbiddenException,
    NotFoundException,
    RateLimitExceededError,
    ServiceException,
    UnauthorizedException,
    ValidationException,
)


@pytest.fixture(autouse=True)
def _fresh_client():
    engine.reset_client()
    yield
    engine.reset_client()


def _use(monkeypatch, cfg):
    monkeypatch.setattr(config_mod, "_config", cfg)
    return cfg


class TestClientReuse:
    def test_one_client_per_config(self, sdk_config):
        assert engine._client() is engine._client()

    def test_new_config_builds_a_new_client(self, monkeypatch, sdk_config):
        first = engine._client()
        _use(monkeypatch, dataclasses.replace(sdk_config, fga_timeout_ms=500))
        assert engine._client() is not first

    def test_reset_drops_the_client(self, sdk_config):
        first = engine._client()
        engine.reset_client()
        assert engine._client() is not first


class TestLimits:
    def test_defaults(self, sdk_config):
        cfg = engine._configuration()
        assert cfg.timeout_millisec == 2000
        assert cfg.retry_params.max_retry == 0  # ours, in `_call`, not the OpenFGA SDK's
        assert cfg.retries.total == 1  # urllib3 connection retries, not its default 3

    def test_configurable(self, monkeypatch, sdk_config):
        _use(monkeypatch, dataclasses.replace(sdk_config, fga_timeout_ms=750, fga_max_retries=0))
        cfg = engine._configuration()
        assert cfg.timeout_millisec == 750
        assert cfg.retry_params.max_retry == 0
        assert cfg.retries.total == 0

    def test_env_vars(self, monkeypatch):
        monkeypatch.setattr(config_mod, "_config", None)
        monkeypatch.setenv("FGA_STORE_ID", "s")
        monkeypatch.setenv("FGA_TIMEOUT_MS", "900")
        monkeypatch.setenv("FGA_MAX_RETRIES", "0")
        monkeypatch.setenv("FGA_LIST_MAX_RESULTS", "50")
        cfg = gx_auth_sdk.configure()
        assert (cfg.fga_timeout_ms, cfg.fga_max_retries, cfg.fga_list_max_results) == (900, 0, 50)

    def test_bad_env_var_names_itself(self, monkeypatch):
        monkeypatch.setenv("FGA_STORE_ID", "s")
        monkeypatch.setenv("FGA_TIMEOUT_MS", "soon")
        with pytest.raises(RuntimeError, match="FGA_TIMEOUT_MS"):
            gx_auth_sdk.configure()


class _Raising:
    def __init__(self, exc):
        self.exc = exc

    def check(self, body):
        raise self.exc

    def list_objects(self, body):
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [
        urllib3.exceptions.MaxRetryError(None, "/", "refused"),
        urllib3.exceptions.ReadTimeoutError(None, "/", "timed out"),
        ConnectionRefusedError(),
        ServiceException(status=503, reason="unavailable"),
        RateLimitExceededError(status=429, reason="slow down"),
        ApiException(status=0, reason="ssl"),
    ],
)
def test_engine_failures_raise_engine_unavailable(monkeypatch, sdk_config, exc):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=0))
    monkeypatch.setattr(engine, "_client", lambda: _Raising(exc))
    with pytest.raises(EngineUnavailable):
        check("user:a", "can_view", "project:1")
    with pytest.raises(EngineUnavailable):
        list_objects("user:a", "can_view", "project")


def test_request_errors_pass_through(monkeypatch, sdk_config):
    """A bad request is a bug in the caller, not an outage."""
    monkeypatch.setattr(engine, "_client", lambda: _Raising(ValidationException(status=400)))
    with pytest.raises(ValidationException):
        check("user:a", "can_view", "project:1")


class TestTruncation:
    def test_raises_at_the_cap(self, monkeypatch, fake_fga, sdk_config):
        _use(monkeypatch, dataclasses.replace(sdk_config, fga_list_max_results=3))
        fake_fga.list_objects_response = ListObjectsResponse(
            objects=["project:1", "project:2", "project:3"]
        )
        with pytest.raises(ListTruncated) as info:
            list_objects("user:a", "can_view", "project")
        assert (info.value.count, info.value.cap) == (3, 3)

    def test_below_the_cap_is_returned(self, monkeypatch, fake_fga, sdk_config):
        _use(monkeypatch, dataclasses.replace(sdk_config, fga_list_max_results=3))
        fake_fga.list_objects_response = ListObjectsResponse(objects=["project:1", "project:2"])
        assert list_objects("user:a", "can_view", "project") == ["project:1", "project:2"]

    def test_default_cap_matches_the_engine_setting(self, sdk_config):
        assert sdk_config.fga_list_max_results == 5000


# The real client validates the store id's format before it sends anything.
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def _silent_server():
    """A TCP server that accepts connections and never answers."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    held = []

    def accept():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            held.append(conn)

    threading.Thread(target=accept, daemon=True).start()
    return srv, held


def test_a_hung_engine_fails_closed_within_the_timeout(monkeypatch, sdk_config):
    srv, held = _silent_server()
    try:
        port = srv.getsockname()[1]
        _use(
            monkeypatch,
            dataclasses.replace(
                sdk_config,
                fga_api_url=f"http://127.0.0.1:{port}",
                fga_store_id=ULID,
                fga_timeout_ms=300,
                fga_max_retries=1,
            ),
        )
        start = time.monotonic()
        with pytest.raises(EngineUnavailable):
            check("user:a", "can_view", "project:1")
        assert time.monotonic() - start < 3  # two 0.3 s tries plus backoff, not minutes
    finally:
        srv.close()
        for conn in held:
            conn.close()


def test_an_unreachable_engine_fails_closed(monkeypatch, sdk_config):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    _use(
        monkeypatch,
        dataclasses.replace(sdk_config, fga_api_url=f"http://127.0.0.1:{port}", fga_store_id=ULID),
    )
    start = time.monotonic()
    with pytest.raises(EngineUnavailable):
        check("user:a", "can_view", "project:1")
    assert time.monotonic() - start < 3


def test_write_helpers_are_not_public():
    assert "write_relationship" not in gx_auth_sdk.__all__
    assert "delete_relationship" not in gx_auth_sdk.__all__
    assert not hasattr(gx_auth_sdk, "write_relationship")
    from gx_auth_sdk.testing import delete_relationship, write_relationship

    assert callable(write_relationship) and callable(delete_relationship)


# --- misconfiguration fails closed, saying what to fix -----------------------


def _no_model():
    exc = ValidationException(status=400, reason="Bad Request")
    exc.parsed_exception = SimpleNamespace(code="latest_authorization_model_not_found")
    return exc


def _no_model_raw_body():
    exc = ValidationException(status=400, reason="Bad Request")
    exc.body = (
        b'{"code":"latest_authorization_model_not_found","message":"No authorization models found"}'
    )
    return exc


@pytest.mark.parametrize(
    ("exc", "hint"),
    [
        (UnauthorizedException(status=401, reason="missing bearer token"), "FGA_API_TOKEN"),
        (ForbiddenException(status=403, reason="forbidden"), "FGA_API_TOKEN"),
        (NotFoundException(status=404, reason="store not found"), "FGA_STORE_ID"),
        (_no_model(), "check FGA_STORE_ID"),
        (_no_model_raw_body(), "check FGA_STORE_ID"),
    ],
)
def test_misconfiguration_fails_closed_and_says_what_to_fix(monkeypatch, sdk_config, exc, hint):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=0))
    monkeypatch.setattr(engine, "_client", lambda: _Raising(exc))
    with pytest.raises(EngineMisconfigured, match=hint) as info:
        check("user:a", "can_view", "project:1")
    assert isinstance(info.value, EngineUnavailable)  # callers that fail closed need no change
    with pytest.raises(EngineMisconfigured):
        list_objects("user:a", "can_view", "project")


# --- an outage costs one slow call, not one per call --------------------------


class _Counting:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = 0

    def check(self, body):
        self.calls += 1
        if self.exc:
            raise self.exc
        return SimpleNamespace(allowed=True)


def test_after_a_failure_calls_fail_at_once_for_the_cooldown(monkeypatch, sdk_config):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=60_000))
    fake = _Counting(ConnectionRefusedError())
    monkeypatch.setattr(engine, "_client", lambda: fake)

    for _ in range(3):
        with pytest.raises(EngineUnavailable):
            check("user:a", "can_view", "project:1")

    assert fake.calls == 1, "only the first call should reach the engine"


def test_the_engine_is_tried_again_after_the_cooldown(monkeypatch, sdk_config):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=60_000))
    fake = _Counting(ConnectionRefusedError())
    monkeypatch.setattr(engine, "_client", lambda: fake)
    with pytest.raises(EngineUnavailable):
        check("user:a", "can_view", "project:1")

    fake.exc = None
    monkeypatch.setattr(engine, "_down_until", 0.0)  # the cooldown has passed
    assert check("user:a", "can_view", "project:1") is True
    assert check("user:a", "can_view", "project:1") is True
    assert fake.calls == 3


def test_a_zero_cooldown_asks_the_engine_every_time(monkeypatch, sdk_config):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=0))
    fake = _Counting(ConnectionRefusedError())
    monkeypatch.setattr(engine, "_client", lambda: fake)
    for _ in range(3):
        with pytest.raises(EngineUnavailable):
            check("user:a", "can_view", "project:1")
    assert fake.calls == 3


def test_a_bad_request_does_not_mark_the_engine_down(monkeypatch, sdk_config):
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_down_cooldown_ms=60_000))
    fake = _Counting(ValidationException(status=400, reason="bad relation"))
    monkeypatch.setattr(engine, "_client", lambda: fake)
    for _ in range(2):
        with pytest.raises(ValidationException):
            check("user:a", "can_view", "project:1")
    assert fake.calls == 2


def test_the_cooldown_is_configurable(monkeypatch):
    monkeypatch.setenv("FGA_STORE_ID", "s")
    monkeypatch.setenv("FGA_DOWN_COOLDOWN_MS", "500")
    assert gx_auth_sdk.configure().fga_down_cooldown_ms == 500
    monkeypatch.delenv("FGA_DOWN_COOLDOWN_MS")
    assert gx_auth_sdk.configure().fga_down_cooldown_ms == 3000


# --- a failed name lookup is not retried -------------------------------------


def test_a_failed_name_lookup_is_final():
    retry = engine._Retry(total=3, redirect=0)
    error = urllib3.exceptions.NameResolutionError(
        "openfga", None, socket.gaierror("Name or service not known")
    )
    with pytest.raises(urllib3.exceptions.MaxRetryError):
        retry.increment(method="POST", url="/stores/x/check", error=error)


def test_other_connection_errors_are_still_retried():
    retry = engine._Retry(total=1, redirect=0)
    error = urllib3.exceptions.NewConnectionError(None, "refused")
    retried = retry.increment(method="POST", url="/stores/x/check", error=error)
    assert retried.total == 0


# --- the limits hold whatever the engine, or a proxy in front of it, says ------


@pytest.fixture
def erroring_engine(monkeypatch, sdk_config):
    """An engine that gives every request the same error answer."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            server.requests += 1
            self.send_response(server.status)
            for name, value in server.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"<html>not JSON</html>")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.status, server.headers = 0, 503, {}
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    _use(
        monkeypatch,
        dataclasses.replace(
            sdk_config,
            fga_api_url=f"http://127.0.0.1:{server.server_port}",
            fga_store_id=ULID,
        ),
    )
    yield server
    server.shutdown()
    server.server_close()


def test_a_retry_after_header_cannot_stretch_the_wait(erroring_engine):
    erroring_engine.headers = {"Retry-After": formatdate(time.time() + 60, usegmt=True)}
    start = time.monotonic()
    with pytest.raises(EngineUnavailable):
        check("user:a", "can_view", "project:1")
    assert time.monotonic() - start < 3
    assert erroring_engine.requests == 2  # the default single retry


def test_an_error_page_that_is_not_json_is_an_outage(erroring_engine):
    erroring_engine.status = 500
    with pytest.raises(EngineUnavailable):
        check("user:a", "can_view", "project:1")


def test_a_very_short_timeout_is_not_read_as_seconds(monkeypatch, sdk_config):
    """The OpenFGA SDK takes a timeout of 100 or less to be in seconds."""
    _use(monkeypatch, dataclasses.replace(sdk_config, fga_timeout_ms=50))
    assert engine._configuration().timeout_millisec == 101
