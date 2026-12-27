"""Create a small, repeatable project tree for development and pilots.

    just manage seed_dev_projects                      # root dev.gx, One Health tree
    just manage seed_dev_projects --admin <sub>        # and make <sub> its admin

Safe to run again: existing roots, projects and grants are left as they are.
Everything goes through the registry's and the grants API's audited paths, so
the engine gets the same tuples the API would write.
"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from authz.models import GrantAudit
from authz.services import fga, grants
from registry import services
from registry.models import AliasRoot, Project

#: (label, display name, children)
TREE = (
    (
        "onehealth",
        "One Health",
        (("avian-flu", "Avian influenza", ()), ("salmonella", "Salmonella", ())),
    ),
)


class Command(BaseCommand):
    help = "Create a development project tree in the registry (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--root", default="dev.gx", help="Alias root to use (default dev.gx).")
        parser.add_argument(
            "--admin",
            metavar="SUB",
            help="IdP subject to make admin of the top-level projects, through the grants path.",
        )

    def handle(self, *args, **opts):
        root = AliasRoot.objects.filter(name=opts["root"]).first()
        if root is None:
            try:
                root = services.create_root(opts["root"], description="Development tree")
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages)) from exc
            self.stdout.write(f"created root {root.name}")

        for label, name, children in TREE:
            top = self._ensure(label, name, root=root)
            for child_label, child_name, _ in children:
                self._ensure(child_label, child_name, parent=top)
            if opts["admin"]:
                self._ensure_admin(opts["admin"], top)

    def _ensure(self, label, name, *, root=None, parent=None) -> Project:
        base = parent.alias if parent else root.name
        existing = Project.objects.filter(alias=f"{base}.{label}").first()
        if existing is not None:
            self.stdout.write(f"exists  {existing.alias} {existing.pk}")
            return existing
        project, _ = services.create_project(
            label, name, root=root, parent=parent, reason="seed_dev_projects"
        )
        self.stdout.write(f"created {project.alias} {project.pk}")
        return project

    def _ensure_admin(self, sub: str, project: Project) -> None:
        sub = sub.strip()
        if not sub or ":" in sub or any(c.isspace() for c in sub):
            raise CommandError(f"Expected a bare IdP sub, got {sub!r}.")
        rel = fga.Relationship(user=f"user:{sub}", relation="admin", object=project.fga_object)
        done = GrantAudit.objects.filter(
            action=GrantAudit.Action.GRANT,
            subject=rel.user,
            relation=rel.relation,
            object=rel.object,
            status=GrantAudit.Status.APPLIED,
        ).exists()
        if done:
            self.stdout.write(f"exists  {rel.user} admin {project.alias}")
            return
        grants.apply(GrantAudit.Action.GRANT, rel, reason="seed_dev_projects")
        self.stdout.write(f"granted {rel.user} admin {project.alias}")
