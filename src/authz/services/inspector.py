"""Orchestration for the read-only admin inspector.

`fga.py` stays 1:1 with engine calls so the engine remains swappable; everything
that needs *several* calls — recursive expansion, scanning around the engine's
filter limits, comparing the registry's project tree with the store — lives
here. This module talks to `fga` (and the registry) only, and never imports
`openfga_sdk`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from django.conf import settings

from registry import reconcile
from registry.models import Project
from registry.reconcile import Drift

from . import fga
from .fga import ExpandNode, ModelSummary, StoredTuple

# Recursive expand budgets. `can_view` on a sample two projects deep already
# costs ~8 calls across 4 levels, so a smaller depth would truncate exactly the
# inheritance the page exists to show.
MAX_DEPTH = 6
MAX_NODES = 100

# Scan mode: the engine cannot filter by relation alone (or by object type
# without an id or user), so those queries read pages and filter here.
SCAN_PAGE_SIZE = 100
SCAN_MAX_TUPLES = 1000


# --- Store status -----------------------------------------------------------


@dataclass(frozen=True)
class StoreStatus:
    """Header strip shown on every inspector page."""

    api_url: str = ""
    store_id: str = ""
    model_id: str = ""
    pinned: bool = False
    latest_model_id: str = ""
    error: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.store_id)

    @property
    def stale_pin(self) -> bool:
        """A pinned FGA_MODEL_ID that is no longer the store's newest model."""
        return bool(
            self.pinned
            and self.model_id
            and self.latest_model_id
            and self.model_id != self.latest_model_id
        )


def store_status() -> StoreStatus:
    """Describe the engine connection. Never raises — errors become `error`."""
    pinned = bool(settings.FGA_MODEL_ID)
    base = StoreStatus(
        api_url=settings.FGA_API_URL,
        store_id=settings.FGA_STORE_ID,
        pinned=pinned,
    )
    if not base.configured:
        return base
    try:
        model = fga.read_model()
        # When nothing is pinned the active model *is* the latest, so the second
        # call is only worth making to detect a stale pin.
        latest = fga.latest_model_id() if pinned else model.id
        return replace(base, model_id=model.id, latest_model_id=latest)
    except Exception as exc:  # surfaced in the strip, never a 500
        return replace(base, error=describe_error(exc))


def describe_error(exc: Exception) -> str:
    """Human-readable one-liner for an engine failure.

    Lives here so views can catch plain `Exception` and never import the SDK.
    """
    if fga.is_unreachable(exc):
        return (
            f"cannot reach OpenFGA at {settings.FGA_API_URL} — "
            f"{getattr(exc, 'reason', None) or exc}. Is the engine running?"
        )
    return f"{type(exc).__name__}: {exc}"


# --- Model-driven form choices ----------------------------------------------


def model_choices() -> tuple[ModelSummary, tuple[str, ...], tuple[str, ...]]:
    """(model, object types, storable relations) read from the *active* model.

    Sourced live rather than from `fga/model.fga` on disk: the store's active
    model is what the engine actually answers with, and the two can drift. Only
    directly-assignable relations are offered — computed ones (`can_view` and
    friends) are never rows in the store, so filtering by them always returns
    nothing.
    """
    model = fga.read_model()
    types = tuple(t.name for t in model.types if t.name != "user")
    relations = sorted({r for t in model.types for r in t.storable_relations})
    return model, types, tuple(relations)


# --- Tuple querying (with scan fallback) ------------------------------------


@dataclass(frozen=True)
class TupleQueryResult:
    tuples: tuple[StoredTuple, ...] = ()
    continuation_token: str = ""
    scanned: bool = False
    scanned_count: int = 0
    scan_capped: bool = False


def engine_can_filter(
    *, object_type: str = "", object_id: str = "", user: str = "", relation: str = ""
) -> bool:
    """Whether the engine will accept this filter combination.

    Its rule, verbatim from a 400: *"the object type field is required and both
    the object id and user cannot be empty"*. Relation may be added to any
    otherwise-valid combination, but is never sufficient on its own.
    """
    if not any((object_type, object_id, user, relation)):
        return True  # no tuple_key at all -> read the whole store
    if not object_type:
        return False
    return bool(object_id or user)


def query_tuples(
    *,
    object_type: str = "",
    object_id: str = "",
    relation: str = "",
    user: str = "",
    page_size: int = 50,
    continuation_token: str = "",
    max_scan: int = SCAN_MAX_TUPLES,
) -> TupleQueryResult:
    """Filtered tuples, pushing the filter to the engine when it will take it.

    When it won't, read pages and filter here, reporting how many tuples were
    scanned so the page can say so plainly. Scans are not paginated — every
    match within the scan cap is returned at once.
    """
    if engine_can_filter(
        object_type=object_type, object_id=object_id, user=user, relation=relation
    ):
        obj = f"{object_type}:{object_id}" if object_type else None
        page = fga.read_tuples(
            user=user or None,
            relation=relation or None,
            obj=obj,
            page_size=page_size,
            continuation_token=continuation_token or None,
        )
        return TupleQueryResult(tuples=page.tuples, continuation_token=page.continuation_token)

    matched: list[StoredTuple] = []
    scanned = 0
    capped = False
    token: str | None = None
    while True:
        page = fga.read_tuples(page_size=SCAN_PAGE_SIZE, continuation_token=token)
        scanned += len(page.tuples)
        matched.extend(
            t for t in page.tuples if _matches(t, object_type, object_id, relation, user)
        )
        token = page.continuation_token
        if not token or not page.tuples:
            break
        if scanned >= max_scan:
            capped = True
            break

    return TupleQueryResult(
        tuples=tuple(matched),
        scanned=True,
        scanned_count=scanned,
        scan_capped=capped,
    )


def _matches(t: StoredTuple, object_type: str, object_id: str, relation: str, user: str) -> bool:
    if object_type and t.object_type != object_type:
        return False
    if object_id and t.object.partition(":")[2] != object_id:
        return False
    if relation and t.relation != relation:
        return False
    if user and t.user != user:
        return False
    return True


# --- Recursive expand -------------------------------------------------------


@dataclass(frozen=True)
class ExpandResult:
    root: ExpandNode
    call_count: int = 0
    truncated: bool = False


def expand_recursive(
    obj: str,
    relation: str,
    *,
    max_depth: int = MAX_DEPTH,
    max_nodes: int = MAX_NODES,
) -> ExpandResult:
    """Follow `expand` through computed and tuple-to-userset edges to the users.

    One engine call resolves a single `object#relation`; every relation in this
    model crosses at least one tuple-to-userset boundary, so a single call never
    reaches a user. Results are memoized on `(object, relation)`, which also
    bounds cycles — the application forbids them at write time, but a
    hand-written tuple could still create one.
    """
    seen: set[tuple[str, str]] = set()
    calls = 0
    truncated = False

    def walk(o: str, r: str, depth: int) -> ExpandNode:
        nonlocal calls, truncated
        label = f"{o}#{r}"
        if (o, r) in seen:
            return ExpandNode(label=label, kind="repeat", target=label)
        if depth > max_depth or calls >= max_nodes:
            truncated = True
            return ExpandNode(label=label, kind="truncated", target=label)
        seen.add((o, r))
        calls += 1
        return descend(fga.expand(o, r), depth)

    def descend(node: ExpandNode, depth: int) -> ExpandNode:
        # A computed node names another object#relation; resolving it is a new
        # engine call, so it costs a level. Structural nodes (union and friends)
        # came from the call we already made, so they do not.
        if node.kind == "computed" and node.target:
            o, sep, r = node.target.partition("#")
            if sep:
                return replace(node, children=(walk(o, r, depth + 1),))
            return node
        if node.children:
            return replace(node, children=tuple(descend(c, depth) for c in node.children))
        return node

    root = walk(obj, relation, 0)
    return ExpandResult(root=root, call_count=calls, truncated=truncated)


def effective_users(obj: str, relation: str) -> tuple[list[str], str]:
    """Flat "who holds this?" via the engine's ListUsers. Returns (users, error).

    Deliberately not computed by folding `expand_recursive`'s tree: a union of
    its user leaves is wrong under intersection/difference, and doing it here
    would reimplement decision logic that belongs in the engine.
    """
    try:
        return fga.list_users(obj, relation), ""
    except Exception as exc:
        return [], describe_error(exc)


# --- Project hierarchy ------------------------------------------------------


@dataclass(frozen=True)
class TreeNode:
    id: str  # "project:<id>"
    alias: str = ""
    name: str = ""
    state: str = ""  # the project's own flag
    effective_state: str = ""  # counting flags inherited from ancestors
    children: tuple[TreeNode, ...] = ()

    @property
    def object_id(self) -> str:
        return self.id.partition(":")[2]


@dataclass(frozen=True)
class ProjectTree:
    roots: tuple[TreeNode, ...] = ()
    project_count: int = 0
    drift: Drift | None = None  # None when the store could not be read
    drift_error: str = ""


def project_tree(*, max_scan: int = SCAN_MAX_TUPLES) -> ProjectTree:
    """The registry's project tree, with each project's state, and its drift
    from the store's structural tuples (`registry.reconcile`).

    The tree comes from the registry, which is the source of truth; the store
    is read only to show where it disagrees.
    """
    rows = list(Project.objects.values_list("pk", "alias", "name", "state", "parent_id"))
    by_parent: dict[str | None, list[tuple]] = {}
    for row in rows:
        by_parent.setdefault(row[4], []).append(row)

    def effective(own: str, inherited: str) -> str:
        for state in ("closed", "read_only"):
            if state in (own, inherited):
                return state
        return "active"

    def build(row: tuple, inherited: str, path: frozenset[str]) -> TreeNode:
        pk, alias, name, state, _ = row
        if pk in path:  # defensive: a hand-edited database could cycle
            return TreeNode(id=f"project:{pk} (cycle)", alias=alias)
        eff = effective(state, inherited)
        kids = sorted(by_parent.get(pk, ()), key=lambda r: r[1])
        return TreeNode(
            id=f"project:{pk}",
            alias=alias,
            name=name,
            state=state,
            effective_state=eff,
            children=tuple(build(k, eff, path | {pk}) for k in kids),
        )

    roots = tuple(
        build(r, "active", frozenset()) for r in sorted(by_parent.get(None, ()), key=lambda r: r[1])
    )
    try:
        drift, error = reconcile.compare(max_scan=max_scan), ""
    except Exception as exc:
        drift, error = None, describe_error(exc)
    return ProjectTree(roots=roots, project_count=len(rows), drift=drift, drift_error=error)


# --- Orphaned tuples --------------------------------------------------------


@dataclass(frozen=True)
class OrphanResult:
    tuples: tuple[tuple[StoredTuple, str], ...] = ()  # (tuple, why it is orphaned)
    scanned_count: int = 0
    scan_capped: bool = False


def orphaned_tuples(*, max_scan: int = SCAN_MAX_TUPLES) -> OrphanResult:
    """Stored tuples the active model no longer defines.

    A tuple whose object type, relation or subject type the model has dropped
    grants nothing any more, silently. These are what a model change left
    behind (doc 002, "Changing the model").
    """
    model = fga.read_model()
    relations = {t.name: set(t.storable_relations) for t in model.types}
    found: list[tuple[StoredTuple, str]] = []
    scanned, capped, token = 0, False, None
    while True:
        page = fga.read_tuples(page_size=SCAN_PAGE_SIZE, continuation_token=token)
        scanned += len(page.tuples)
        for t in page.tuples:
            why = _orphan_reason(t, relations)
            if why:
                found.append((t, why))
        token = page.continuation_token
        if not token or not page.tuples:
            break
        if scanned >= max_scan:
            capped = True
            break
    return OrphanResult(tuples=tuple(found), scanned_count=scanned, scan_capped=capped)


def _orphan_reason(t: StoredTuple, relations: dict[str, set[str]]) -> str:
    if t.object_type not in relations:
        return f"type {t.object_type!r} is not in the model"
    if t.relation not in relations[t.object_type]:
        return f"{t.object_type} has no stored relation {t.relation!r}"
    user_type = t.user.partition(":")[0]
    if user_type not in relations:
        return f"subject type {user_type!r} is not in the model"
    userset = t.user.partition("#")[2]
    if userset and userset not in relations[user_type]:
        return f"{user_type} has no relation {userset!r}"
    return ""
