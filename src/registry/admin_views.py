"""Admin pages that change projects and roles, beside the read-only inspector.

What they do, and nothing more: create alias roots and projects, grant and
revoke project roles, and set a project's state (read-only, closed, active).
Each change goes through the same audited service function the API calls
(`registry.services`, `authz.services.grants`), so the audit rows, the
ordering against the engine and the engine tuples are exactly what the API
would produce. Nothing here writes a tuple itself.

Who may use them: superusers, as for the inspector. A superuser here is an
operator of gx-auth itself, like someone running `seed_dev_projects` or
`grant_platform_role`, so these pages do not ask the engine whether the
operator administers the project. The audit rows record the operator as
`performed_by`, with the reason they gave. Delegated actions
(`on_behalf_of`) stay API-only.
"""

from __future__ import annotations

import logging

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from accounts.models import User
from authz.admin_views import InspectorView
from authz.models import GrantAudit
from authz.services import fga, grants, inspector

from . import services
from .admin_forms import (
    GrantForm,
    ProjectCreateForm,
    RevokeForm,
    RootForm,
    StateForm,
    project_roles,
)
from .models import Project, RegistryAudit

logger = logging.getLogger(__name__)

#: How many recent audit rows the project page shows of each kind.
RECENT_AUDITS = 10
#: Cap on the role tuples read for one project (two pages of 100).
MAX_ROLE_TUPLES = 200
#: Cap on the users offered as suggestions in the grant form.
MAX_KNOWN_USERS = 500


def _manage_url(project: Project) -> str:
    return reverse("fga_inspector:project", args=[project.pk])


def _engine_failed_message(request, what: str, exc: services.EngineWriteFailed) -> None:
    messages.warning(
        request,
        f"{what} is recorded in the registry (audit {exc.audit.pk}), but the engine did "
        "not confirm it, so it may not take effect yet. Run `just manage reconcile_registry --fix` "
        "once the engine is back.",
    )


def _describe_changes(changes: dict) -> str:
    """`{"state": ["active", "closed"]}` as `state active → closed`."""
    parts = []
    for field, value in (changes or {}).items():
        if isinstance(value, list) and len(value) == 2:
            old, new = value
            if old == new:
                continue
            parts.append(
                f"{field} {old if old is not None else '—'} → {new if new is not None else '—'}"
            )
        else:
            parts.append(f"{field} {value}")
    return ", ".join(parts)


class _ManageView(InspectorView):
    """Inspector chrome and superuser gate, plus POST handling."""

    def _who(self, form) -> dict:
        return {"performed_by": self.request.user, "reason": form.cleaned_data.get("reason", "")}


class ProjectCreateView(_ManageView):
    template_name = "admin/registry/manage/create.html"
    title = "New project"
    tab = "new"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if "form" not in context:
            context["form"] = ProjectCreateForm(initial={"under": self._initial_under()})
        context.setdefault("root_form", RootForm())
        return context

    def _initial_under(self) -> str:
        if parent := self.request.GET.get("parent"):
            return f"project:{parent}"
        if root := self.request.GET.get("root"):
            return f"root:{root}"
        return ""

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "root":
            return self._create_root(request)
        return self._create_project(request)

    def _create_root(self, request):
        form = RootForm(request.POST)
        if form.is_valid():
            try:
                root = services.create_root(
                    form.cleaned_data["name"],
                    description=form.cleaned_data["description"],
                    performed_by=request.user,
                )
            except ValidationError as exc:
                form.add_error("name", exc)
            else:
                messages.success(request, f"Alias root {root.name} registered.")
                return redirect(f"{reverse('fga_inspector:project_new')}?root={root.name}")
        return self.render_to_response(self.get_context_data(root_form=form))

    def _create_project(self, request):
        form = ProjectCreateForm(request.POST)
        if form.is_valid():
            under = form.cleaned_data["under"]
            try:
                project, _ = services.create_project(
                    form.cleaned_data["label"],
                    form.cleaned_data["name"],
                    root=under["root"],
                    parent=under["parent"],
                    **self._who(form),
                )
            except ValidationError as exc:
                form.add_error("label", exc)
            except services.EngineWriteFailed as exc:
                _engine_failed_message(request, f"Project {exc.audit.project.alias}", exc)
                return redirect(_manage_url(exc.audit.project))
            else:
                messages.success(request, f"Created {project.alias} ({project.pk}).")
                return redirect(_manage_url(project))
        return self.render_to_response(self.get_context_data(form=form))


class ProjectManageView(_ManageView):
    template_name = "admin/registry/manage/project.html"
    tab = "tree"

    def dispatch(self, request, *args, **kwargs):
        # The superuser gate runs in InspectorView.dispatch; look the project up
        # after it, so a non-superuser learns nothing about which ids exist.
        self._project_id = kwargs["project_id"]
        return super().dispatch(request, *args, **kwargs)

    @property
    def project(self) -> Project:
        if not hasattr(self, "_project"):
            self._project = get_object_or_404(
                Project.objects.select_related("root", "parent"), pk=self._project_id
            )
        return self._project

    def get_context_data(self, **kwargs):
        project = self.project
        self.title = project.alias
        context = super().get_context_data(**kwargs)
        context["project"] = project
        context["effective_state"] = services.effective_state(project)
        context["ancestors"] = self._ancestors(project)
        context["children"] = list(project.children.all())
        context.setdefault("grant_form", GrantForm())
        context.setdefault("state_form", StateForm(initial={"state": project.state}))
        context["roles"] = project_roles()
        context["known_users"] = list(
            User.objects.exclude(sub__isnull=True)
            .exclude(sub="")
            .order_by("username")
            .values_list("username", "sub")[:MAX_KNOWN_USERS]
        )
        context["changes"] = self._recent_changes(project)
        status = context["status"]
        if status.configured and not status.error:
            try:
                context["holders"], context["holders_capped"] = self._holders(project)
            except Exception as exc:
                context["holders_error"] = inspector.describe_error(exc)
        return context

    @staticmethod
    def _recent_changes(project: Project) -> list[dict]:
        """The newest registry and role changes on this project, merged, newest first."""
        rows = [
            {
                "at": a.created_at,
                "what": f"{a.get_action_display()} {_describe_changes(a.changes)}".strip(),
                "by": a.performed_by,
                "on_behalf_of": a.on_behalf_of,
                "reason": a.reason,
                "status": a.status,
            }
            for a in RegistryAudit.objects.filter(project=project)
            .select_related("performed_by")
            .order_by("-created_at")[:RECENT_AUDITS]
        ] + [
            {
                "at": g.created_at,
                "what": f"{g.action} {g.relation} {g.subject}",
                "by": g.performed_by,
                "on_behalf_of": g.on_behalf_of,
                "reason": g.reason,
                "status": g.status,
            }
            for g in GrantAudit.objects.filter(object=project.fga_object)
            .select_related("performed_by")
            .order_by("-created_at")[:RECENT_AUDITS]
        ]
        rows.sort(key=lambda r: r["at"], reverse=True)
        return rows[:RECENT_AUDITS]

    @staticmethod
    def _ancestors(project: Project) -> list[Project]:
        chain, node, seen = [], project, {project.pk}
        while node.parent_id is not None and node.parent_id not in seen:
            seen.add(node.parent_id)
            node = node.parent
            chain.append(node)
        return list(reversed(chain))

    @staticmethod
    def _holders(project: Project) -> tuple[list[fga.StoredTuple], bool]:
        """Role tuples stored on this project itself (not inherited ones)."""
        roles, found, token = set(project_roles()), [], None
        while True:
            page = fga.read_tuples(obj=project.fga_object, page_size=100, continuation_token=token)
            found += [t for t in page.tuples if t.relation in roles]
            token = page.continuation_token
            done = not token or not page.tuples
            if done or len(found) >= MAX_ROLE_TUPLES:
                order = project_roles()
                found.sort(key=lambda t: (order.index(t.relation), t.user))
                return found, not done

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        handler = {"grant": self._grant, "revoke": self._revoke, "state": self._set_state}.get(
            action
        )
        if handler is None:
            messages.error(request, "Unknown action.")
            return redirect(_manage_url(self.project))
        return handler(request)

    def _grant(self, request):
        form = GrantForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(grant_form=form))
        return self._apply(
            request,
            GrantAudit.Action.GRANT,
            form.cleaned_data["subject"],
            form.cleaned_data["role"],
            form,
        )

    def _revoke(self, request):
        form = RevokeForm(request.POST)
        if not form.is_valid():
            messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
            return redirect(_manage_url(self.project))
        return self._apply(
            request,
            GrantAudit.Action.REVOKE,
            form.cleaned_data["subject"],
            form.cleaned_data["role"],
            form,
        )

    def _apply(self, request, action, subject: str, role: str, form):
        project = self.project
        granting = action == GrantAudit.Action.GRANT
        verb, doing = ("Granted", "Granting") if granting else ("Revoked", "Revoking")
        try:
            grants.apply(
                action,
                fga.Relationship(user=subject, relation=role, object=project.fga_object),
                **self._who(form),
            )
        except Exception as exc:
            # grants.apply has recorded the attempt: failed, or still pending
            # when the engine may have made the change without confirming it.
            unknown = getattr(exc, "maybe_processed", False)
            outcome = "was not confirmed by" if unknown else "did not reach"
            status = "pending" if unknown else "failed"
            logger.exception("admin %s of %s on %s failed", action, role, project.fga_object)
            messages.error(
                request,
                f"{doing} {role} for {subject} {outcome} the engine: "
                f"{inspector.describe_error(exc)} The attempt is in the grant audit log as {status}.",
            )
        else:
            messages.success(request, f"{verb} {role} on {project.alias} for {subject}.")
        return redirect(_manage_url(project))

    def _set_state(self, request):
        form = StateForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(state_form=form))
        project = self.project
        state = form.cleaned_data["state"]
        try:
            project, _ = services.set_state(project, state, **self._who(form))
        except ValidationError as exc:
            form.add_error("state", exc)
            return self.render_to_response(self.get_context_data(state_form=form))
        except services.EngineWriteFailed as exc:
            _engine_failed_message(request, f"{project.alias} set to {state}", exc)
        else:
            messages.success(request, f"{project.alias} is now {state.replace('_', '-')}.")
        return redirect(_manage_url(project))
