from django.db import migrations


def activate_blocked_supplier_nodes(apps, schema_editor):
    # A blocked supplier still supports what it supplies (D13): its node was saved inactive before.
    TopologyNode = apps.get_model("governance", "TopologyNode")
    TopologyNode.objects.filter(supplier__status="BLOCKED", active=False).update(active=True)


class Migration(migrations.Migration):
    dependencies = [("governance", "0093_import_source_hash_unless_failed")]

    operations = [migrations.RunPython(activate_blocked_supplier_nodes, migrations.RunPython.noop)]
