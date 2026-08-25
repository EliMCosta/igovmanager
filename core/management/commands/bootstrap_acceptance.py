from __future__ import annotations

from django.core.management.base import BaseCommand

from core.acceptance import bootstrap_acceptance


class Command(BaseCommand):
    help = "Prepara identidades e integrações da pilha local de testes de aceitação."

    def handle(self, *args, **options):
        result = bootstrap_acceptance()
        self.stdout.write(
            self.style.SUCCESS(
                "Ambiente de aceite preparado: "
                f"{len(result['directory_users'])} usuários LDAP e GLPI 10 validado."
            )
        )
