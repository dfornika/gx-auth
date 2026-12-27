"""The admin's project management pages, with the engine faked.

These pin down who may use the pages, that each form goes through the audited
services (the audit rows and engine tuples the API would produce), and how
failures are reported. Markup is barely asserted, as for the inspector.
"""

import pytest
from django.urls import reverse

from authz.models import GrantAudit
from registry import services
from registry.models import AliasRoot, Project, RegistryAudit

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_client(client, superuser, fake_fga):
    client.force_login(superuser)
    return client


@pytest.fixture
def root(db):
    return AliasRoot.objects.create(name="org.example")


@pytest.fixture
def project(root):
    project, _ = services.create_project("onehealth", "One Health", root=root)
    return project


def _page(project):
    return reverse("fga_inspector:project", args=[project.pk])


NEW = "fga_inspector:project_new"


# --- access ------------------------------------------------------------------


def test_anonymous_is_redirected_to_login(client, project):
    for url in (reverse(NEW), _page(project)):
        response = client.get(url)
        assert response.status_code == 302
        assert "/admin/login/" in response["Location"]


def test_staff_without_superuser_may_not_look_or_change(client, django_user_model, project):
    staff = django_user_model.objects.create_user(username="staffer", password="pw", is_staff=True)
    client.force_login(staff)

    assert client.get(reverse(NEW)).status_code == 403
    assert client.get(_page(project)).status_code == 403
    response = client.post(_page(project), {"action": "state", "state": "closed"})
    assert response.status_code == 403
    project.refresh_from_db()
    assert project.state == "active"


def test_staff_without_superuser_gets_403_not_404_for_an_unknown_id(client, django_user_model):
    staff = django_user_model.objects.create_user(username="staffer", password="pw", is_staff=True)
    client.force_login(staff)

    url = reverse("fga_inspector:project", args=["01NOSUCHPROJECT0000000000A"])
    assert client.get(url).status_code == 403


def test_unknown_project_is_404(admin_client):
    url = reverse("fga_inspector:project", args=["01NOSUCHPROJECT0000000000A"])
    assert admin_client.get(url).status_code == 404


# --- create --------------------------------------------------------------------


def test_create_root(admin_client, superuser):
    response = admin_client.post(
        reverse(NEW), {"action": "root", "name": "org.example", "description": "Example"}
    )

    assert response.status_code == 302
    root = AliasRoot.objects.get(name="org.example")
    assert root.created_by == superuser


def test_create_root_rule_failure_is_a_form_error(admin_client, root):
    response = admin_client.post(reverse(NEW), {"action": "root", "name": "org.example.lab"})

    assert response.status_code == 200
    assert AliasRoot.objects.count() == 1
    assert response.context["root_form"].errors


def test_create_top_level_project(admin_client, superuser, root, fake_fga):
    response = admin_client.post(
        reverse(NEW),
        {
            "under": f"root:{root.name}",
            "label": "onehealth",
            "name": "One Health",
            "reason": "pilot",
        },
    )

    project = Project.objects.get(alias="org.example.onehealth")
    assert response.status_code == 302
    assert response["Location"] == _page(project)
    audit = RegistryAudit.objects.get(project=project)
    assert (audit.action, audit.status) == ("create", "applied")
    assert audit.performed_by == superuser
    assert audit.reason == "pilot"
    assert fake_fga.writes == []  # a top-level project has no parent edge


def test_create_sub_project_writes_the_parent_edge(admin_client, project, fake_fga):
    response = admin_client.post(
        reverse(NEW),
        {"under": f"project:{project.pk}", "label": "avian-flu", "name": "Avian influenza"},
    )

    child = Project.objects.get(alias="org.example.onehealth.avian-flu")
    assert response.status_code == 302
    assert child.parent == project
    assert (f"project:{project.pk}", "parent", f"project:{child.pk}") in fake_fga.writes


def test_create_page_preselects_the_parent(admin_client, project):
    response = admin_client.get(f"{reverse(NEW)}?parent={project.pk}")

    assert response.status_code == 200
    assert response.context["form"].initial["under"] == f"project:{project.pk}"


def test_duplicate_alias_is_a_form_error(admin_client, root, project):
    response = admin_client.post(
        reverse(NEW), {"under": f"root:{root.name}", "label": "onehealth", "name": "Again"}
    )

    assert response.status_code == 200
    assert response.context["form"].errors
    assert Project.objects.count() == 1


def test_create_with_nothing_chosen_is_a_form_error(admin_client, root):
    response = admin_client.post(reverse(NEW), {"under": "", "label": "x", "name": "X"})

    assert response.status_code == 200
    assert "under" in response.context["form"].errors


def test_engine_failure_on_create_keeps_the_project_and_says_so(admin_client, project, fake_fga):
    fake_fga.fail_writes = True

    response = admin_client.post(
        reverse(NEW),
        {"under": f"project:{project.pk}", "label": "salmonella", "name": "Salmonella"},
        follow=True,
    )

    child = Project.objects.get(alias="org.example.onehealth.salmonella")
    assert RegistryAudit.objects.get(project=child).status == "failed"
    assert b"reconcile_registry" in response.content


# --- page --------------------------------------------------------------------


def test_project_page_lists_roles_stored_on_the_project(admin_client, project, fake_fga):
    obj = f"project:{project.pk}"
    fake_fga.tuples += [
        ("user:bob", "member", obj),
        ("user:ann", "admin", obj),
        ("project:other", "parent", obj),  # structural, not a role
    ]

    response = admin_client.get(_page(project))

    assert response.status_code == 200
    holders = [(t.relation, t.user) for t in response.context["holders"]]
    assert holders == [("admin", "user:ann"), ("member", "user:bob")]


def test_project_page_reports_a_store_read_failure(admin_client, project, monkeypatch):
    def boom(**kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("authz.services.fga.read_tuples", boom)

    response = admin_client.get(_page(project))

    assert response.status_code == 200
    assert b"Could not read the store" in response.content


def test_project_page_offers_known_users(admin_client, project, user):
    response = admin_client.get(_page(project))

    assert ("alice", "cognito-sub-alice") in response.context["known_users"]


# --- grant / revoke ----------------------------------------------------------


def test_grant_goes_through_the_audited_path(admin_client, superuser, project, fake_fga):
    response = admin_client.post(
        _page(project),
        {"action": "grant", "subject": "user:bob", "role": "member", "reason": "pilot"},
    )

    assert response.status_code == 302
    assert ("user:bob", "member", f"project:{project.pk}") in fake_fga.writes
    audit = GrantAudit.objects.get()
    assert (audit.action, audit.status, audit.subject) == ("grant", "applied", "user:bob")
    assert audit.performed_by == superuser
    assert audit.reason == "pilot"


def test_a_bare_sub_is_taken_as_a_user(admin_client, project, fake_fga):
    admin_client.post(_page(project), {"action": "grant", "subject": " bob-sub ", "role": "viewer"})

    assert ("user:bob-sub", "viewer", f"project:{project.pk}") in fake_fga.writes


def test_a_group_s_members_can_be_granted(admin_client, project, fake_fga):
    admin_client.post(
        _page(project), {"action": "grant", "subject": "group:lab-x#member", "role": "member"}
    )

    assert ("group:lab-x#member", "member", f"project:{project.pk}") in fake_fga.writes


@pytest.mark.parametrize(
    "subject", ["user:*", "group:lab-x", "group:lab-x#admin", "project:x", "user:a b", ""]
)
def test_bad_subjects_are_refused_before_the_engine(admin_client, project, fake_fga, subject):
    response = admin_client.post(
        _page(project), {"action": "grant", "subject": subject, "role": "member"}
    )

    assert response.status_code == 200
    assert "subject" in response.context["grant_form"].errors
    assert fake_fga.writes == []
    assert not GrantAudit.objects.exists()


def test_only_project_roles_can_be_granted(admin_client, project, fake_fga):
    response = admin_client.post(
        _page(project), {"action": "grant", "subject": "user:bob", "role": "parent"}
    )

    assert response.status_code == 200
    assert "role" in response.context["grant_form"].errors
    assert fake_fga.writes == []


def test_revoke_goes_through_the_audited_path(admin_client, project, fake_fga):
    obj = f"project:{project.pk}"
    fake_fga.tuples.append(("user:bob", "member", obj))

    response = admin_client.post(
        _page(project), {"action": "revoke", "subject": "user:bob", "role": "member"}
    )

    assert response.status_code == 302
    assert ("user:bob", "member", obj) in fake_fga.deletes
    audit = GrantAudit.objects.get()
    assert (audit.action, audit.status) == ("revoke", "applied")


def test_revoke_of_a_non_role_is_refused(admin_client, project, fake_fga):
    response = admin_client.post(
        _page(project),
        {"action": "revoke", "subject": "user:*", "role": "read_only"},
        follow=True,
    )

    assert response.status_code == 200
    assert fake_fga.deletes == []
    assert not GrantAudit.objects.exists()


def test_engine_failure_on_grant_is_reported_and_audited(admin_client, project, fake_fga):
    fake_fga.fail_writes = True

    response = admin_client.post(
        _page(project),
        {"action": "grant", "subject": "user:bob", "role": "member"},
        follow=True,
    )

    assert response.status_code == 200
    assert b"did not reach the engine" in response.content
    assert GrantAudit.objects.get().status == "failed"


# --- state -------------------------------------------------------------------


def test_set_read_only_writes_the_flag(admin_client, superuser, project, fake_fga):
    response = admin_client.post(
        _page(project), {"action": "state", "state": "read_only", "reason": "end of season"}
    )

    assert response.status_code == 302
    project.refresh_from_db()
    assert project.state == "read_only"
    assert ("user:*", "read_only", f"project:{project.pk}") in fake_fga.writes
    audit = RegistryAudit.objects.filter(action="set_state").get()
    assert audit.performed_by == superuser
    assert audit.reason == "end of season"


def test_reopen_deletes_the_flag(admin_client, project, fake_fga):
    services.set_state(project, "closed")

    admin_client.post(_page(project), {"action": "state", "state": "active"})

    project.refresh_from_db()
    assert project.state == "active"
    assert ("user:*", "closed", f"project:{project.pk}") in fake_fga.deletes


def test_setting_the_same_state_is_a_form_error(admin_client, project, fake_fga):
    response = admin_client.post(_page(project), {"action": "state", "state": "active"})

    assert response.status_code == 200
    assert response.context["state_form"].errors
    assert fake_fga.writes == []


def test_engine_failure_on_state_keeps_the_change_and_says_so(admin_client, project, fake_fga):
    fake_fga.fail_writes = True

    response = admin_client.post(
        _page(project), {"action": "state", "state": "closed"}, follow=True
    )

    project.refresh_from_db()
    assert project.state == "closed"
    assert RegistryAudit.objects.filter(action="set_state").get().status == "failed"
    assert b"reconcile_registry" in response.content


def test_unknown_action_changes_nothing(admin_client, project, fake_fga):
    response = admin_client.post(_page(project), {"action": "delete"})

    assert response.status_code == 302
    assert fake_fga.writes == []


def test_recent_changes_merge_registry_and_role_audits(admin_client, project, fake_fga):
    admin_client.post(_page(project), {"action": "grant", "subject": "user:bob", "role": "member"})

    response = admin_client.get(_page(project))

    whats = [c["what"] for c in response.context["changes"]]
    assert whats[0] == "grant member user:bob"
    assert whats[-1] == "create alias — → org.example.onehealth"


def test_tree_links_to_the_project_page(admin_client, project):
    response = admin_client.get(reverse("fga_inspector:tree"))

    assert _page(project).encode() in response.content
