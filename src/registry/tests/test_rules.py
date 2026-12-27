import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError

from registry import rules
from registry.models import AliasRoot, Project, ProjectAlias

pytestmark = pytest.mark.django_db


@pytest.fixture
def root():
    return AliasRoot.objects.create(name="org.example")


def make(label, *, root=None, parent=None, **kw):
    alias, root = rules.check_new_project(label, root=root, parent=parent)
    project = Project.objects.create(alias=alias, root=root, parent=parent, name=label, **kw)
    ProjectAlias.objects.create(alias=alias, project=project)
    return project


def chain(root, n):
    """Top-level project plus n - 1 nested children; returns the list, top first."""
    nodes = [make("l1", root=root)]
    for i in range(2, n + 1):
        nodes.append(make(f"l{i}", parent=nodes[-1]))
    return nodes


class TestRoots:
    def test_the_same_root_or_one_under_it_is_refused(self, root):
        with pytest.raises(ValidationError, match="overlaps"):
            rules.check_root("org.example")
        with pytest.raises(ValidationError, match="overlaps"):
            rules.check_root("org.example.lab")

    def test_a_root_that_contains_an_existing_one_is_refused(self):
        AliasRoot.objects.create(name="org.example.lab")
        with pytest.raises(ValidationError, match="overlaps"):
            rules.check_root("org.example")

    def test_sibling_names_are_fine(self, root):
        assert rules.check_root("org.examples") == "org.examples"
        assert rules.check_root("ca.example") == "ca.example"

    def test_a_root_does_not_clash_with_itself(self, root):
        assert rules.check_root("org.example", exclude=root) == "org.example"


class TestNewProjects:
    def test_top_level_alias_is_root_plus_one_label(self, root):
        assert rules.check_new_project("onehealth", root=root) == ("org.example.onehealth", root)

    def test_child_alias_extends_the_parent_and_keeps_its_root(self, root):
        top = make("onehealth", root=root)
        assert rules.check_new_project("avian-flu", parent=top) == (
            "org.example.onehealth.avian-flu",
            root,
        )

    def test_needs_exactly_one_of_root_and_parent(self, root):
        top = make("onehealth", root=root)
        with pytest.raises(ValidationError):
            rules.check_new_project("x")
        with pytest.raises(ValidationError):
            rules.check_new_project("x", root=root, parent=top)

    def test_bad_label_is_refused(self, root):
        with pytest.raises(ValidationError):
            rules.check_new_project("Avian Flu", root=root)

    def test_taken_alias_is_refused(self, root):
        make("onehealth", root=root)
        with pytest.raises(ValidationError, match="once belonged"):
            rules.check_new_project("onehealth", root=root)

    def test_a_retired_alias_is_never_reused(self, root):
        top = make("onehealth", root=root)
        top.alias = rules.renamed_alias(top, "one-health")
        top.save()
        ProjectAlias.objects.create(alias=top.alias, project=top)
        with pytest.raises(ValidationError, match="once belonged"):
            rules.check_new_project("onehealth", root=root)

    def test_depth_limit(self, root, settings):
        settings.REGISTRY_MAX_DEPTH = 3
        nodes = chain(root, 3)
        assert rules.depth(nodes[-1]) == 3
        with pytest.raises(ValidationError, match="deeper than 3"):
            rules.check_new_project("too-deep", parent=nodes[-1])


class TestRename:
    def test_only_the_last_label_changes(self, root):
        top = make("onehealth", root=root)
        child = make("avian-flu", parent=top)
        assert rules.renamed_alias(child, "hpai") == "org.example.onehealth.hpai"

    def test_renaming_to_its_own_alias_is_allowed(self, root):
        top = make("onehealth", root=root)
        assert rules.renamed_alias(top, "onehealth") == "org.example.onehealth"

    def test_renaming_onto_another_alias_is_refused(self, root):
        top = make("onehealth", root=root)
        make("avian-flu", parent=top)
        salmonella = make("salmonella", parent=top)
        with pytest.raises(ValidationError):
            rules.renamed_alias(salmonella, "avian-flu")


class TestMove:
    def test_moving_under_itself_or_below_is_a_cycle(self, root):
        a, b, c = chain(root, 3)
        with pytest.raises(ValidationError, match="cycle"):
            rules.check_move(a, a)
        with pytest.raises(ValidationError, match="cycle"):
            rules.check_move(a, c)

    def test_a_subtree_must_fit_under_the_depth_limit(self, root, settings):
        settings.REGISTRY_MAX_DEPTH = 4
        a, b, c = chain(root, 3)  # a three-level subtree
        other = make("other", root=root)
        deep = make("deep", parent=other)
        rules.check_move(a, other)  # 1 + 3 = 4 levels: fits
        with pytest.raises(ValidationError, match="deeper than 4"):
            rules.check_move(a, deep)  # 2 + 3 = 5 levels

    def test_moving_to_the_top_level_is_allowed(self, root):
        a, b = chain(root, 2)
        rules.check_move(b, None)

    def test_descendants_and_height(self, root):
        a, b, c = chain(root, 3)
        sibling = make("sib", parent=a)
        assert rules.descendant_ids(a) == {b.pk, c.pk, sibling.pk}
        assert rules.subtree_height(a) == 3
        assert rules.subtree_height(c) == 1


class TestTableRules:
    def test_aliases_are_unique(self, root):
        Project.objects.create(alias="org.example.a", root=root, name="a")
        with pytest.raises(IntegrityError), transaction.atomic():
            Project.objects.create(alias="org.example.a", root=root, name="again")

    def test_a_project_cannot_be_its_own_parent(self, root):
        p = Project.objects.create(alias="org.example.a", root=root, name="a")
        p.parent_id = p.pk
        with pytest.raises(IntegrityError), transaction.atomic():
            p.save()

    def test_projects_with_alias_history_cannot_be_deleted(self, root):
        p = make("onehealth", root=root)
        with pytest.raises(ProtectedError):
            p.delete()

    def test_a_parent_cannot_be_deleted_under_its_children(self, root):
        a, b = chain(root, 2)
        ProjectAlias.objects.all().delete()
        with pytest.raises(ProtectedError):
            a.delete()

    def test_ids_are_opaque_and_issued_here(self, root):
        p = Project.objects.create(alias="org.example.a", root=root, name="a")
        assert len(p.pk) == 26
        assert p.fga_object == f"project:{p.pk}"
        assert p.label == "a"
