import json

from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from core.semver_migration import mapping


class Command(BaseCommand):
    help = "Read-only preflight: report historical SemVer mappings and inconsistent relationships."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        try:
            rows = mapping(connections[options["database"]])
        except (ValueError, KeyError) as exc:
            raise CommandError(str(exc)) from exc
        for row in rows:
            self.stdout.write(
                json.dumps(
                    {key: row[key] for key in ("table", "id", "scope", "original", "proposed")}, default=str
                )
            )
        self.stderr.write(f"{len(rows)} records checked; no writes performed.")
