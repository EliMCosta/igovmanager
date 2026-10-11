from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from tests.support.testbed import load_testbed_data


class Command(BaseCommand):
    help = "Load or verify the fictional, self-contained testbed demonstration."

    def add_arguments(self, parser):
        parser.add_argument("--contracts-path", default=os.getenv("TESTBED_CONTRACTS_PATH", ""))
        parser.add_argument("--verify-only", action="store_true", help="Read-only dataset integrity check.")

    def handle(self, *args, **options):
        path = options["contracts_path"].strip()
        if options["verify_only"] and path:
            raise CommandError("--verify-only does not accept --contracts-path.")
        result = load_testbed_data(path or None, verify_only=options["verify_only"])
        self.stdout.write(self.style.SUCCESS(f"Testbed data ready: {result}"))
