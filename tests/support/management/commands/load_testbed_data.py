from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from tests.support.testbed import load_testbed_data


class Command(BaseCommand):
    help = "Seed the lightweight tester stack: tester accounts, contracts spreadsheet, GovTIC project."

    def add_arguments(self, parser):
        parser.add_argument("--contracts-path", default=os.getenv("TESTBED_CONTRACTS_PATH", ""))

    def handle(self, *args, **options):
        path = options["contracts_path"].strip()
        if not path:
            raise CommandError("TESTBED_CONTRACTS_PATH or --contracts-path is required.")
        result = load_testbed_data(path)
        if result["work"]["failures"]:
            raise CommandError(f"Data loaded, but task reconciliation failed: {result['work']}")
        self.stdout.write(self.style.SUCCESS(f"Testbed data ready: {result}"))
