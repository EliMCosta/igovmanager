from django.db import migrations

from core.database_protection import ensure_identity_triggers


class Migration(migrations.Migration):
    dependencies = [("governance", "0009_remove_planningprocurement_contract")]

    # Repair installations that already applied the lot schema without these guards.
    operations = [ensure_identity_triggers()]
