from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from registry import reconcile
from registry.models import AliasRoot, Project, RegistryAudit

pytestmark = pytest.mark.django_db


@pytest.fixture
def tree(fake_fga):
    """TOP (closed) > KID, with the store holding exactly what the registry implies."""
    root = AliasRoot.objects.create(name="org.example")
    top = Project.objects.create(id="TOP", alias="org.example.top", root=root, state="closed")
    kid = Project.objects.create(id="KID", alias="org.example.top.kid", root=root, parent=top)
    fake_fga.tuples = [
        ("project:TOP", "parent", "project:KID"),
        ("user:*", "closed", "project:TOP"),
        ("user:alice", "admin", "project:TOP"),  # roles are not the registry's business
    ]
    return top, kid


def _old(audit):
    RegistryAudit.objects.filter(pk=audit.pk).update(created_at=timezone.now() - timedelta(hours=1))
    audit.refresh_from_db()
    return audit


def _run(*args):
    out = StringIO()
    call_command("reconcile_registry", *args, stdout=out)
    return out.getvalue()


def test_a_store_that_matches_has_no_drift(tree):
    drift = reconcile.compare()
    assert drift.clean
    assert drift.scanned == 3


def test_missing_and_extra_tuples_are_found(tree, fake_fga):
    top, kid = tree
    kid.state = "read_only"
    kid.save()
    fake_fga.tuples.remove(("project:TOP", "parent", "project:KID"))
    fake_fga.tuples.append(("project:KID", "parent", "project:TOP"))

    drift = reconcile.compare()

    assert set(drift.missing) == {
        ("project:TOP", "parent", "project:KID"),
        ("user:*", "read_only", "project:KID"),
    }
    assert drift.extra == (("project:KID", "parent", "project:TOP"),)


def test_repair_writes_and_deletes_per_project_audited(tree, fake_fga):
    fake_fga.tuples.remove(("user:*", "closed", "project:TOP"))
    fake_fga.tuples.append(("user:*", "read_only", "project:KID"))

    result = reconcile.repair(reconcile.compare())

    assert reconcile.compare().clean
    rows = {a.project_id: a for a in result.applied}
    assert set(rows) == {"TOP", "KID"}
    assert rows["TOP"].tuple_writes == [["user:*", "closed", "project:TOP"]]
    assert rows["KID"].tuple_deletes == [["user:*", "read_only", "project:KID"]]
    assert {a.action for a in result.applied} == {"reconcile"}
    assert {a.status for a in result.applied} == {"applied"}


def test_tuples_on_unknown_projects_are_reported_not_touched(tree, fake_fga):
    fake_fga.tuples.append(("project:TOP", "parent", "project:GHOST"))

    drift = reconcile.compare()
    result = reconcile.repair(drift)

    assert drift.unknown == (("project:TOP", "parent", "project:GHOST"),)
    assert result.applied == [] and fake_fga.deletes == []


def test_repair_refuses_an_incomplete_scan(tree):
    with pytest.raises(ValueError):
        reconcile.repair(reconcile.Drift(scan_capped=True))


def test_failed_repair_is_recorded(tree, fake_fga):
    fake_fga.tuples.remove(("user:*", "closed", "project:TOP"))
    fake_fga.fail_writes = True

    result = reconcile.repair(reconcile.compare())

    assert [a.status for a in result.failed] == ["failed"]


class TestSettlePending:
    def test_a_write_that_landed_becomes_applied(self, tree):
        top, kid = tree
        audit = _old(
            RegistryAudit.objects.create(
                action="create",
                project=kid,
                tuple_writes=[["project:TOP", "parent", "project:KID"]],
            )
        )
        (s,) = reconcile.settle_pending()
        assert s.outcome == "applied"
        audit.refresh_from_db()
        assert audit.status == "applied"

    def test_a_write_that_did_not_land_becomes_failed(self, tree):
        top, kid = tree
        _old(
            RegistryAudit.objects.create(
                action="set_state",
                project=kid,
                tuple_writes=[["user:*", "read_only", "project:KID"]],
            )
        )
        assert [s.outcome for s in reconcile.settle_pending()] == ["failed"]

    def test_a_delete_still_present_is_failed(self, tree):
        top, kid = tree
        _old(
            RegistryAudit.objects.create(
                action="set_state",
                project=top,
                tuple_deletes=[["user:*", "closed", "project:TOP"]],
            )
        )
        assert [s.outcome for s in reconcile.settle_pending()] == ["failed"]

    def test_a_superseded_row_is_left_pending(self, tree):
        top, kid = tree
        first = _old(RegistryAudit.objects.create(action="rename", project=kid))
        RegistryAudit.objects.create(action="rename", project=kid, status="applied")
        assert [s.outcome for s in reconcile.settle_pending()] == ["superseded"]
        first.refresh_from_db()
        assert first.status == "pending"

    def test_young_rows_are_left_alone(self, tree):
        top, kid = tree
        RegistryAudit.objects.create(action="rename", project=kid)
        assert reconcile.settle_pending() == []

    def test_dry_run_changes_nothing(self, tree):
        top, kid = tree
        audit = _old(RegistryAudit.objects.create(action="rename", project=kid))
        assert [s.outcome for s in reconcile.settle_pending(dry_run=True)] == ["applied"]
        audit.refresh_from_db()
        assert audit.status == "pending"


class TestCommand:
    def test_reports_drift_and_only_fixes_with_fix(self, tree, fake_fga):
        fake_fga.tuples.remove(("user:*", "closed", "project:TOP"))

        out = _run()
        assert "missing from the store: user:* closed project:TOP" in out
        assert "run with --fix" in out
        assert fake_fga.writes == []

        out = _run("--fix")
        assert "repaired TOP" in out
        assert fake_fga.writes == [("user:*", "closed", "project:TOP")]
        assert "0 missing, 0 extra" in _run()

    def test_dry_run_with_fix_writes_nothing(self, tree, fake_fga):
        fake_fga.tuples.remove(("user:*", "closed", "project:TOP"))
        _run("--fix", "--dry-run")
        assert fake_fga.writes == []
        assert not RegistryAudit.objects.exists()
