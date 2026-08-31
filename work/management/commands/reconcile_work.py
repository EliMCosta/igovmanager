from django.core.management.base import BaseCommand, CommandError

from work.reconciliation import reconcile_all_tasks


class Command(BaseCommand):
    help = "Materializa e sincroniza projetos e tarefas dos módulos da plataforma."

    def handle(self, *args, **options):
        result = reconcile_all_tasks()
        if result["failures"]:
            raise CommandError(f"Reconciliação de tarefas concluída com falhas: {result}")
        self.stdout.write(self.style.SUCCESS(f"Reconciliação de tarefas concluída: {result}"))
