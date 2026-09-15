from __future__ import annotations

from django.core.management.base import BaseCommand

from tests.support.acceptance import bootstrap_acceptance as bootstrap_acceptance


class Command(BaseCommand):
    help = "Prepare identities and integrations for the local acceptance test stack."

    def handle(self, *args, **options):
        result = bootstrap_acceptance()
        self.stdout.write(
            self.style.SUCCESS(
                "Acceptance environment prepared: "
                f"{len(result['directory_users'])} LDAP users and GLPI 10 validated."
            )
        )
