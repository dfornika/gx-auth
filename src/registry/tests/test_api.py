"""Registry API tests, through the real endpoints with the engine faked.

The fake answers `check` from an explicit allow-set and records writes, so
these pin down which questions the registry asks and which tuples it writes.
Whether the model then answers correctly is `fga/model.tests.yaml`'s job.
"""

import json

import pytest

from accounts.models import APIKey
from registry.models import AliasRoot, Project, ProjectAlias, RegistryAudit

pytestmark = pytest.mark.django_db

ALICE = "user:cognito-sub-alice"  # the `user` fixture's subject
SERVICE = "user:svc-sds-client"
PLATFORM = "platform:gx"


@pytest.fixture
def api(client, user, fake_fga):
    return _caller(client, user)


@pytest.fixture
def service(client, django_user_model, fake_fga):
    svc = django_user_model.objects.create_user(username="svc-sds", sub="svc-sds-client")
    return _caller(client, svc)


def _caller(client, principal):
    _, raw = APIKey.generate(user=principal, name="test")

    def call(method, path, body=None):
        kwargs = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
        if body is not None:
            kwargs |= {"data": json.dumps(body), "content_type": "application/json"}
        return getattr(client, method)(f"/api/registry/{path}", **kwargs)

    return call


@pytest.fixture
def platform_admin(fake_fga):
    fake_fga.allowed.add((ALICE, "admin", PLATFORM))


@pytest.fixture
def root(db):
    return AliasRoot.objects.create(name="org.example")


def _project(api, label, **kw):
    resp = api("post", "projects", {"label": label, "name": label.title(), **kw})
    assert resp.status_code == 201, resp.json()
    return resp.json()


def _admin_of(fake, project_id, who=ALICE):
    fake.allowed.add((who, "can_administer", f"project:{project_id}"))


def _edge(project_id):
    return ((PLATFORM, "platform", f"project:{project_id}"),)


# --- roots -----------------------------------------------------------------


def test_platform_admin_registers_a_root(api, platform_admin):
    resp = api("post", "roots", {"name": "org.example", "description": "Example lab"})
    assert resp.status_code == 201
    assert AliasRoot.objects.get().name == "org.example"
    assert [r["name"] for r in api("get", "roots").json()] == ["org.example"]


def test_only_platform_admins_register_roots(api):
    resp = api("post", "roots", {"name": "org.example"})
    assert resp.status_code == 403
    assert not AliasRoot.objects.exists()


def test_overlapping_root_is_refused(api, platform_admin, root):
    resp = api("post", "roots", {"name": "org.example.lab"})
    assert resp.status_code == 422
    assert "overlaps" in resp.json()["detail"]


# --- create ----------------------------------------------------------------


def test_platform_admin_creates_a_top_level_project(api, platform_admin, root, fake_fga):
    body = _project(api, "onehealth", root="org.example")

    assert body["alias"] == "org.example.onehealth"
    assert body["parent"] is None
    assert (body["state"], body["effective_state"]) == ("active", "active")
    assert len(body["id"]) == 26
    assert fake_fga.writes == []  # a top-level project has no structural tuple
    audit = RegistryAudit.objects.get()
    assert (audit.action, audit.status) == ("create", "applied")
    assert ProjectAlias.objects.get().alias == "org.example.onehealth"


def test_only_platform_admins_create_top_level_projects(api, root):
    resp = api("post", "projects", {"label": "x", "name": "X", "root": "org.example"})
    assert resp.status_code == 403
    assert not Project.objects.exists()


def test_sub_project_needs_can_administer_on_the_parent(api, platform_admin, root, fake_fga):
    top = _project(api, "onehealth", root="org.example")
    fake_fga.calls.clear()

    denied = api(
        "post", "projects", {"label": "avian-flu", "name": "Avian flu", "parent": top["id"]}
    )
    assert denied.status_code == 403
    checks = [c[1:] for c in fake_fga.calls if c[0] == "check"]
    assert checks == [(ALICE, "can_administer", f"project:{top['id']}", _edge(top["id"]))]

    _admin_of(fake_fga, top["id"])
    child = _project(api, "avian-flu", parent="org.example.onehealth")
    assert child["alias"] == "org.example.onehealth.avian-flu"
    assert child["parent"] == top["id"]
    assert fake_fga.writes == [(f"project:{top['id']}", "parent", f"project:{child['id']}")]
    assert RegistryAudit.objects.filter(action="create", status="applied").count() == 2


def test_engine_failure_is_recorded_and_reported(api, platform_admin, root, fake_fga):
    top = _project(api, "onehealth", root="org.example")
    _admin_of(fake_fga, top["id"])
    fake_fga.fail_writes = True

    resp = api("post", "projects", {"label": "salmonella", "name": "S", "parent": top["id"]})

    assert resp.status_code == 503
    assert "Reconciliation will retry" in resp.json()["detail"]
    child = Project.objects.get(alias="org.example.onehealth.salmonella")
    audit = RegistryAudit.objects.get(project=child)
    assert audit.status == "failed"
    assert audit.tuple_writes == [[f"project:{top['id']}", "parent", f"project:{child.pk}"]]


def test_bad_or_taken_labels_are_refused(api, platform_admin, root):
    _project(api, "onehealth", root="org.example")
    for label in ("onehealth", "One Health", "-x"):
        resp = api("post", "projects", {"label": label, "name": "N", "root": "org.example"})
        assert resp.status_code == 422, label


def test_root_or_parent_not_both(api, platform_admin, root):
    resp = api(
        "post", "projects", {"label": "x", "name": "X", "root": "org.example", "parent": "y"}
    )
    assert resp.status_code == 422


# --- rename ----------------------------------------------------------------


def test_rename_changes_the_last_label_and_keeps_old_aliases(api, platform_admin, root, fake_fga):
    top = _project(api, "onehealth", root="org.example")
    _admin_of(fake_fga, top["id"])

    resp = api(
        "post", f"projects/{top['id']}/rename", {"label": "one-health", "name": "One Health"}
    )

    assert resp.status_code == 200
    assert resp.json()["alias"] == "org.example.one-health"
    assert fake_fga.writes == []
    assert set(ProjectAlias.objects.values_list("alias", flat=True)) == {
        "org.example.onehealth",
        "org.example.one-health",
    }
    # the old alias still finds the project, and can't be taken again
    assert api("get", "projects/org.example.onehealth").json()["id"] == top["id"]
    again = api("post", "projects", {"label": "onehealth", "name": "N", "root": "org.example"})
    assert again.status_code == 422


def test_rename_needs_can_administer(api, platform_admin, root):
    top = _project(api, "onehealth", root="org.example")
    resp = api("post", f"projects/{top['id']}/rename", {"name": "New"})
    assert resp.status_code == 403


# --- move ------------------------------------------------------------------


@pytest.fixture
def tree(api, platform_admin, root, fake_fga):
    """onehealth > avian-flu, and a second top-level project `labs`; alice admins all."""
    a = _project(api, "onehealth", root="org.example")
    _admin_of(fake_fga, a["id"])
    b = _project(api, "avian-flu", parent=a["id"])
    c = _project(api, "labs", root="org.example")
    for p in (b, c):
        _admin_of(fake_fga, p["id"])
    fake_fga.writes.clear()
    return a, b, c


def test_move_swaps_the_parent_edge_in_one_write(api, tree, fake_fga):
    a, b, c = tree
    resp = api("post", f"projects/{b['id']}/move", {"parent": c["id"], "reason": "reorg"})

    assert resp.status_code == 200
    assert resp.json()["alias"] == "org.example.onehealth.avian-flu"  # the alias stays
    assert fake_fga.deletes == [(f"project:{a['id']}", "parent", f"project:{b['id']}")]
    assert fake_fga.writes == [(f"project:{c['id']}", "parent", f"project:{b['id']}")]
    audit = RegistryAudit.objects.filter(action="move").get()
    assert audit.changes == {"parent": [a["id"], c["id"]]}
    assert audit.reason == "reorg"


def test_move_into_its_own_subtree_is_refused(api, tree, fake_fga):
    a, b, c = tree
    resp = api("post", f"projects/{a['id']}/move", {"parent": b["id"]})
    assert resp.status_code == 422
    assert "cycle" in resp.json()["detail"]
    assert fake_fga.writes == [] and fake_fga.deletes == []


def test_move_needs_can_administer_on_the_new_parent(api, tree, fake_fga):
    a, b, c = tree
    fake_fga.allowed.discard((ALICE, "can_administer", f"project:{c['id']}"))
    resp = api("post", f"projects/{b['id']}/move", {"parent": c["id"]})
    assert resp.status_code == 403
    assert Project.objects.get(pk=b["id"]).parent_id == a["id"]


def test_moving_to_the_top_level_needs_a_platform_admin(api, tree, fake_fga):
    a, b, c = tree
    fake_fga.allowed.discard((ALICE, "admin", PLATFORM))
    assert api("post", f"projects/{b['id']}/move", {"parent": None}).status_code == 403
    fake_fga.allowed.add((ALICE, "admin", PLATFORM))
    resp = api("post", f"projects/{b['id']}/move", {"parent": None})
    assert resp.status_code == 200
    assert fake_fga.deletes == [(f"project:{a['id']}", "parent", f"project:{b['id']}")]
    assert fake_fga.writes == []


# --- archive ---------------------------------------------------------------


def test_archive_close_and_reopen_write_the_flags(api, tree, fake_fga):
    a, b, c = tree
    star = lambda flag: ("user:*", flag, f"project:{a['id']}")  # noqa: E731

    ro = api("post", f"projects/{a['id']}/state", {"state": "read_only"})
    assert ro.status_code == 200 and ro.json()["state"] == "read_only"
    assert fake_fga.writes == [star("read_only")]
    # the child keeps its own state but inherits the flag
    child = api("get", f"projects/{b['id']}").json()
    assert (child["state"], child["effective_state"]) == ("active", "read_only")

    api("post", f"projects/{a['id']}/state", {"state": "closed"})
    assert fake_fga.deletes == [star("read_only")]
    assert fake_fga.writes[-1] == star("closed")

    reopened = api("post", f"projects/{a['id']}/state", {"state": "active"})
    assert reopened.json()["effective_state"] == "active"
    assert fake_fga.deletes[-1] == star("closed")
    assert RegistryAudit.objects.filter(action="set_state", status="applied").count() == 3


def test_setting_the_same_state_is_refused(api, tree):
    a, _, _ = tree
    assert api("post", f"projects/{a['id']}/state", {"state": "active"}).status_code == 422


def test_unknown_state_is_refused(api, tree):
    a, _, _ = tree
    assert api("post", f"projects/{a['id']}/state", {"state": "deleted"}).status_code == 422


# --- reads -----------------------------------------------------------------


def test_reading_a_project_needs_view_admin_or_delegate(api, service, tree, fake_fga):
    a, b, c = tree
    fake_fga.allowed.discard((ALICE, "can_administer", f"project:{c['id']}"))
    assert api("get", f"projects/{c['id']}").status_code == 404  # no hint it exists

    fake_fga.allowed.add((ALICE, "can_view", f"project:{c['id']}"))
    assert api("get", f"projects/{c['id']}").status_code == 200

    fake_fga.allowed.add((SERVICE, "delegate", PLATFORM))
    assert service("get", f"projects/{c['alias']}").json()["id"] == c["id"]


def test_unknown_project_is_404(api, tree):
    assert api("get", "projects/org.example.nope").status_code == 404


def test_platform_admin_lists_every_project_with_its_state(api, tree):
    a, b, c = tree
    api("post", f"projects/{c['id']}/state", {"state": "closed"})

    rows = api("get", "projects").json()
    assert {r["alias"]: r["state"] for r in rows} == {
        "org.example.onehealth": "active",
        "org.example.onehealth.avian-flu": "active",
        "org.example.labs": "closed",
    }
    closed = api("get", "projects?state=closed").json()
    assert [r["alias"] for r in closed] == ["org.example.labs"]
    children = api("get", f"projects?parent={a['id']}").json()
    assert [r["alias"] for r in children] == ["org.example.onehealth.avian-flu"]


def test_others_list_the_projects_they_administer(api, tree, fake_fga):
    a, b, c = tree
    fake_fga.allowed.discard((ALICE, "admin", PLATFORM))
    fake_fga.allowed -= {(ALICE, "can_administer", f"project:{p['id']}") for p in (a, c)}

    rows = api("get", "projects").json()
    assert [r["alias"] for r in rows] == ["org.example.onehealth.avian-flu"]


# --- acting for someone ----------------------------------------------------


def test_delegate_acts_for_a_user(service, tree, fake_fga):
    a, b, c = tree
    fake_fga.allowed.add((SERVICE, "delegate", PLATFORM))

    resp = service(
        "post",
        "projects",
        {"label": "h5n1", "name": "H5N1", "parent": b["id"], "on_behalf_of": ALICE},
    )

    assert resp.status_code == 201
    audit = RegistryAudit.objects.get(project_id=resp.json()["id"])
    assert audit.on_behalf_of == ALICE
    assert audit.performed_by.username == "svc-sds"


def test_non_delegate_cannot_act_for_others(service, tree, fake_fga):
    a, b, c = tree
    resp = service(
        "post",
        "projects",
        {"label": "h5n1", "name": "H5N1", "parent": b["id"], "on_behalf_of": ALICE},
    )
    assert resp.status_code == 403
    assert "delegate" in resp.json()["detail"]
