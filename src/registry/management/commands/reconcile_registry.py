from django.core.management.base import BaseCommand

from registry import reconcile


class Command(BaseCommand):
    help = (
        "Settle RegistryAudit rows left `pending`, then compare the registry's "
        "project structure (parent edges, archive flags) with the store. With "
        "--fix, write missing tuples and delete extra ones on registered "
        "projects, audited as `reconcile` rows. Tuples on projects the registry "
        "never issued are only reported. See registry/reconcile.py."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--min-age",
            type=int,
            default=300,
            help="Only settle pending rows at least this many seconds old (default: 300).",
        )
        parser.add_argument("--fix", action="store_true", help="Repair drift in the store.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Report without changing anything."
        )

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        settled = reconcile.settle_pending(min_age_seconds=opts["min_age"], dry_run=dry)
        for s in settled:
            a = s.audit
            line = f"audit #{a.pk} {a.action} {a.project_id}: {s.outcome}"
            if s.outcome == "superseded":
                self.stdout.write(self.style.WARNING(f"{line} by a later change; review by hand"))
            else:
                self.stdout.write(line)

        drift = reconcile.compare()
        for label, triples in (
            ("missing from the store", drift.missing),
            ("extra in the store", drift.extra),
            ("on projects the registry never issued", drift.unknown),
        ):
            for user, relation, obj in triples:
                self.stdout.write(f"{label}: {user} {relation} {obj}")
        self.stdout.write(
            f"scanned {drift.scanned} tuples: {len(drift.missing)} missing, "
            f"{len(drift.extra)} extra, {len(drift.unknown)} on unknown projects"
        )

        if opts["fix"] and not dry and (drift.missing or drift.extra):
            result = reconcile.repair(drift)
            for a in result.applied:
                self.stdout.write(self.style.SUCCESS(f"repaired {a.project_id} (audit #{a.pk})"))
            for a in result.failed:
                self.stdout.write(
                    self.style.ERROR(f"repair failed for {a.project_id} (audit #{a.pk})")
                )
        elif drift.missing or drift.extra:
            self.stdout.write("run with --fix to repair")
