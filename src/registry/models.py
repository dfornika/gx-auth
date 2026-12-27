"""The project registry: gx-auth's one domain concept (ADR 0005, Decision 1).

gx-auth issues every project's opaque id and owns the project tree. Services
store the id in their own rows and keep their own fields there. The engine
holds the tuples that make the tree count (`parent`, `read_only`, `closed`);
these tables are the source of truth those tuples are written from.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from .ids import new_project_id
from .validators import validate_alias, validate_root_name


class AliasRoot(models.Model):
    """A registered alias prefix such as `org.example`, set up by platform admins.

    A top-level project's alias is its root plus one label. No root may be a
    prefix of another, label by label (see `registry.rules.check_root`).
    """

    name = models.CharField(max_length=253, unique=True, validators=[validate_root_name])
    description = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Project(models.Model):
    """One node of the project tree.

    `id` is what services store and what the engine sees (`project:<id>`).
    `alias` is for people: it stays the same when a project moves, and only
    its last label changes on a rename. Projects are closed, never deleted,
    so an id or alias is never reused.
    """

    class State(models.TextChoices):
        ACTIVE = "active", "active"
        READ_ONLY = "read_only", "read-only"  # viewing works; changes stop
        CLOSED = "closed", "closed"  # all data access stops

    class Kind(models.TextChoices):
        STANDARD = "standard", "standard"
        PERSONAL = "personal", "personal"  # a user's own project (ADR 0005); not used yet

    id = models.CharField(primary_key=True, max_length=26, default=new_project_id, editable=False)
    alias = models.CharField(max_length=253, unique=True, validators=[validate_alias])
    root = models.ForeignKey(AliasRoot, on_delete=models.PROTECT, related_name="projects")
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    name = models.CharField(max_length=200)
    state = models.CharField(
        max_length=9, choices=State.choices, default=State.ACTIVE, db_index=True
    )
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.STANDARD)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["alias"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(state__in=["active", "read_only", "closed"]),
                name="registry_project_state_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=["standard", "personal"]),
                name="registry_project_kind_valid",
            ),
            models.CheckConstraint(
                condition=~models.Q(parent=models.F("id")),
                name="registry_project_not_own_parent",
            ),
        ]

    def __str__(self) -> str:
        return self.alias

    @property
    def fga_object(self) -> str:
        return f"project:{self.id}"

    @property
    def label(self) -> str:
        return self.alias.rsplit(".", 1)[1]


class ProjectAlias(models.Model):
    """Every alias a project has ever had, so none is reused for another project."""

    alias = models.CharField(max_length=253, unique=True, validators=[validate_alias])
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="alias_history")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["alias"]
        verbose_name_plural = "project aliases"

    def __str__(self) -> str:
        return f"{self.alias} -> {self.project_id}"


class RegistryAudit(models.Model):
    """Append-only trail of registry changes, with the same lifecycle as `GrantAudit`.

    The row is committed with the registry change and *before* the engine
    write, so a structural tuple can never reach the store without a row.
    `status` moves once from `pending` to `applied` or `failed`; a row left
    `pending` is settled by reconciliation.
    """

    class Action(models.TextChoices):
        CREATE = "create", "create"
        RENAME = "rename", "rename"
        MOVE = "move", "move"
        SET_STATE = "set_state", "set state"
        RECONCILE = "reconcile", "reconcile"  # repaired engine drift (registry.reconcile)

    class Status(models.TextChoices):
        PENDING = "pending", "pending"
        APPLIED = "applied", "applied"
        FAILED = "failed", "failed"

    action = models.CharField(max_length=9, choices=Action.choices)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="audits")
    # What changed, e.g. {"alias": ["a.b.old", "a.b.new"]} or {"parent": [old_id, new_id]}.
    changes = models.JSONField(default=dict, blank=True)
    # The engine writes this change needs, as [user, relation, object] triples.
    tuple_writes = models.JSONField(default=list, blank=True)
    tuple_deletes = models.JSONField(default=list, blank=True)
    performed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="registry_audits",
    )
    on_behalf_of = models.CharField(max_length=255, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=8, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.action} {self.project_id} ({self.status})"
