"""OpenFGA decision-engine client (the hot path).

One client is built per process and reused, with short timeouts and at most one
retry (see `Config`), so an engine outage surfaces as `EngineUnavailable` within
seconds instead of hanging request workers. Services should treat that error as
a denial (fail closed) and answer 503 or similar.

Writing tuples is not part of the public API: structural tuples belong to
gx-auth, and grants go through `grant` / `revoke`. Test helpers that write
directly live in `gx_auth_sdk.testing`.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import urllib3
from openfga_sdk import ClientConfiguration
from openfga_sdk.client.models import ClientCheckRequest, ClientListObjectsRequest
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import ApiException, RateLimitExceededError, ServiceException
from openfga_sdk.sync import OpenFgaClient

from .config import Config, get_config
from .ids import validate_object, validate_subject, validate_type

logger = logging.getLogger("gx_auth_sdk")


class EngineUnavailable(Exception):
    """The decision engine could not answer: unreachable, timed out or erroring.

    Fail closed on this: deny, and tell the caller to retry later.
    """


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
        timeout_millisec=cfg.fga_timeout_ms,
        # The SDK's own loop retries 429 and 5xx answers.
        retry_params=RetryParams(max_retry=cfg.fga_max_retries, min_wait_in_ms=100),
    )
    # Connection failures are retried a layer below, by urllib3 (default 3).
    config.retries = cfg.fga_max_retries
    return config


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


def reset_client() -> None:
    """Drop the shared client (after a fork, or in tests)."""
    global _shared
    with _lock:
        _shared = None


def _is_unavailable(exc: Exception) -> bool:
    if isinstance(exc, ServiceException | RateLimitExceededError):
        return True  # 5xx or 429 after the retry
    if isinstance(exc, ApiException):
        return getattr(exc, "status", None) == 0
    return isinstance(exc, urllib3.exceptions.HTTPError | OSError)


def _call(what: str, fn):
    try:
        return fn()
    except Exception as exc:
        if _is_unavailable(exc):
            raise EngineUnavailable(f"OpenFGA {what} failed: {exc}") from exc
        raise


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
