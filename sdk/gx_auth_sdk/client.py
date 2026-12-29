"""OpenFGA decision-engine client (the hot path).

One client is built per process and reused, with short timeouts and at most one
retry (see `Config`), so an engine outage surfaces as `EngineUnavailable` within
seconds instead of hanging request workers. Services should treat that error as
a denial (fail closed) and answer 503 or similar.

Two things keep an outage cheap. A failed name lookup is not retried: when the
engine's host name does not resolve (a stopped container, say), each lookup can
take seconds, and no timeout covers it. And once the engine has failed to
answer, calls fail at once for `fga_down_cooldown_ms` instead of each waiting
again; the first call after that tries the engine for real.

The engine refusing the request as misconfigured (a missing or wrong key, an
unknown store, a store with no model) raises `EngineMisconfigured`, a kind of
`EngineUnavailable`, so callers fail closed the same way and the log says what
to fix.

Writing tuples is not part of the public API: structural tuples belong to
gx-auth, and grants go through `grant` / `revoke`. Test helpers that write
directly live in `gx_auth_sdk.testing`.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

import urllib3
from openfga_sdk import ClientConfiguration
from openfga_sdk.client.models import ClientCheckRequest, ClientListObjectsRequest
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import (
    ApiException,
    ForbiddenException,
    NotFoundException,
    RateLimitExceededError,
    ServiceException,
    UnauthorizedException,
)
from openfga_sdk.sync import OpenFgaClient

from .config import Config, get_config
from .ids import validate_object, validate_subject, validate_type

logger = logging.getLogger("gx_auth_sdk")


class EngineUnavailable(Exception):
    """The decision engine could not answer: unreachable, timed out or erroring.

    Fail closed on this: deny, and tell the caller to retry later.
    """


class EngineMisconfigured(EngineUnavailable):
    """The engine refused the request because of how this client is set up:
    a missing or wrong `FGA_API_TOKEN`, an unknown `FGA_STORE_ID`, or a store
    with no authorization model. Fail closed on it like any outage; the
    message says which setting to check."""


class ListTruncated(Exception):
    """`list_objects` reached the result cap, so the list may be incomplete.

    The engine stops at its cap without an error. A list that reaches the cap
    cannot be told apart from a cut one, so it is never returned as complete.
    List a coarser type (projects, not samples) and filter locally instead.
    """

    def __init__(self, count: int, cap: int, relation: str, type_: str):
        self.count = count
        self.cap = cap
        super().__init__(
            f"list_objects(relation={relation!r}, type={type_!r}) returned {count} "
            f"results, reaching the cap of {cap}; the list may be incomplete."
        )


@dataclass(frozen=True)
class Relationship:
    """A relationship tuple: `<relation>` links `user` to `object` (fully-qualified ids)."""

    user: str
    relation: str
    object: str


def _configuration(cfg: Config | None = None) -> ClientConfiguration:
    cfg = cfg or get_config()
    credentials = None
    if cfg.fga_api_token:
        credentials = Credentials(
            method="api_token",
            configuration=CredentialConfiguration(api_token=cfg.fga_api_token),
        )
    config = ClientConfiguration(
        api_url=cfg.fga_api_url,
        store_id=cfg.fga_store_id,
        credentials=credentials,
        # The OpenFGA SDK reads values of 100 or less as seconds, not milliseconds.
        timeout_millisec=max(cfg.fga_timeout_ms, 101),
        # Its own retry loop is off: it sleeps for as long as a dated Retry-After
        # header asks, up to 30 minutes. `_call` retries 429 and 5xx instead.
        retry_params=RetryParams(max_retry=0, min_wait_in_ms=100),
    )
    # Connection failures are retried a layer below, by urllib3 (default 3).
    config.retries = _Retry(total=cfg.fga_max_retries, redirect=0)
    return config


class _Retry(urllib3.util.Retry):
    """urllib3's retry policy, except that a failed name lookup is final.

    A host name that does not resolve now will not resolve a moment later,
    and each lookup can take seconds with no timeout to cut it short.
    """

    def increment(
        self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None
    ):
        if isinstance(error, urllib3.exceptions.NameResolutionError):
            raise urllib3.exceptions.MaxRetryError(_pool, url, error) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)


_lock = threading.Lock()
_shared: tuple[Config, OpenFgaClient] | None = None


def _client() -> OpenFgaClient:
    """The process's one engine client, rebuilt only when the config changes."""
    global _shared
    cfg = get_config()
    with _lock:
        if _shared is None or _shared[0] is not cfg:
            _shared = (cfg, OpenFgaClient(_configuration(cfg)))
        return _shared[1]


#: monotonic time until which the engine is treated as down without asking it.
_down_until = 0.0


def reset_client() -> None:
    """Drop the shared client and forget any outage (after a fork, or in tests)."""
    global _shared, _down_until
    with _lock:
        _shared = None
        _down_until = 0.0


#: Engine error codes that mean this client is pointed at the wrong store, or
#: at one with no model, rather than that the request itself is wrong.
_MISCONFIGURED_CODES = {
    "latest_authorization_model_not_found",
    "authorization_model_not_found",
    "store_id_not_found",
}


def _is_unavailable(exc: Exception) -> bool:
    if isinstance(exc, ServiceException | RateLimitExceededError):
        return True  # 5xx or 429 after the retry
    if isinstance(exc, ApiException):
        return getattr(exc, "status", None) == 0
    # JSONDecodeError: an error page from something in front of the engine.
    return isinstance(exc, urllib3.exceptions.HTTPError | OSError | json.JSONDecodeError)


def _misconfiguration(exc: Exception) -> str | None:
    """What to fix, if the engine refused because of this client's settings."""
    if isinstance(exc, UnauthorizedException | ForbiddenException):
        return "the engine refused the key: check FGA_API_TOKEN"
    if isinstance(exc, NotFoundException):
        return "the engine has no such store: check FGA_STORE_ID"
    if isinstance(exc, ApiException) and _error_code(exc) in _MISCONFIGURED_CODES:
        return "no such store, or it has no authorization model: check FGA_STORE_ID"
    return None


def _error_code(exc: ApiException) -> str | None:
    """The engine's error code, from the parsed answer or else its raw body."""
    code = getattr(exc, "code", None)
    if code:
        return code
    body = getattr(exc, "body", None) or b""
    text = body.decode(errors="replace") if isinstance(body, bytes) else str(body)
    return next((c for c in _MISCONFIGURED_CODES if c in text), None)


#: Worth asking again at once: an error answer, or a kept-alive connection that
#: the engine closed. Not a timeout, which has already used up the wait.
_TRANSIENT = (ServiceException, RateLimitExceededError, urllib3.exceptions.ProtocolError)


def _with_retries(fn):
    retries = get_config().fga_max_retries
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except _TRANSIENT:
            time.sleep(0.1 * attempt)
    return fn()


def _call(what: str, fn):
    global _down_until
    now = time.monotonic()
    if now < _down_until:
        raise EngineUnavailable(
            f"OpenFGA {what} skipped: the engine failed to answer moments ago; "
            f"trying again in {(_down_until - now):.1f} s."
        )
    try:
        result = _with_retries(fn)
    except Exception as exc:
        hint = _misconfiguration(exc)
        if hint is None and not _is_unavailable(exc):
            raise  # a bad request is a bug in the caller, not an outage
        _down_until = time.monotonic() + get_config().fga_down_cooldown_ms / 1000
        if hint is not None:
            logger.error("OpenFGA %s refused: %s (%s)", what, hint, exc)
            raise EngineMisconfigured(f"OpenFGA {what} refused: {hint}. ({exc})") from exc
        logger.warning("OpenFGA %s failed: %s", what, exc)
        raise EngineUnavailable(f"OpenFGA {what} failed: {exc}") from exc
    _down_until = 0.0
    return result


def check(user: str, relation: str, obj: str, context: dict | None = None) -> bool:
    """Return whether `user` has `relation` on `obj`.

    Raises `ValueError` on a malformed id rather than letting the engine answer
    a meaningless question with a plain `False` (see `ids`), and
    `EngineUnavailable` when the engine cannot answer.
    """
    validate_subject(user, "check() user")
    validate_object(obj, "check() object")
    req = ClientCheckRequest(user=user, relation=relation, object=obj, context=context or None)
    resp = _call("check", lambda: _client().check(req))
    return bool(resp.allowed)


def list_objects(user: str, relation: str, type_: str) -> list[str]:
    """Return fully-qualified object ids (e.g. "project:1") the user has `relation` on.

    This returns every matching id in the shared store; callers resolve only the
    ids they own. Raises `ListTruncated` when the result reaches the configured
    cap, and `EngineUnavailable` when the engine cannot answer.
    """
    validate_subject(user, "list_objects() user")
    validate_type(type_, "list_objects() type")
    req = ClientListObjectsRequest(user=user, relation=relation, type=type_)
    start = time.monotonic()
    resp = _call("list_objects", lambda: _client().list_objects(req))
    objects = list(resp.objects)
    cap = get_config().fga_list_max_results
    # The engine also stops at a deadline (3 s by default) without an error,
    # which no count can reveal; the log line lets a short answer be spotted.
    logger.debug(
        "list_objects %s %s %s -> %d results in %.0f ms",
        user,
        relation,
        type_,
        len(objects),
        (time.monotonic() - start) * 1000,
    )
    if cap and len(objects) >= cap:
        raise ListTruncated(len(objects), cap, relation, type_)
    return objects
