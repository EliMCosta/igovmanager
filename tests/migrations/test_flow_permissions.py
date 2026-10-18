import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_existing_admin_gains_flow_access_on_upgrade_and_reapply():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    # Core alone: Django unapplies the dependent migrations of other apps, so the database and the project
    # state stay at the same core migration.
    previous = [("core", "0009_notification_preferences")]
    codes = {
        f"settings.flows.{action}"
        for action in (
            "approve",
            "assign",
            "create",
            "delete",
            "execute",
            "export",
            "import",
            "publish",
            "read",
            "reassign",
            "review",
            "update",
        )
    }
    granted = codes - {f"settings.flows.{action}" for action in ("approve", "publish", "review")}

    def migrate(targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        apps = migrate(previous)
        Capability = apps.get_model("core", "Capability")
        AccessRole = apps.get_model("core", "AccessRole")
        # Match an existing installation whose 0002 ran before flows were introduced.
        Capability.objects.filter(code__in=codes).delete()
        admin = AccessRole.objects.get(code="ADMIN")
        admin.capabilities.remove("settings.users.delete")
        before = set(admin.capabilities.values_list("code", flat=True))

        apps = migrate(leaves)
        Capability = apps.get_model("core", "Capability")
        AccessRole = apps.get_model("core", "AccessRole")
        admin = AccessRole.objects.get(code="ADMIN")
        assert set(Capability.objects.filter(code__in=codes).values_list("code", flat=True)) == codes
        assert set(admin.capabilities.values_list("code", flat=True)) == before | granted
        Capability.objects.filter(code="settings.flows.read").update(name="Custom label")

        # Rollback retains configured access; reapplying neither duplicates nor overwrites it.
        migrate(previous)
        apps = migrate(leaves)
        admin = apps.get_model("core", "AccessRole").objects.get(code="ADMIN")
        assert set(admin.capabilities.values_list("code", flat=True)) == before | granted
        assert admin.capabilities.count() == len(before | granted)
        assert admin.capabilities.get(code="settings.flows.read").name == "Custom label"
    finally:
        migrate(leaves)
