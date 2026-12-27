"""Project registry API (ADR 0005, Decision 1).

Who may do what, all answered by the engine through `authz.policy`:

- Register an alias root, or create a top-level project: platform admins.
- Create a sub-project: `can_administer` on the parent.
- Rename, archive, close or reopen a project: `can_administer` on it.
- Move a project: `can_administer` on it and on the new parent (platform
  admins, to move it to the top level).
- Read one project: anyone who can view or administer it, or a platform
  delegate (services validate the ids they are handed).
- List projects: platform admins and delegates see every project, closed ones
  included; anyone else sees the projects they administer.

`on_behalf_of` works as it does for grants: a platform delegate names the end
user it acts for, and the request is authorized as that user.
"""

from __future__ import annotations

from datetime import datetime

from django.core.exceptions import ValidationError
from django.db.models import Q
from ninja import Query, Router, Schema
from ninja.errors import HttpError
from pydantic import field_validator, model_validator

from authz import policy
from authz.validators import validate_on_behalf_of

from . import services
from .models import AliasRoot, Project, ProjectAlias

router = Router(tags=["registry"])


# --- schemas ---------------------------------------------------------------


class RootIn(Schema):
    name: str  # e.g. "org.example"
    description: str = ""


class RootOut(Schema):
    name: str
    description: str
    created_at: datetime


class ProjectOut(Schema):
    id: str
    alias: str
    name: str
    root: str
    parent: str | None
    state: str  # the project's own flag
    effective_state: str  # counting flags inherited from ancestors
    kind: str
    created_at: datetime


class _Acting(Schema):
    reason: str = ""
    on_behalf_of: str | None = None

    @field_validator("on_behalf_of")
    @classmethod
    def _on_behalf_of_is_valid(cls, v: str | None) -> str | None:
        return validate_on_behalf_of(v)


class ProjectIn(_Acting):
    label: str  # the alias's new last label, e.g. "avian-flu"
    name: str  # display name
    root: str | None = None  # an alias root's name, for a top-level project
    parent: str | None = None  # a project id or alias, for a sub-project

    @model_validator(mode="after")
    def _root_or_parent(self):
        if (self.root is None) == (self.parent is None):
            raise ValueError("give `root` for a top-level project or `parent`, not both")
        return self


class RenameIn(_Acting):
    label: str | None = None
    name: str | None = None


class MoveIn(_Acting):
    parent: str | None  # a project id or alias, or null for the top level


class StateIn(_Acting):
    state: Project.State


class ListFilters(Schema):
    root: str | None = None
    parent: str | None = None
    state: Project.State | None = None
    on_behalf_of: str | None = None

    @field_validator("on_behalf_of")
    @classmethod
    def _on_behalf_of_is_valid(cls, v: str | None) -> str | None:
        return validate_on_behalf_of(v)


def _out(project: Project) -> dict:
    return {
        "id": project.pk,
        "alias": project.alias,
        "name": project.name,
        "root": project.root.name,
        "parent": project.parent_id,
        "state": project.state,
        "effective_state": services.effective_state(project),
        "kind": project.kind,
        "created_at": project.created_at,
    }


# --- helpers ---------------------------------------------------------------


def _actor(request, on_behalf_of: str | None) -> policy.Actor:
    try:
        return policy.resolve_actor(request.user, on_behalf_of)
    except policy.Forbidden as exc:
        raise HttpError(403, str(exc)) from exc


def _who(request, actor: policy.Actor, payload: _Acting) -> dict:
    return {
        "performed_by": request.user,
        "on_behalf_of": actor.subject if actor.delegate else "",
        "reason": payload.reason,
    }


def _find(ref: str, what: str = "project") -> Project:
    """A project by id, current alias, or an alias it had before."""
    project = Project.objects.select_related("root").filter(Q(pk=ref) | Q(alias=ref)).first()
    if project is None:
        old = ProjectAlias.objects.select_related("project__root").filter(alias=ref).first()
        project = old.project if old else None
    if project is None:
        raise HttpError(404, f"No {what} {ref!r}.")
    return project


def _require_admin(actor: policy.Actor, project: Project) -> None:
    if not policy.can_administer(actor, project.fga_object):
        raise HttpError(
            403, f"{actor.subject} may not administer {project.alias}: needs can_administer."
        )


def _require_platform_admin(actor: policy.Actor, what: str) -> None:
    if not policy.is_platform_admin(actor):
        raise HttpError(403, f"{actor.subject} may not {what}: needs admin on the platform.")


def _run(fn, *args, **kwargs):
    """Run a registry service, turning its failures into HTTP errors."""
    try:
        return fn(*args, **kwargs)
    except ValidationError as exc:
        raise HttpError(422, " ".join(exc.messages)) from exc
    except services.EngineWriteFailed as exc:
        raise HttpError(503, str(exc)) from exc


# --- roots -----------------------------------------------------------------


@router.get("/roots", response=list[RootOut])
def list_roots(request):
    return list(AliasRoot.objects.all())


@router.post("/roots", response={201: RootOut})
def create_root(request, payload: RootIn):
    actor = _actor(request, None)
    _require_platform_admin(actor, "register an alias root")
    root = _run(
        services.create_root,
        payload.name,
        description=payload.description,
        performed_by=request.user,
    )
    return 201, root


# --- projects --------------------------------------------------------------


@router.post("/projects", response={201: ProjectOut})
def create_project(request, payload: ProjectIn):
    actor = _actor(request, payload.on_behalf_of)
    root = parent = None
    if payload.root is not None:
        root = AliasRoot.objects.filter(name=payload.root).first()
        if root is None:
            raise HttpError(404, f"No alias root {payload.root!r}.")
        _require_platform_admin(actor, "create a top-level project")
    else:
        parent = _find(payload.parent, "parent project")
        _require_admin(actor, parent)
    project, _ = _run(
        services.create_project,
        payload.label,
        payload.name,
        root=root,
        parent=parent,
        **_who(request, actor, payload),
    )
    return 201, _out(project)


@router.get("/projects", response=list[ProjectOut])
def list_projects(request, filters: Query[ListFilters]):
    actor = _actor(request, filters.on_behalf_of)
    qs = Project.objects.select_related("root", "parent")
    if filters.root:
        qs = qs.filter(root__name=filters.root)
    if filters.parent:
        qs = qs.filter(parent=_find(filters.parent, "parent project"))
    if filters.state:
        qs = qs.filter(state=filters.state)
    caller = policy.caller_subject(request.user)
    if not (policy.is_platform_admin(actor) or policy.is_delegate(caller)):
        ids = [obj.partition(":")[2] for obj in policy.administered_projects(actor)]
        qs = qs.filter(pk__in=ids)
    return [_out(p) for p in qs]


@router.get("/projects/{ref}", response=ProjectOut)
def get_project(request, ref: str, on_behalf_of: str | None = None):
    actor = _actor(request, validate_on_behalf_of(on_behalf_of))
    project = _find(ref)
    caller = policy.caller_subject(request.user)
    if not (
        policy.is_delegate(caller)
        or policy.can_view(actor, project.fga_object)
        or policy.can_administer(actor, project.fga_object)
    ):
        raise HttpError(404, f"No project {ref!r}.")  # no hint that it exists
    return _out(project)


@router.post("/projects/{ref}/rename", response=ProjectOut)
def rename_project(request, ref: str, payload: RenameIn):
    actor = _actor(request, payload.on_behalf_of)
    project = _find(ref)
    _require_admin(actor, project)
    project, _ = _run(
        services.rename_project,
        project,
        label=payload.label,
        name=payload.name,
        **_who(request, actor, payload),
    )
    return _out(project)


@router.post("/projects/{ref}/move", response=ProjectOut)
def move_project(request, ref: str, payload: MoveIn):
    actor = _actor(request, payload.on_behalf_of)
    project = _find(ref)
    _require_admin(actor, project)
    if payload.parent is None:
        new_parent = None
        _require_platform_admin(actor, "move a project to the top level")
    else:
        new_parent = _find(payload.parent, "parent project")
        _require_admin(actor, new_parent)
    project, _ = _run(services.move_project, project, new_parent, **_who(request, actor, payload))
    return _out(project)


@router.post("/projects/{ref}/state", response=ProjectOut)
def set_state(request, ref: str, payload: StateIn):
    actor = _actor(request, payload.on_behalf_of)
    project = _find(ref)
    _require_admin(actor, project)
    project, _ = _run(services.set_state, project, payload.state, **_who(request, actor, payload))
    return _out(project)
