"""Compare the registry with the engine, and repair the difference.

The registry is the source of truth for project structure: every project's
parent edge and archive flag. This module derives the tuples the registry
implies, reads the structural tuples the store holds, and reports three kinds
of drift:

- **missing**: the registry implies it, the store lacks it (an engine write
  that failed or never ran);
- **extra**: the store holds it on a registered project, the registry does not
  imply it (a hand-written tuple, or a write that should have been undone);
- **unknown**: a structural tuple on a project the registry has never issued.

`repair` writes the missing tuples and deletes the extra ones, one audited
`reconcile` row per project. Unknown tuples are only reported: the registry
has no row to attach them to, and a person should decide what they were.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone

from authz.services import fga

from . import services
from .models import Project, RegistryAudit

#: The relations on `project` that only the registry writes.
STRUCTURAL_RELATIONS = frozenset({"parent", "read_only", "closed"})
SCAN_PAGE_SIZE = 100

Triple = tuple[str, str, str]  # (user, relation, object)


@dataclass(frozen=True)
class Drift:
    missing: tuple[Triple, ...] = ()
    extra: tuple[Triple, ...] = ()
    unknown: tuple[Triple, ...] = ()
    scanned: int = 0
    scan_capped: bool = False  # the store was not read to the end; drift may be incomplete

    @property
    def clean(self) -> bool:
        return not (self.missing or self.extra or self.unknown) and not self.scan_capped


def expected_tuples() -> set[Triple]:
    """The structural tuples the registry implies."""
    out: set[Triple] = set()
    for pk, parent_id, state in Project.objects.values_list("pk", "parent_id", "state"):
        obj = f"project:{pk}"
        if parent_id:
            out.add((f"project:{parent_id}", "parent", obj))
        for flag in services.STATE_FLAGS[state]:
            out.add(("user:*", flag, obj))
    return out


def stored_tuples(*, max_scan: int | None = None) -> tuple[set[Triple], int, bool]:
    """The structural tuples on `project` objects in the store.

    Reads the whole store: the engine cannot filter by relation alone.
    Returns (tuples, scanned, capped).
    """
    found: set[Triple] = set()
    scanned, token = 0, None
    while True:
        page = fga.read_tuples(page_size=SCAN_PAGE_SIZE, continuation_token=token)
        scanned += len(page.tuples)
        for t in page.tuples:
            if t.object_type == "project" and t.relation in STRUCTURAL_RELATIONS:
                found.add((t.user, t.relation, t.object))
        token = page.continuation_token
        if not token or not page.tuples:
            return found, scanned, False
        if max_scan is not None and scanned >= max_scan:
            return found, scanned, True


def compare(*, max_scan: int | None = None) -> Drift:
    expected = expected_tuples()
    stored, scanned, capped = stored_tuples(max_scan=max_scan)
    registered = {f"project:{pk}" for pk in Project.objects.values_list("pk", flat=True)}
    extra = stored - expected
    return Drift(
        # A capped scan cannot prove a tuple is missing.
        missing=() if capped else tuple(sorted(expected - stored)),
        extra=tuple(sorted(t for t in extra if t[2] in registered)),
        unknown=tuple(sorted(t for t in extra if t[2] not in registered)),
        scanned=scanned,
        scan_capped=capped,
    )


@dataclass
class RepairResult:
    applied: list[RegistryAudit] = field(default_factory=list)
    failed: list[RegistryAudit] = field(default_factory=list)


def repair(drift: Drift, *, performed_by=None, reason: str = "") -> RepairResult:
    """Write the missing tuples and delete the extra ones, audited per project."""
    if drift.scan_capped:
        raise ValueError("Refusing to repair from an incomplete scan of the store.")
    per_project: dict[str, dict[str, list[Triple]]] = defaultdict(
        lambda: {"writes": [], "deletes": []}
    )
    for t in drift.missing:
        per_project[t[2]]["writes"].append(t)
    for t in drift.extra:
        per_project[t[2]]["deletes"].append(t)

    result = RepairResult()
    for obj, change in sorted(per_project.items()):
        project = Project.objects.get(pk=obj.partition(":")[2])
        audit = RegistryAudit.objects.create(
            action=RegistryAudit.Action.RECONCILE,
            project=project,
            changes={
                "reconcile": {"writes": len(change["writes"]), "deletes": len(change["deletes"])}
            },
            tuple_writes=[list(t) for t in change["writes"]],
            tuple_deletes=[list(t) for t in change["deletes"]],
            performed_by=performed_by,
            reason=reason or "reconcile_registry",
        )
        try:
            services.apply_audit(audit)
            result.applied.append(audit)
        except services.EngineWriteFailed:
            result.failed.append(audit)
    return result


@dataclass(frozen=True)
class Settled:
    audit: RegistryAudit
    outcome: str  # "applied", "failed" or "superseded"


def settle_pending(*, min_age_seconds: int = 300, dry_run: bool = False) -> list[Settled]:
    """Judge `pending` rows against the store, as `reconcile_grant_audit` does.

    A row whose writes are all present and deletes all absent took effect and
    becomes `applied`; otherwise `failed`. A row followed by a later change to
    the same project cannot be judged from the store, so it is left pending
    and reported as superseded.
    """
    cutoff = timezone.now() - timedelta(seconds=min_age_seconds)
    pending = RegistryAudit.objects.filter(
        status=RegistryAudit.Status.PENDING, created_at__lte=cutoff
    ).order_by("created_at")
    stored: set[Triple] | None = None
    out: list[Settled] = []
    for audit in pending:
        later = RegistryAudit.objects.filter(
            project_id=audit.project_id, created_at__gt=audit.created_at
        ).exists()
        if later:
            out.append(Settled(audit, "superseded"))
            continue
        if stored is None:
            stored, _, _ = stored_tuples()
        took_effect = all(tuple(t) in stored for t in audit.tuple_writes) and not any(
            tuple(t) in stored for t in audit.tuple_deletes
        )
        status = RegistryAudit.Status.APPLIED if took_effect else RegistryAudit.Status.FAILED
        if not dry_run:
            RegistryAudit.objects.filter(pk=audit.pk, status=RegistryAudit.Status.PENDING).update(
                status=status
            )
        out.append(Settled(audit, str(status)))
    return out
