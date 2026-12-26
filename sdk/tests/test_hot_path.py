"""SDK 0.3.0's hot path: one reused client, short timeouts, typed failures."""

import dataclasses
import socket
import threading
import time

import gx_auth_sdk
import gx_auth_sdk.config as config_mod
import pytest
import urllib3
from gx_auth_sdk import EngineUnavailable, ListTruncated, check, list_objects
from gx_auth_sdk import client as engine
from openfga_sdk import ListObjectsResponse
from openfga_sdk.exceptions import (
    ApiException,
    RateLimitExceededError,
    ServiceException,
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
        assert cfg.retry_params.max_retry == 1
        assert cfg.retries == 1  # urllib3 connection retries, not its default 3

    def test_configurable(self, monkeypatch, sdk_config):
        _use(monkeypatch, dataclasses.replace(sdk_config, fga_timeout_ms=750, fga_max_retries=0))
        cfg = engine._configuration()
        assert cfg.timeout_millisec == 750
        assert cfg.retry_params.max_retry == 0
        assert cfg.retries == 0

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
