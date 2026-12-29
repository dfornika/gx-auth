"""Thin wrapper around the OpenFGA Python SDK.

This is the ONE place the rest of gx-auth (and, over HTTP, the sibling services)
talk to the decision engine. Keeping it thin means the engine stays swappable
(see ADR 0001) and there is a single spot to adjust for SDK version changes.

NOTE: the openfga-sdk surface should be confirmed against the pinned version on
first `uv sync`; the calls below target the >=0.9 sync client.

Decisions and writes share one client per process, with short timeouts and at
most one retry (`FGA_TIMEOUT_MS`, `FGA_MAX_RETRIES`). When the engine cannot
answer they raise `EngineUnavailable`, which the API turns into a 503: an
outage denies within seconds and never allows. The consumer SDK
(`sdk/gx_auth_sdk/client.py`) follows the same rules; it is a separate package,
so the few lines they have in common are repeated rather than shared.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import urllib3
from django.conf import settings
from openfga_sdk import (
    ClientConfiguration,
    ConsistencyPreference,
    FgaObject,
    ReadRequestTupleKey,
    UserTypeFilter,
)
from openfga_sdk.client.models import (
    ClientCheckRequest,
    ClientExpandRequest,
    ClientListObjectsRequest,
    ClientTuple,
    ClientWriteRequest,
)

# `ClientListUsersRequest` is NOT re-exported from openfga_sdk.client.models in
# 0.10.4 (only the non-Client `ListUsersRequest` is) — import it from the submodule.
from openfga_sdk.client.models.list_users_request import ClientListUsersRequest
from openfga_sdk.client.models.write_conflict_opts import (
    ClientWriteRequestOnDuplicateWrites,
    ClientWriteRequestOnMissingDeletes,
    ConflictOptions,
)
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import ApiException, RateLimitExceededError, ServiceException
from openfga_sdk.sync import OpenFgaClient

logger = logging.getLogger(__name__)


class EngineUnavailable(Exception):
    """The engine could not answer: unreachable, timed out or erroring.

    Fail closed on this: it is never an answer, least of all a yes.
    """

    def __init__(self, message: str, *, maybe_processed: bool = False):
        super().__init__(message)
        #: The request may have reached the engine, so a write may have taken
        #: effect. False when it certainly did not (no connection was made).
        self.maybe_processed = maybe_processed


def _credentials() -> Credentials | None:
    """The engine's preshared key as bearer credentials, or None when unset."""
    if not settings.FGA_API_TOKEN:
        return None
    return Credentials(
        method="api_token",
        configuration=CredentialConfiguration(api_token=settings.FGA_API_TOKEN),
    )


def _new_client(timeout_ms: int, connection_retries: int | urllib3.util.Retry) -> OpenFgaClient:
    """The single place a client is built."""
    config = ClientConfiguration(
        api_url=settings.FGA_API_URL,
        store_id=settings.FGA_STORE_ID or None,
        authorization_model_id=settings.FGA_MODEL_ID or None,
        credentials=_credentials(),
        # The SDK reads values of 100 or less as seconds, not milliseconds.
        timeout_millisec=max(timeout_ms, 101),
        # The SDK's own retry loop is off: it sleeps for as long as a dated
        # Retry-After header asks, up to 30 minutes. `_call` retries instead.
        retry_params=RetryParams(max_retry=0, min_wait_in_ms=100),
    )
    # Connection failures are retried a layer below, by urllib3 (default 3);
    # sync/rest.py forwards this attribute to the PoolManager.
    config.retries = connection_retries
    return OpenFgaClient(config)


class _Retry(urllib3.util.Retry):
    """urllib3's retry policy, except that a failed name lookup is final.

    Each lookup can take seconds, and no timeout cuts it short.
    """

    def increment(
        self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None
    ):
        if isinstance(error, urllib3.exceptions.NameResolutionError):
            raise urllib3.exceptions.MaxRetryError(_pool, url, error) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)


_lock = threading.Lock()
_shared: tuple[tuple, OpenFgaClient] | None = None


def _client() -> OpenFgaClient:
    """The process's one client for decisions and writes — tests patch this.

    Safe to share between threads: its urllib3 pool is. Rebuilt when a setting
    changes, and after a fork, so two processes never share a socket. Never
    closed, since another thread may be using it.
    """
    global _shared
    key = (
        os.getpid(),
        settings.FGA_API_URL,
        settings.FGA_STORE_ID,
        settings.FGA_MODEL_ID,
        settings.FGA_API_TOKEN,
        settings.FGA_TIMEOUT_MS,
        settings.FGA_MAX_RETRIES,
    )
    with _lock:
        if _shared is None or _shared[0] != key:
            retries = _Retry(total=settings.FGA_MAX_RETRIES, redirect=0)
            _shared = (key, _new_client(settings.FGA_TIMEOUT_MS, retries))
        return _shared[1]


def _inspect_client() -> OpenFgaClient:
    """Client for the read-only inspector, which has its own timeout and never
    retries: a person is waiting for the page, and can reload it."""
    return _new_client(settings.FGA_INSPECTOR_TIMEOUT_MS, connection_retries=0)


#: Worth asking again at once: an error answer, or a kept-alive connection that
#: the engine closed. Not a timeout, which has already used up the wait.
_TRANSIENT = (ServiceException, RateLimitExceededError, urllib3.exceptions.ProtocolError)


def _call[T](what: str, fn: Callable[[], T], *, retry: bool = True) -> T:
    """Run one engine call, raising `EngineUnavailable` if it gets no answer.

    `retry=False` is for a write that is not safe to repeat. Errors about the
    request itself (a bad relation, say) pass through: they are bugs, not
    outages.
    """
    attempts = 1 + (settings.FGA_MAX_RETRIES if retry else 0)
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt < attempts and isinstance(exc, _TRANSIENT):
                time.sleep(0.1 * attempt)
                continue
            if not _is_unavailable(exc):
                raise
            logger.warning("OpenFGA %s failed: %s", what, exc)
            raise EngineUnavailable(
                f"OpenFGA {what} failed: {exc}", maybe_processed=_maybe_processed(exc)
            ) from exc
    raise AssertionError("unreachable")  # the last attempt returns or raises


def _is_unavailable(exc: Exception) -> bool:
    if isinstance(exc, ServiceException | RateLimitExceededError):
        return True
    if isinstance(exc, ApiException):
        return exc.status == 0
    # JSONDecodeError: an error page from something in front of the engine.
    return isinstance(exc, urllib3.exceptions.HTTPError | OSError | json.JSONDecodeError)


def _maybe_processed(exc: Exception) -> bool:
    if isinstance(exc, RateLimitExceededError):
        return False
    cause = exc.reason if isinstance(exc, urllib3.exceptions.MaxRetryError) else exc
    return not isinstance(
        cause, urllib3.exceptions.NewConnectionError | urllib3.exceptions.ConnectTimeoutError
    )


def is_unreachable(exc: Exception) -> bool:
    """Whether `exc` means the engine could not be reached at all.

    Transport failures escape the SDK as raw urllib3 errors with no `status`,
    rather than as `ApiException(status=0)` — so the obvious check is not enough.
    Lives here because recognising the engine's failure modes is the wrapper's
    job, not its callers'.
    """
    if isinstance(exc, EngineUnavailable):
        exc = exc.__cause__ or exc
    if getattr(exc, "status", None) == 0:
        return True
    if isinstance(exc, OSError):
        return True
    return type(exc).__module__.split(".")[0] == "urllib3"


@dataclass(frozen=True)
class Relationship:
    """A single relationship tuple: `<relation>` links `user` to `object`.

    `user` / `object` are fully-qualified FGA ids, e.g. "user:abc",
    "project:42", or a userset like "group:lab-x#member".
    """

    user: str
    relation: str
    object: str


def check(
    user: str,
    relation: str,
    obj: str,
    *,
    context: dict | None = None,
    contextual_tuples: list[Relationship] | None = None,
    higher_consistency: bool = False,
) -> bool:
    """Return whether `user` has `relation` on `obj`.

    `context` supplies condition parameters (e.g. {"required_level": 3}).
    `contextual_tuples` assert not-yet-persisted relationships for
    read-after-write flows (see docs/003-integration-and-sync.md).
    `higher_consistency` asks the engine to bypass its caches, so a tuple
    deleted a moment ago cannot still answer True. It costs latency, so use it
    for security-sensitive decisions only, not globally (docs/003).

    Raises `EngineUnavailable`, within seconds, when the engine cannot answer.
    """
    ctx_tuples = [
        ClientTuple(user=t.user, relation=t.relation, object=t.object)
        for t in (contextual_tuples or [])
    ]
    body = ClientCheckRequest(
        user=user,
        relation=relation,
        object=obj,
        context=context or None,
        contextual_tuples=ctx_tuples or None,
    )
    options = (
        {"consistency": ConsistencyPreference.HIGHER_CONSISTENCY} if higher_consistency else None
    )
    resp = _call("check", lambda: _client().check(body, options=options))
    return bool(resp.allowed)


def list_objects(user: str, relation: str, type_: str, *, context: dict | None = None) -> list[str]:
    """Return the ids of objects of `type_` on which `user` has `relation`.

    Heavier than `check`; watch performance at scale (docs/003). Raises
    `EngineUnavailable` like `check`.
    """
    body = ClientListObjectsRequest(
        user=user, relation=relation, type=type_, context=context or None
    )
    resp = _call("list_objects", lambda: _client().list_objects(body))
    return list(resp.objects)


#: Grants and revokes are idempotent: writing a tuple that already exists, or
#: deleting one that is already gone, succeeds and changes nothing. A caller
#: that retries, or a consuming service that re-applies the roles it records,
#: would otherwise get an engine error for asking for what is already true.
_IDEMPOTENT = {
    "conflict": ConflictOptions(
        on_duplicate_writes=ClientWriteRequestOnDuplicateWrites.IGNORE,
        on_missing_deletes=ClientWriteRequestOnMissingDeletes.IGNORE,
    )
}


def write_tuple(rel: Relationship) -> None:
    """Write one tuple; a tuple that already exists is left as it is."""
    body = ClientWriteRequest(
        writes=[ClientTuple(user=rel.user, relation=rel.relation, object=rel.object)]
    )
    _call("write", lambda: _client().write(body, options=_IDEMPOTENT))


def delete_tuple(rel: Relationship) -> None:
    """Delete one tuple; a tuple that is already gone is not an error."""
    body = ClientWriteRequest(
        deletes=[ClientTuple(user=rel.user, relation=rel.relation, object=rel.object)]
    )
    _call("write", lambda: _client().write(body, options=_IDEMPOTENT))


def write_tuples(
    writes: list[Relationship] | None = None, deletes: list[Relationship] | None = None
) -> None:
    """Write and delete tuples in one request, which the engine applies all or nothing."""
    writes, deletes = list(writes or []), list(deletes or [])
    if not writes and not deletes:
        return
    body = ClientWriteRequest(
        writes=[ClientTuple(user=r.user, relation=r.relation, object=r.object) for r in writes]
        or None,
        deletes=[ClientTuple(user=r.user, relation=r.relation, object=r.object) for r in deletes]
        or None,
    )
    # Not idempotent: if the first try landed, a second would be refused.
    _call("write", lambda: _client().write(body), retry=False)


# --- Read-only inspection ---------------------------------------------------
#
# Everything below is used by the admin inspector (authz/services/inspector.py).
# Each function maps 1:1 onto a single engine call; orchestration (recursion,
# scanning, budgets) belongs in `inspector`, not here. SDK objects never cross
# this boundary — callers get the plain dataclasses defined below.


@dataclass(frozen=True)
class StoredTuple:
    """A tuple as it exists in the store, with the engine's write timestamp."""

    user: str
    relation: str
    object: str
    timestamp: datetime | None = None

    @property
    def object_type(self) -> str:
        return self.object.partition(":")[0]

    @property
    def object_id(self) -> str:
        return self.object.partition(":")[2]


@dataclass(frozen=True)
class TuplePage:
    tuples: tuple[StoredTuple, ...] = ()
    continuation_token: str = ""  # "" == no further pages


@dataclass(frozen=True)
class ExpandNode:
    """One node of OpenFGA's UsersetTree, translated to an engine-agnostic shape.

    `kind` is one of: union, intersection, difference, users, computed,
    tuple_to_userset, empty — plus `repeat` and `truncated`, which `inspector`
    synthesises during recursion.
    """

    label: str = ""
    kind: str = "empty"
    users: tuple[str, ...] = ()  # kind == "users"
    target: str = ""  # "object#relation" — kind in {computed, truncated, repeat}
    via: str = ""  # tupleset, e.g. "project:demo-sub#parent"
    children: tuple[ExpandNode, ...] = ()

    @property
    def target_object(self) -> str:
        return self.target.partition("#")[0]

    @property
    def target_relation(self) -> str:
        return self.target.partition("#")[2]


@dataclass(frozen=True)
class RelationInfo:
    name: str
    #: True when the relation has directly-related user types, i.e. it can be
    #: written as a tuple. Computed relations (`can_view` and friends) are False
    #: and are never rows in the store.
    directly_assignable: bool


@dataclass(frozen=True)
class TypeInfo:
    name: str
    relations: tuple[RelationInfo, ...] = ()

    @property
    def storable_relations(self) -> tuple[str, ...]:
        return tuple(r.name for r in self.relations if r.directly_assignable)


@dataclass(frozen=True)
class ModelSummary:
    id: str = ""
    types: tuple[TypeInfo, ...] = ()


def read_tuples(
    *,
    user: str | None = None,
    relation: str | None = None,
    obj: str | None = None,
    page_size: int = 50,
    continuation_token: str | None = None,
) -> TuplePage:
    """Read stored tuples, optionally filtered.

    The engine's filter rules are narrow — it rejects a tuple_key unless the
    object *type* is given AND at least one of the object id / user is non-empty.
    Passing every filter as None omits the tuple_key entirely and reads the whole
    store. Blank filters must therefore be None, never "": an empty string is
    sent to the server and rejected. `inspector.query_tuples` owns working
    around these rules; this function just reports what the engine says.
    """
    body = ReadRequestTupleKey(
        user=user or None,
        relation=relation or None,
        object=obj or None,
    )
    # Fresh dict every call: OpenFgaClient.read() *pops* page_size and
    # continuation_token out of whatever dict it is handed.
    options: dict = {"page_size": page_size}
    if continuation_token:
        options["continuation_token"] = continuation_token

    with _inspect_client() as fga:
        resp = fga.read(body, options)

    return TuplePage(
        tuples=tuple(
            StoredTuple(
                user=t.key.user,
                relation=t.key.relation,
                object=t.key.object,
                timestamp=t.timestamp,
            )
            for t in (resp.tuples or [])
        ),
        continuation_token=resp.continuation_token or "",
    )


def expand(obj: str, relation: str) -> ExpandNode:
    """Expand one `object#relation` into its userset tree — exactly one call.

    The tree is not transitively resolved: a `tuple_to_userset` node names the
    usersets to follow but does not follow them. `inspector.expand_recursive`
    does the walking.
    """
    with _inspect_client() as fga:
        resp = fga.expand(ClientExpandRequest(relation=relation, object=obj))
    return _to_node(resp.tree.root if resp.tree else None)


def list_users(obj: str, relation: str, *, user_types: tuple[str, ...] = ("user",)) -> list[str]:
    """Return the subjects that hold `relation` on `obj`, per the engine.

    Used instead of folding `expand`'s tree: a union of the tree's user leaves is
    wrong under intersection/difference, and computing it here would reimplement
    decision logic that belongs in the engine.
    """
    obj_type, _, obj_id = obj.partition(":")
    with _inspect_client() as fga:
        resp = fga.list_users(
            ClientListUsersRequest(
                object=FgaObject(type=obj_type, id=obj_id),
                relation=relation,
                user_filters=[UserTypeFilter(type=t) for t in user_types],
            )
        )
    return [_format_user(u) for u in (resp.users or [])]


def read_model() -> ModelSummary:
    """The authorization model currently in force for this store."""
    with _inspect_client() as fga:
        # read_authorization_model() requires a configured id; when FGA_MODEL_ID
        # is blank the store's latest model is the one being used.
        resp = (
            fga.read_authorization_model()
            if settings.FGA_MODEL_ID
            else fga.read_latest_authorization_model()
        )
    return _to_model_summary(resp.authorization_model)


def latest_model_id() -> str:
    """Id of the newest model in the store, for drift display against a pin."""
    with _inspect_client() as fga:
        resp = fga.read_latest_authorization_model()
    return getattr(resp.authorization_model, "id", "") or ""


# --- SDK -> dataclass translation -------------------------------------------


def _format_user(u) -> str:
    if getattr(u, "object", None) is not None:
        return f"{u.object.type}:{u.object.id}"
    if getattr(u, "wildcard", None) is not None:
        return f"{u.wildcard.type}:*"
    us = getattr(u, "userset", None)
    if us is not None:
        return f"{us.type}:{us.id}#{us.relation}"
    return str(u)


def _to_node(node) -> ExpandNode:
    """Translate an SDK `Node` into an `ExpandNode`. Total: never raises.

    `node.name` is display-only — union children repeat their parent's name, so
    never branch on it.
    """
    if node is None:
        return ExpandNode(kind="empty")

    label = node.name or ""

    if node.union is not None:
        return ExpandNode(
            label=label,
            kind="union",
            children=tuple(_to_node(n) for n in (node.union.nodes or [])),
        )
    if node.intersection is not None:
        return ExpandNode(
            label=label,
            kind="intersection",
            children=tuple(_to_node(n) for n in (node.intersection.nodes or [])),
        )
    if node.difference is not None:
        return ExpandNode(
            label=label,
            kind="difference",
            children=(
                _to_node(node.difference.base),
                _to_node(node.difference.subtract),
            ),
        )

    leaf = node.leaf
    if leaf is not None:
        if leaf.users is not None:
            # May legitimately be empty, e.g. a project with no direct admins.
            return ExpandNode(label=label, kind="users", users=tuple(leaf.users.users or ()))
        if leaf.computed is not None:
            return ExpandNode(label=label, kind="computed", target=leaf.computed.userset or "")
        ttu = leaf.tuple_to_userset
        if ttu is not None:
            # The engine has already resolved the tupleset, so `computed` names
            # the usersets to follow next.
            return ExpandNode(
                label=label,
                kind="tuple_to_userset",
                via=ttu.tupleset or "",
                children=tuple(
                    ExpandNode(label=c.userset or "", kind="computed", target=c.userset or "")
                    for c in (ttu.computed or [])
                ),
            )

    return ExpandNode(label=label, kind="empty")


def _to_model_summary(am) -> ModelSummary:
    if am is None:
        return ModelSummary()

    types = []
    for td in sorted(am.type_definitions or [], key=lambda t: t.type):
        meta_rels = {}
        if td.metadata is not None and td.metadata.relations:
            meta_rels = td.metadata.relations
        relations = tuple(
            RelationInfo(
                name=name,
                directly_assignable=bool(
                    getattr(meta_rels.get(name), "directly_related_user_types", None)
                ),
            )
            for name in sorted((td.relations or {}).keys())
        )
        types.append(TypeInfo(name=td.type, relations=relations))

    return ModelSummary(id=am.id or "", types=tuple(types))
