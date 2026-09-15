from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from tests.support.synthetic_data import load_synthetic_data as load_synthetic_data
from work.reconciliation import reconcile_all_tasks


class Command(BaseCommand):
    help = "Load the realistic, versioned synthetic acceptance scenario."

    def add_arguments(self, parser):
        parser.add_argument(
            "--scf-path",
            default=os.getenv("SCF_CSV_PATH", ""),
            help="Path to the official SCF 2026.2 CSV mounted in the container.",
        )

    def handle(self, *args, **options):
        path = options["scf_path"].strip()
        if not path:
            raise CommandError("SCF_CSV_PATH or --scf-path is required.")
        result = load_synthetic_data(path)
        result["work"] = reconcile_all_tasks()
        if result["work"]["failures"]:
            raise CommandError(f"Data loaded, but task reconciliation failed: {result['work']}")
        status = "loaded" if result["created"] else "already complete"
        self.stdout.write(self.style.SUCCESS(f"Synthetic data {status}: {result['counts']}"))
