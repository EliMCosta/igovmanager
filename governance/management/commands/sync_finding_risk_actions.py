"""Backfill derived links without rewriting actions, evidence or explicit exclusions."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from compliance.models import ComplianceFinding
from governance.services.institutional_risks import sync_finding_treatments


class Command(BaseCommand):
    help = "Reconcile finding actions and related open risks; defaults to dry-run."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--actor", help="Active username attributed to this maintenance operation")

    @transaction.atomic
    def handle(self, *args, **options):
        findings = (
            ComplianceFinding.objects.filter(risks__isnull=False, actions__isnull=False)
            .exclude(program__status="ARCHIVED")
            .distinct()
        )
        if not findings.exists():
            self.stdout.write("No related actions to reconcile.")
            return
        actor = get_user_model().objects.filter(username=options["actor"], is_active=True).first()
        if actor is None:
            raise CommandError("Provide --actor with an active username for audited reconciliation.")
        count = sum(sync_finding_treatments(finding, actor) for finding in findings)
        if not options["apply"]:
            transaction.set_rollback(True)
        self.stdout.write(f"{count} links {'created' if options['apply'] else 'would be created (dry-run)'}.")
