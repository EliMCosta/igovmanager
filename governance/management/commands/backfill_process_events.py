from django.core.management.base import BaseCommand
from django.db import transaction

from governance.models import EventIngestion, ProcessEvent
from governance.services.process_execution import reconcile, recover


class Command(BaseCommand):
    help = "Reconstruct process executions from the audit log. Idempotent; reconstructed events are marked."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Report what would be ingested and roll back."
        )

    def handle(self, *args, dry_run=False, **options):
        before = ProcessEvent.objects.count()
        with transaction.atomic():
            ingested = recover(ingestion=EventIngestion.BACKFILL)
            divergences = reconcile(full=True)
            if dry_run:
                transaction.set_rollback(True)
        self.stdout.write(
            f"events_before={before} ingested={ingested} flagged={divergences['flagged']} "
            f"cleared={divergences['cleared']} dry_run={dry_run}"
        )
