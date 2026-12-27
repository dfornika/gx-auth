"""gx-auth's project registry, for services (ADR 0005).

gx-auth issues every project id. A service stores that id in its own rows, and:

- creates projects through gx-auth (`create_project`), then writes its own row
  with the returned id;
- checks an id it is handed before storing it (`require_active_project`);
- lists the projects a user can see straight from the engine
  (`visible_project_ids`), then filters its own rows by those ids.

Archiving needs no code in the service: an archived or closed project's checks
simply start answering no.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from . import client
from .config import get_config
from .ids import validate_subject, validate_user

_PREFIX = "project:"


@dataclass(frozen=True)
class Project:
    id: str
    alias: str
    name: str
    root: str
    parent: str | None
    state: str  # the project's own flag: active, read_only or closed
    effective_state: str  # counting flags inherited from ancestors
    kind: str

    @property
    def fga_object(self) -> str:
        return f"{_PREFIX}{self.id}"

    @property
    def active(self) -> bool:
        return self.effective_state == "active"


class RegistryError(Exception):
    """gx-auth refused or could not answer a registry call. `status` is the HTTP status."""

    def __init__(self, message: str, status: int | None = None):
        self.status = status
        super().__init__(message)


class ProjectNotFound(RegistryError):
    """No such project, or the caller may not see it (gx-auth answers both alike)."""


class ProjectNotActive(RegistryError):
    """The project is read-only or closed, on its own or through an ancestor."""

    def __init__(self, project: Project):
        self.project = project
        super().__init__(
            f"Project {project.alias} ({project.id}) is {project.effective_state}.", status=None
        )


class RegistryForbidden(RegistryError):
    """The actor may not do this (gx-auth answered 403)."""


class RegistryRejected(RegistryError, ValueError):
    """gx-auth refused the request as invalid (422), e.g. a taken alias or a bad label."""


class RegistryUnavailable(RegistryError):
    """gx-auth could not be reached, or failed (5xx). Retry later; do not write local rows."""


def _project(body: dict[str, Any]) -> Project:
    return Project(
        id=body["id"],
        alias=body["alias"],
        name=body["name"],
        root=body["root"],
        parent=body.get("parent"),
        state=body["state"],
        effective_state=body["effective_state"],
        kind=body.get("kind", "standard"),
    )


def _call(method: str, path: str, *, json: dict | None = None, params: dict | None = None):
    cfg = get_config()
    try:
        resp = httpx.request(
            method,
            f"{cfg.control_plane_url}/api/registry/{path}",
            headers={"Authorization": f"Bearer {cfg.control_plane_api_key}"},
            json=json,
            params=params,
            timeout=10.0,
        )
    except httpx.TransportError as exc:
        raise RegistryUnavailable(f"gx-auth registry unreachable: {exc}") from exc
    if resp.status_code < 400:
        return resp.json()
    try:
        detail = resp.json().get("detail", resp.text)
    except ValueError:
        detail = resp.text
    if not isinstance(detail, str):
        detail = str(detail)
    status = resp.status_code
    if status == 404:
        raise ProjectNotFound(detail, status)
    if status == 403:
        raise RegistryForbidden(detail, status)
    if status in (400, 422):
        raise RegistryRejected(detail, status)
    if status >= 500:
        raise RegistryUnavailable(detail, status)
    raise RegistryError(detail, status)


def _acting(on_behalf_of: str | None, what: str) -> dict:
    if on_behalf_of is None:
        return {}
    validate_user(on_behalf_of, f"{what} on_behalf_of")
    return {"on_behalf_of": on_behalf_of}


def create_project(
    label: str,
    name: str,
    *,
    parent: str | None = None,
    root: str | None = None,
    reason: str = "",
    on_behalf_of: str | None = None,
) -> Project:
    """Create a sub-project under `parent` (an id or alias), or a top-level one under `root`.

    The new alias is the parent's (or root's) alias plus `label`. Creating a
    sub-project needs `can_administer` on the parent; a top-level one needs a
    platform admin. Write the service's own row only after this returns.
    """
    if (parent is None) == (root is None):
        raise ValueError("create_project() needs exactly one of parent= or root=")
    body: dict[str, Any] = {"label": label, "name": name, "reason": reason}
    body |= {"parent": parent} if parent is not None else {"root": root}
    body |= _acting(on_behalf_of, "create_project()")
    return _project(_call("POST", "projects", json=body))


def get_project(ref: str, *, on_behalf_of: str | None = None) -> Project:
    """A project by id, alias or former alias. Raises `ProjectNotFound`."""
    if not ref or "/" in ref:
        raise ValueError(f"get_project() needs a project id or alias, got {ref!r}")
    ref = ref.removeprefix(_PREFIX)
    return _project(_call("GET", f"projects/{ref}", params=_acting(on_behalf_of, "get_project()")))


def require_active_project(ref: str, *, on_behalf_of: str | None = None) -> Project:
    """The project, if it exists and is active (not read-only or closed, even by inheritance).

    For a service about to store a project id it was handed, or to add data
    to a project. Raises `ProjectNotFound` or `ProjectNotActive`.
    """
    project = get_project(ref, on_behalf_of=on_behalf_of)
    if not project.active:
        raise ProjectNotActive(project)
    return project


def visible_project_ids(subject: str, relation: str = "can_view") -> list[str]:
    """Bare ids of the projects `subject` holds `relation` on, from the engine.

    One ListObjects call over projects, never resources (ADR 0005, Decision 4).
    Filter your own rows by these ids. Raises `ListTruncated` when the list
    reaches the cap, and `EngineUnavailable` when the engine cannot answer:
    treat both as a denial.
    """
    validate_subject(subject, "visible_project_ids() subject")
    return [
        obj[len(_PREFIX) :]
        for obj in client.list_objects(subject, relation, "project")
        if obj.startswith(_PREFIX)
    ]
