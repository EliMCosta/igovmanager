from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from core.synthetic_data import load_synthetic_data
from work.reconciliation import reconcile_all_tasks


class Command(BaseCommand):
    help = "Carrega o cenário sintético realista e versionado do ambiente de aceite."

    def add_arguments(self, parser):
        parser.add_argument(
            "--scf-path",
            default=os.getenv("SCF_CSV_PATH", ""),
            help="Caminho do CSV oficial SCF 2026.2 montado no contêiner.",
        )

    def handle(self, *args, **options):
        path = options["scf_path"].strip()
        if not path:
            raise CommandError("SCF_CSV_PATH ou --scf-path é obrigatório.")
        result = load_synthetic_data(path)
        result["work"] = reconcile_all_tasks()
        if result["work"]["failures"]:
            raise CommandError(
                f"Dados carregados, mas a reconciliação de tarefas falhou: {result['work']}"
            )
        status = "carregados" if result["created"] else "já estavam íntegros"
        self.stdout.write(self.style.SUCCESS(f"Dados sintéticos {status}: {result['counts']}"))
