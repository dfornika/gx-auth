"""Registry rules that need the database (ADR 0005, Decision 1).

The registry API (and anything else that changes the tree) calls these before
it writes, so a bad alias, an overlapping root, a cycle or a tree that is too
deep never reaches the engine. Each raises `ValidationError`.
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError

from .models import AliasRoot, Project, ProjectAlias
from .validators import child_alias, is_label_prefix, validate_label, validate_root_name


def max_depth() -> int:
    """Deepest level allowed; a top-level project is level 1 (doc 002: about 5)."""
    return settings.REGISTRY_MAX_DEPTH


def check_root(name: str, *, exclude: AliasRoot | None = None) -> str:
    """A new root's name: valid, and neither a prefix of nor under another root."""
    validate_root_name(name)
    others = AliasRoot.objects.all()
    if exclude is not None:
        others = others.exclude(pk=exclude.pk)
    for other in others.values_list("name", flat=True):
        if is_label_prefix(other, name) or is_label_prefix(name, other):
            raise ValidationError(
                "%(name)r overlaps the alias root %(other)r: no root may be a prefix of another.",
                code="root_overlap",
                params={"name": name, "other": other},
            )
    return name


def check_alias_free(alias: str, *, project: Project | None = None) -> str:
    """An alias no other project has, or ever had."""
    taken = Project.objects.filter(alias=alias)
    used = ProjectAlias.objects.filter(alias=alias)
    if project is not None:
        taken = taken.exclude(pk=project.pk)
        used = used.exclude(project=project)
    if taken.exists() or used.exists():
        raise ValidationError(
            "The alias %(alias)r belongs, or once belonged, to another project.",
            code="alias_taken",
            params={"alias": alias},
        )
    return alias


def depth(project: Project) -> int:
    """The project's level in the tree: 1 for a top-level project."""
    level, seen, node = 1, {project.pk}, project
    while node.parent_id is not None:
        if node.parent_id in seen:
            raise ValidationError(
                "The tree above %(alias)r has a cycle.",
                code="cycle",
                params={"alias": project.alias},
            )
        seen.add(node.parent_id)
        node = node.parent
        level += 1
    return level


def descendant_ids(project: Project) -> set[str]:
    """Ids of every project below `project` (not including it)."""
    found: set[str] = set()
    frontier = [project.pk]
    while frontier:
        children = list(
            Project.objects.filter(parent_id__in=frontier)
            .exclude(pk__in=found)
            .values_list("pk", flat=True)
        )
        found.update(children)
        frontier = children
    return found


def subtree_height(project: Project) -> int:
    """Levels in the subtree rooted at `project`, counting it: 1 for a leaf."""
    height, frontier, seen = 1, [project.pk], {project.pk}
    while True:
        children = [
            pk
            for pk in Project.objects.filter(parent_id__in=frontier).values_list("pk", flat=True)
            if pk not in seen
        ]
        if not children:
            return height
        seen.update(children)
        frontier = children
        height += 1


def check_new_project(
    label: str, *, root: AliasRoot | None = None, parent: Project | None = None
) -> tuple[str, AliasRoot]:
    """The alias and root a new project gets, after checking every rule.

    A top-level project names its root and no parent; a sub-project names its
    parent and inherits the parent's root.
    """
    validate_label(label)
    if (root is None) == (parent is None):
        raise ValidationError(
            "Give a root for a top-level project or a parent for a sub-project, not both.",
            code="root_or_parent",
        )
    if parent is not None:
        if depth(parent) + 1 > max_depth():
            raise ValidationError(
                "A project under %(alias)r would be deeper than %(max)d levels.",
                code="too_deep",
                params={"alias": parent.alias, "max": max_depth()},
            )
        alias, root = child_alias(parent.alias, label), parent.root
    else:
        alias = child_alias(root.name, label)
    check_alias_free(alias)
    return alias, root


def renamed_alias(project: Project, label: str) -> str:
    """The project's alias with its last label replaced, after checking it is free."""
    validate_label(label)
    alias = child_alias(project.alias.rsplit(".", 1)[0], label)
    return check_alias_free(alias, project=project)


def check_move(project: Project, new_parent: Project | None) -> None:
    """Moving `project` (with its subtree) under `new_parent`, or to the top level.

    Refuses a cycle (the new parent is the project or below it) and a subtree
    that would end up deeper than the limit. The alias does not change.
    """
    if new_parent is None:
        new_top = 1
    else:
        if new_parent.pk == project.pk or new_parent.pk in descendant_ids(project):
            raise ValidationError(
                "Moving %(alias)r under %(parent)r would make a cycle.",
                code="cycle",
                params={"alias": project.alias, "parent": new_parent.alias},
            )
        new_top = depth(new_parent) + 1
    if new_top + subtree_height(project) - 1 > max_depth():
        raise ValidationError(
            "Moving %(alias)r there would make the tree deeper than %(max)d levels.",
            code="too_deep",
            params={"alias": project.alias, "max": max_depth()},
        )
