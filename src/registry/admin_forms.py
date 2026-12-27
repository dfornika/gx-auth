"""Forms for the admin's management pages (`registry.admin_views`).

They only shape and check input. Every change is made by the same audited
service functions the API uses (`registry.services`, `authz.services.grants`),
which also enforce the registry's own rules (alias labels, depth, states).
"""

from __future__ import annotations

from django import forms

from authz import policy
from authz.validators import validate_subject

from .models import AliasRoot, Project

#: Roles the grants API may write on a project, in the order they read best.
ROLE_ORDER = ("admin", "member", "viewer")


def project_roles() -> list[str]:
    grantable = policy.GRANTABLE_RELATIONS.get("project", frozenset())
    return [r for r in ROLE_ORDER if r in grantable] + sorted(grantable - set(ROLE_ORDER))


class _Reason(forms.Form):
    reason = forms.CharField(
        required=False,
        max_length=500,
        help_text="Optional. Kept on the audit row.",
    )


class RootForm(_Reason):
    name = forms.CharField(
        max_length=253,
        help_text="A dotted prefix for top-level aliases, e.g. “org.example”.",
    )
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))


class ProjectCreateForm(_Reason):
    """A top-level project under an alias root, or a sub-project under a project."""

    under = forms.ChoiceField(
        label="Under",
        help_text="An alias root for a top-level project, or the parent project.",
    )
    label = forms.CharField(
        max_length=63,
        help_text="The alias's new last part, e.g. “avian-flu”.",
    )
    name = forms.CharField(max_length=200, help_text="Display name.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        roots = [(f"root:{r.name}", r.name) for r in AliasRoot.objects.all()]
        projects = [
            (f"project:{p.pk}", p.alias + ("" if p.state == "active" else f" ({p.state})"))
            for p in Project.objects.only("pk", "alias", "state")
        ]
        choices = [("", "—")]
        if roots:
            choices.append(("Alias roots (top-level project)", roots))
        if projects:
            choices.append(("Projects (sub-project)", projects))
        self.fields["under"].choices = choices

    def clean_under(self):
        kind, _, ref = self.cleaned_data["under"].partition(":")
        if kind == "root":
            root = AliasRoot.objects.filter(name=ref).first()
            if root is not None:
                return {"root": root, "parent": None}
        elif kind == "project":
            parent = Project.objects.filter(pk=ref).first()
            if parent is not None:
                return {"root": None, "parent": parent}
        raise forms.ValidationError("Choose an alias root or a parent project.")


def normalize_subject(raw: str) -> str:
    """`user:<sub>` or `group:<id>#member`; a bare value is taken as a user's sub."""
    value = raw.strip()
    if value and ":" not in value:
        value = f"user:{value}"
    try:
        validate_subject(value, "subject")
    except ValueError as exc:
        raise forms.ValidationError(str(exc)) from exc
    kind, _, rest = value.partition(":")
    if "*" in rest:
        raise forms.ValidationError("Roles go to one user or one group, not a wildcard.")
    if kind == "user" and "#" not in rest:
        return value
    if kind == "group" and rest.endswith("#member") and rest != "#member":
        return value
    raise forms.ValidationError(
        "Give a user (“user:<sub>”, or just the sub) or a group's members (“group:<id>#member”)."
    )


class GrantForm(_Reason):
    subject = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={"list": "gx-known-users", "autocomplete": "off"}),
        help_text="A user's sub (or “user:<sub>”), or “group:<id>#member”.",
    )
    role = forms.ChoiceField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = [(r, r) for r in project_roles()]

    def clean_subject(self):
        return normalize_subject(self.cleaned_data["subject"])


class RevokeForm(forms.Form):
    """Hidden fields on each role row's Revoke button."""

    subject = forms.CharField(max_length=255, widget=forms.HiddenInput)
    role = forms.CharField(max_length=64, widget=forms.HiddenInput)
    reason = forms.CharField(required=False, max_length=500, widget=forms.HiddenInput)

    def clean_subject(self):
        return normalize_subject(self.cleaned_data["subject"])

    def clean_role(self):
        role = self.cleaned_data["role"]
        if role not in project_roles():
            raise forms.ValidationError(f"{role!r} is not a project role.")
        return role


STATE_LABELS = {
    Project.State.ACTIVE: "active (reopen: changes and access allowed)",
    Project.State.READ_ONLY: "read-only (viewing works, changes stop)",
    Project.State.CLOSED: "closed (all data access stops)",
}


class StateForm(_Reason):
    state = forms.ChoiceField(choices=list(STATE_LABELS.items()), widget=forms.RadioSelect)
