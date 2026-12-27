from io import StringIO

import pytest
from django.core.management import call_command

from authz.models import GrantAudit
from registry.models import Project, RegistryAudit

pytestmark = pytest.mark.django_db


def _run(*args):
    out = StringIO()
    call_command("seed_dev_projects", *args, stdout=out)
    return out.getvalue()


def test_creates_the_tree_and_its_parent_edges(fake_fga):
    _run()

    aliases = set(Project.objects.values_list("alias", flat=True))
    assert aliases == {
        "dev.gx.onehealth",
        "dev.gx.onehealth.avian-flu",
        "dev.gx.onehealth.salmonella",
    }
    top = Project.objects.get(alias="dev.gx.onehealth")
    assert sorted(fake_fga.writes) == sorted(
        (top.fga_object, "parent", p.fga_object) for p in top.children.all()
    )
    assert set(RegistryAudit.objects.values_list("status", flat=True)) == {"applied"}


def test_running_again_changes_nothing(fake_fga):
    _run("--admin", "dev-sub")
    writes, audits = list(fake_fga.writes), RegistryAudit.objects.count()

    out = _run("--admin", "dev-sub")

    assert "created" not in out and "granted" not in out
    assert fake_fga.writes == writes
    assert RegistryAudit.objects.count() == audits
    assert GrantAudit.objects.count() == 1


def test_admin_is_granted_through_the_audited_path(fake_fga):
    _run("--admin", "dev-sub")

    top = Project.objects.get(alias="dev.gx.onehealth")
    assert ("user:dev-sub", "admin", top.fga_object) in fake_fga.writes
    audit = GrantAudit.objects.get()
    assert (audit.subject, audit.object, audit.status) == (
        "user:dev-sub",
        top.fga_object,
        "applied",
    )


def test_another_root_can_be_used(fake_fga):
    _run("--root", "org.example")
    assert Project.objects.filter(alias="org.example.onehealth").exists()
