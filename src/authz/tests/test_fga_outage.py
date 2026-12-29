"""An engine that is slow, unreachable or erroring: deny within seconds.

These run the real OpenFGA client against real sockets. Only the engine's side
of the connection is simulated.
"""

import json
import socket
import threading
import time
from contextlib import contextmanager
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import urllib3

from accounts.models import APIKey
from authz.models import GrantAudit
from authz.services import fga, grants
from registry import services
from registry.models import Project, RegistryAudit

ALICE = "user:cognito-sub-alice"
REL = fga.Relationship(user="user:bob", relation="viewer", object="project:1")

#: Generous for a slow CI machine, and far below the client's own default of
#: five minutes per try.
BOUND_S = 3


@contextmanager
def answers_within(seconds):
    start = time.monotonic()
    yield
    assert time.monotonic() - start < seconds


@pytest.fixture(autouse=True)
def _limits(settings):
    settings.FGA_STORE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    settings.FGA_MODEL_ID = ""
    settings.FGA_TIMEOUT_MS = 300
    settings.FGA_MAX_RETRIES = 1


@pytest.fixture
def unreachable(settings):
    """Nothing listens on the engine's port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        settings.FGA_API_URL = f"http://127.0.0.1:{sock.getsockname()[1]}"


@pytest.fixture
def slow(settings):
    """The engine accepts connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as sock:
        settings.FGA_API_URL = f"http://127.0.0.1:{sock.getsockname()[1]}"
        yield


@pytest.fixture
def engine(settings):
    """An engine that answers with `engine.replies` in turn, repeating the last."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep connections open, as OpenFGA does

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            server.ports.add(self.client_address[1])
            server.requests += 1
            status, headers, body = (
                server.replies.pop(0) if len(server.replies) > 1 else server.replies[0]
            )
            self.send_response(status)
            for name, value in {"Content-Type": "application/json", **headers}.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    server.ports, server.requests, server.replies = set(), 0, [ALLOW]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    settings.FGA_API_URL = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


ALLOW = (200, {}, json.dumps({"allowed": True}).encode())
BUSY = (503, {}, b'{"code": "unavailable", "message": "busy"}')


@pytest.fixture(params=["unreachable", "slow"])
def outage(request):
    request.getfixturevalue(request.param)
    return request.param


# --- the wrapper -------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: fga.check(ALICE, "can_view", "project:1"),
        lambda: fga.list_objects(ALICE, "can_view", "project"),
        lambda: fga.write_tuple(REL),
        lambda: fga.delete_tuple(REL),
        lambda: fga.write_tuples(writes=[REL]),
    ],
    ids=["check", "list_objects", "write_tuple", "delete_tuple", "write_tuples"],
)
def test_every_call_gives_up_in_time(outage, call):
    with answers_within(BOUND_S), pytest.raises(fga.EngineUnavailable) as info:
        call()
    assert info.value.maybe_processed is (outage == "slow")
    assert fga.is_unreachable(info.value)


def test_a_very_short_timeout_is_not_read_as_seconds(slow, settings):
    settings.FGA_TIMEOUT_MS = 50
    with answers_within(BOUND_S), pytest.raises(fga.EngineUnavailable):
        fga.check(ALICE, "can_view", "project:1")


def test_a_retry_after_header_cannot_stretch_the_wait(engine):
    in_a_minute = formatdate(time.time() + 60, usegmt=True)
    engine.replies = [(503, {"Retry-After": in_a_minute}, BUSY[2])]
    with answers_within(BOUND_S), pytest.raises(fga.EngineUnavailable):
        fga.check(ALICE, "can_view", "project:1")
    assert engine.requests == 2  # FGA_MAX_RETRIES is 1


def test_an_error_page_that_is_not_json_is_an_outage(engine):
    engine.replies = [(500, {"Content-Type": "text/html"}, b"<html>oops</html>")]
    with pytest.raises(fga.EngineUnavailable):
        fga.check(ALICE, "can_view", "project:1")


def test_a_brief_error_is_retried(engine):
    engine.replies = [BUSY, ALLOW]
    assert fga.check(ALICE, "can_view", "project:1") is True


def test_a_write_that_is_not_idempotent_is_not_repeated(engine):
    engine.replies = [BUSY]
    with pytest.raises(fga.EngineUnavailable) as info:
        fga.write_tuples(writes=[REL])
    assert engine.requests == 1
    assert info.value.maybe_processed is True


def test_a_refused_request_is_not_an_outage(engine):
    engine.replies = [(400, {}, b'{"code": "validation_error", "message": "no such relation"}')]
    with pytest.raises(fga.ApiException):
        fga.check(ALICE, "nope", "project:1")
    assert engine.requests == 1


def test_a_failed_name_lookup_is_final():
    error = urllib3.exceptions.NameResolutionError("openfga", None, socket.gaierror("unknown"))
    with pytest.raises(urllib3.exceptions.MaxRetryError) as info:
        fga._Retry(total=3).increment(method="POST", url="/", error=error)
    assert fga._is_unavailable(info.value)
    assert not fga._maybe_processed(info.value)


def test_calls_and_threads_share_one_connection_pool(engine):
    for _ in range(3):
        assert fga.check(ALICE, "can_view", "project:1") is True
    assert len(engine.ports) == 1  # one connection, reused

    clients = []
    threads = [threading.Thread(target=lambda: clients.append(fga._client())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(clients) == 8 and len(set(map(id, clients))) == 1


def test_a_changed_setting_rebuilds_the_client(settings):
    first = fga._client()
    settings.FGA_TIMEOUT_MS = 750
    assert fga._client() is not first


# --- the API -----------------------------------------------------------------


@pytest.fixture
def post(client, user):
    _, raw = APIKey.generate(user=user, name="test")

    def _post(path, body):
        return client.post(
            f"/api/{path}",
            data=json.dumps(body),
            content_type="application/json",
            headers={"authorization": f"Bearer {raw}"},
        )

    return _post


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("authz/check", {"user": ALICE, "relation": "can_view", "object": "project:1"}),
        ("authz/list-objects", {"user": ALICE, "relation": "can_view", "type": "project"}),
        ("authz/grants", {"subject": "user:bob", "relation": "viewer", "object": "project:1"}),
        ("registry/roots", {"name": "org.example"}),
    ],
)
def test_the_api_denies_with_503(outage, post, path, body):
    with answers_within(BOUND_S):
        resp = post(path, body)
    assert resp.status_code == 503
    assert "allowed" not in resp.json() and "objects" not in resp.json()
    assert not GrantAudit.objects.exists()  # never authorized, so never attempted


# --- the audit trail ---------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_audit_rows_stay_pending_only_when_the_write_may_have_landed(outage):
    """A timed-out write may have taken effect, so calling it `failed` could
    be false. Reconciliation settles `pending` rows from the store."""
    expected = "pending" if outage == "slow" else "failed"

    with pytest.raises(fga.EngineUnavailable):
        grants.apply(GrantAudit.Action.GRANT, REL)
    assert GrantAudit.objects.get().status == expected

    root = services.create_root("org.example")
    top, _ = services.create_project("top", "Top", root=root)
    with pytest.raises(services.EngineWriteFailed):
        services.create_project("sub", "Sub", parent=top)
    assert Project.objects.count() == 2
    assert RegistryAudit.objects.latest("created_at").status == expected
