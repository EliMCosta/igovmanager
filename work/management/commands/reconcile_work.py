from django.core.management.base import BaseCommand, CommandError

from work.reconciliation import reconcile_all_tasks


class Command(BaseCommand):
    help = "Materialize and synchronize projects and tasks across platform modules."

    def handle(self, *args, **options):
        result = reconcile_all_tasks()
        if result["failures"]:
            raise CommandError(f"Task reconciliation completed with failures: {result}")
        self.stdout.write(self.style.SUCCESS(f"Task reconciliation completed: {result}"))
