"""Install or verify bundled built-in SCF catalog editions."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from compliance.services.scf_loader import (
    available_bundled_editions,
    check_scf_catalogs,
    sync_scf_edition,
)


class Command(BaseCommand):
    help = "Install the latest (or selected) bundled SCF edition idempotently, or verify integrity."

    def add_arguments(self, parser):
        parser.add_argument("--edition", dest="scf_version", help="Install a specific bundled SCF edition.")
        parser.add_argument(
            "--all",
            action="store_true",
            help="Install every bundled SCF edition present in compliance/reference_data/.",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Verify bundled manifests and confirm the latest edition is installed without writing.",
        )
        parser.add_argument(
            "--offline",
            action="store_true",
            help="With --check, verify bundled manifests on disk without querying the database.",
        )
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS, help="Target Django database alias.")

    def handle(self, *args, **options):
        using = options["database"]
        if options["check"]:
            errors = check_scf_catalogs(using=using, offline=options["offline"])
            if errors:
                raise CommandError("\n".join(errors))
            self.stdout.write(
                json.dumps(
                    {
                        "status": "ok",
                        "editions": available_bundled_editions(),
                        "database_checked": not options["offline"],
                    }
                )
            )
            return

        if options["all"] and options["scf_version"]:
            raise CommandError("Use either --all or --edition, not both.")

        targets = list(reversed(available_bundled_editions())) if options["all"] else [options["scf_version"]]
        results = []
        for target in targets:
            try:
                results.append(sync_scf_edition(target, using=using))
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps({"results": results}))
