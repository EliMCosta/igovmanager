from django.db import migrations


def install(apps, schema_editor):
    connection = schema_editor.connection
    quote = schema_editor.quote_name
    tables = set(connection.introspection.table_names())
    for model in apps.get_models(include_auto_created=True):
        table = model._meta.db_table
        if not model._meta.managed or model._meta.proxy or table not in tables:
            continue
        # SQLite table reconstruction drops existing identifier triggers; restore them too.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM pg_trigger WHERE tgname = 'govtic_identity_immutable' AND tgrelid = %s::regclass",
                    [table],
                )
                exists = cursor.fetchone()
        elif connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = %s",
                    [table + "_identity_immutable"],
                )
                exists = cursor.fetchone()
        else:
            raise RuntimeError("Banco não suportado para proteção de identificadores")
        if exists:
            continue
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        if connection.vendor == "postgresql":
            condition = " OR ".join(
                f"NEW.{quote(column)} IS DISTINCT FROM OLD.{quote(column)}" for column in columns
            )
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        else:
            condition = " OR ".join(f"NEW.{quote(column)} IS NOT OLD.{quote(column)}" for column in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_identity_immutable')} BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )


def uninstall(apps, schema_editor):
    # These tables did not exist when core's original identifier triggers were installed.
    # Remove their triggers before core can remove the shared PostgreSQL function.
    models = [apps.get_model("governance", name) for name in ("Product", "Application", "ConfigurationItem")]
    models += [apps.get_model("work", name) for name in ("BacklogItem", "Sprint", "SprintItem")]
    for app, name in (
        ("governance", "PlanningNeed"),
        ("governance", "PlanningAction"),
        ("governance", "ICTStrategicObjectiveVersion"),
        ("governance", "GovernanceRisk"),
        ("compliance", "ProgramControl"),
    ):
        model = apps.get_model(app, name)
        models.extend(
            model._meta.get_field(field).remote_field.through
            for field in ("products", "applications", "configuration_items")
        )
    models.append(apps.get_model("work", "Project")._meta.get_field("products").remote_field.through)
    quote = schema_editor.quote_name
    for model in models:
        table = model._meta.db_table
        if schema_editor.connection.vendor == "postgresql":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS govtic_identity_immutable ON {quote(table)}")
        elif schema_editor.connection.vendor == "sqlite":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {quote(table + '_identity_immutable')}")


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0007_service_service_business_or_technical"),
        ("core", "0010_portfolio_permissions"),
        ("work", "0008_project_products"),
    ]
    operations = [migrations.RunPython(install, uninstall)]
