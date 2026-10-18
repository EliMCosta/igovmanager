from django.db import migrations

from core.database_protection import drop_ledger_guards, install_ledger_guards


class Migration(migrations.Migration):
    dependencies = [("governance", "0097_repair_annual_clone_source_items")]

    operations = [migrations.RunPython(install_ledger_guards, drop_ledger_guards)]
