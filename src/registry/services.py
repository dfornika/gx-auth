"""The registry's write path: the one place project structure changes.

Every operation follows the ordering `authz.services.grants` uses for role
grants:

1. In one committed transaction, change the registry row(s) and add a
   `RegistryAudit` row as `pending`, listing the tuples the change needs.
2. Write those tuples to the engine in one request (all or nothing).
3. Mark the audit row `applied`, or `failed` if the engine refused it or was
   never reached. After a timeout or a 5xx the write may have landed, so the
   row stays `pending`.

The registry is the source of truth. If step 2 fails, the registry already
holds the change, the API answers with an error naming the audit row, and
reconciliation writes the missing tuples later. A row left `pending` (the
process died, or step 3's update failed) is settled the same way.

Callers authorize first (`registry.api`); nothing here checks permissions.
"""

from __future__ import annotations

import logging

from django.core.exceptions import ValidationError
from django.db import transaction

from authz.services import fga

from . import rules
from .models import AliasRoot, Project, ProjectAlias, RegistryAudit

logger = logging.getLogger(__name__)

Triple = list[str]  # [user, relation, object], as stored on RegistryAudit

#: The engine flag each registry state is written as (doc 002, "Archiving").
STATE_FLAGS: dict[str, frozenset[str]] = {
    Project.State.ACTIVE: frozenset(),
    Project.State.READ_ONLY: frozenset({"read_only"}),
    Project.State.CLOSED: frozenset({"closed"}),
}


class EngineWriteFailed(Exception):
    """The registry change is recorded, but the engine did not confirm the write."""

    def __init__(self, audit: RegistryAudit):
        self.audit = audit
        super().__init__(
            f"The registry recorded this change (audit {audit.pk}), but the engine did "
            "not confirm it. Reconciliation will retry it; the project may not behave as "
            "changed until then."
        )


def _parent_triple(parent_id: str, child_id: str) -> Triple:
    return [f"project:{parent_id}", "parent", f"project:{child_id}"]


def _flag_triple(flag: str, project_id: str) -> Triple:
    return ["user:*", flag, f"project:{project_id}"]


def _audit(action, project, *, changes, writes=(), deletes=(), **who) -> RegistryAudit:
    return RegistryAudit.objects.create(
        action=action,
        project=project,
        changes=changes,
        tuple_writes=[list(t) for t in writes],
        tuple_deletes=[list(t) for t in deletes],
        performed_by=who.get("performed_by"),
        on_behalf_of=who.get("on_behalf_of", ""),
        reason=who.get("reason", ""),
    )


def apply_audit(audit: RegistryAudit) -> RegistryAudit:
    """Write an audit row's tuples to the engine and record the outcome.

    Raises `EngineWriteFailed` if the engine did not confirm the write. Used by every
    operation below, and by reconciliation to retry a row.
    """
    rel = lambda t: fga.Relationship(user=t[0], relation=t[1], object=t[2])  # noqa: E731
    try:
        fga.write_tuples(
            writes=[rel(t) for t in audit.tuple_writes],
            deletes=[rel(t) for t in audit.tuple_deletes],
        )
    except Exception as exc:
        logger.exception("RegistryAudit %s: engine write failed", audit.pk)
        if not getattr(exc, "maybe_processed", False):
            _set_status(audit, RegistryAudit.Status.FAILED)
        raise EngineWriteFailed(audit) from exc
    _set_status(audit, RegistryAudit.Status.APPLIED)
    return audit


def _set_status(audit: RegistryAudit, status: RegistryAudit.Status) -> None:
    """Best effort, like `GrantAudit`: a row left `pending` is settled later."""
    try:
        RegistryAudit.objects.filter(pk=audit.pk).update(status=status)
        audit.status = status
    except Exception:
        logger.exception(
            "RegistryAudit %s: could not record status %r; left pending", audit.pk, status
        )


def create_root(name: str, *, description: str = "", performed_by=None) -> AliasRoot:
    """Register an alias root. Roots live only in gx-auth's database."""
    with transaction.atomic():
        rules.check_root(name)
        return AliasRoot.objects.create(name=name, description=description, created_by=performed_by)


def create_project(
    label: str,
    name: str,
    *,
    root: AliasRoot | None = None,
    parent: Project | None = None,
    **who,
) -> tuple[Project, RegistryAudit]:
    """A top-level project (under `root`) or a sub-project (under `parent`)."""
    with transaction.atomic(durable=True):
        if parent is not None:
            parent = Project.objects.select_for_update().get(pk=parent.pk)
        alias, root = rules.check_new_project(label, root=root, parent=parent)
        project = Project.objects.create(
            alias=alias, root=root, parent=parent, name=name, created_by=who.get("performed_by")
        )
        ProjectAlias.objects.create(alias=alias, project=project)
        audit = _audit(
            RegistryAudit.Action.CREATE,
            project,
            changes={"alias": [None, alias], "parent": [None, parent.pk if parent else None]},
            writes=[_parent_triple(parent.pk, project.pk)] if parent else [],
            **who,
        )
    apply_audit(audit)
    return project, audit


def rename_project(
    project: Project, *, label: str | None = None, name: str | None = None, **who
) -> tuple[Project, RegistryAudit]:
    """Change the alias's last label, the display name, or both. No engine write."""
    with transaction.atomic(durable=True):
        project = Project.objects.select_for_update().get(pk=project.pk)
        changes = {}
        if label is not None and label != project.label:
            alias = rules.renamed_alias(project, label)
            changes["alias"] = [project.alias, alias]
            project.alias = alias
            ProjectAlias.objects.get_or_create(alias=alias, project=project)
        if name is not None and name != project.name:
            changes["name"] = [project.name, name]
            project.name = name
        if not changes:
            raise ValidationError("Nothing to change.", code="no_change")
        project.save()
        audit = _audit(RegistryAudit.Action.RENAME, project, changes=changes, **who)
    apply_audit(audit)
    return project, audit


def move_project(
    project: Project, new_parent: Project | None, **who
) -> tuple[Project, RegistryAudit]:
    """Re-parent a project and its subtree. The alias stays the same."""
    with transaction.atomic(durable=True):
        ids = [project.pk] + ([new_parent.pk] if new_parent else [])
        locked = {p.pk: p for p in Project.objects.select_for_update().filter(pk__in=ids)}
        project = locked[project.pk]
        new_parent = locked[new_parent.pk] if new_parent else None
        old_parent_id = project.parent_id
        new_parent_id = new_parent.pk if new_parent else None
        if old_parent_id == new_parent_id:
            raise ValidationError("The project is already there.", code="no_change")
        rules.check_move(project, new_parent)
        project.parent = new_parent
        project.save()
        audit = _audit(
            RegistryAudit.Action.MOVE,
            project,
            changes={"parent": [old_parent_id, new_parent_id]},
            writes=[_parent_triple(new_parent_id, project.pk)] if new_parent_id else [],
            deletes=[_parent_triple(old_parent_id, project.pk)] if old_parent_id else [],
            **who,
        )
    apply_audit(audit)
    return project, audit


def set_state(project: Project, state: str, **who) -> tuple[Project, RegistryAudit]:
    """Archive read-only, close, or reopen a project; the flag covers its subtree."""
    if state not in STATE_FLAGS:
        raise ValidationError("Unknown state %(state)r.", params={"state": state})
    with transaction.atomic(durable=True):
        project = Project.objects.select_for_update().get(pk=project.pk)
        old = project.state
        if old == state:
            raise ValidationError("The project is already %(state)s.", params={"state": state})
        before, after = STATE_FLAGS[old], STATE_FLAGS[state]
        project.state = state
        project.save()
        audit = _audit(
            RegistryAudit.Action.SET_STATE,
            project,
            changes={"state": [old, state]},
            writes=[_flag_triple(f, project.pk) for f in sorted(after - before)],
            deletes=[_flag_triple(f, project.pk) for f in sorted(before - after)],
            **who,
        )
    apply_audit(audit)
    return project, audit


def effective_state(project: Project) -> str:
    """The state that applies, counting flags inherited from ancestors."""
    states, node, seen = [project.state], project, {project.pk}
    while node.parent_id is not None and node.parent_id not in seen:
        seen.add(node.parent_id)
        node = node.parent
        states.append(node.state)
    if Project.State.CLOSED in states:
        return Project.State.CLOSED
    if Project.State.READ_ONLY in states:
        return Project.State.READ_ONLY
    return Project.State.ACTIVE
