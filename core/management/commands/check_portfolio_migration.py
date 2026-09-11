from importlib import import_module

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


class Command(BaseCommand):
    help = "Verifica, sem alterar dados, a migração de aplicações e CIs do catálogo de serviços."

    def handle(self, *args, **options):
        preflight = import_module("governance.migrations.0006_migrate_technical_portfolio").preflight
        try:
            counts = preflight(apps, connection)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        for kind, count in counts.items():
            self.stdout.write(f"{kind}: {count}")
        self.stdout.write(self.style.SUCCESS("Verificação concluída sem inconsistências."))
