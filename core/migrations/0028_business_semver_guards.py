from importlib import import_module

from django.db import migrations

from core.semver_migration import SPECS, TARGETS


def install(apps, schema_editor):
    connection = schema_editor.connection
    quote = schema_editor.quote_name
    specifications = [(table, ["semver", *scope]) for table, scope, *_ in SPECS]
    specifications.append(
        ("governance_itemversion", ["label", "legacy_label", *[f"{name}_id" for name in TARGETS]])
    )
    for table, columns in specifications:
        name = table + "_semver_immutable"
        if connection.vendor == "postgresql":
            condition = " OR ".join(
                f"NEW.{quote(column)} IS DISTINCT FROM OLD.{quote(column)}" for column in columns
            )
            schema_editor.execute(f"""CREATE FUNCTION {quote(name)}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {condition} THEN RAISE EXCEPTION 'Version identity is immutable' USING ERRCODE='23514'; END IF;
                    RETURN NEW;
                END; $$""")
            schema_editor.execute(
                f"CREATE TRIGGER {quote(name)} BEFORE UPDATE ON {quote(table)} FOR EACH ROW EXECUTE FUNCTION {quote(name)}()"
            )
        elif connection.vendor == "sqlite":
            condition = " OR ".join(f"NEW.{quote(column)} IS NOT OLD.{quote(column)}" for column in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {quote(name)} BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Version identity is immutable'); END"
            )
    # Derived scopes and document/catalog agreement must also hold for bulk SQL writes.
    checks = {
        "governance_processmodelrevision": "NEW.version_process_id IS NOT (SELECT process_id FROM governance_processcycle WHERE id=NEW.cycle_id)",
        "governance_itemversion": "NEW.guiding_revision_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM governance_guidingdocumentrevision WHERE id=NEW.guiding_revision_id AND document_id=NEW.guiding_document_id AND semver=NEW.label)",
        "governance_grcreport": "NEW.predecessor_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM governance_grcreport WHERE id=NEW.predecessor_id AND version_series=NEW.version_series)",
    }
    for table, condition in checks.items():
        name = table + "_semver_relationship"
        if connection.vendor == "postgresql":
            condition = condition.replace(" IS NOT (", " IS DISTINCT FROM (")
            schema_editor.execute(f"""CREATE FUNCTION {quote(name)}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {condition} THEN RAISE EXCEPTION 'Inconsistent semantic version relationship' USING ERRCODE='23514'; END IF;
                    RETURN NEW;
                END; $$""")
            schema_editor.execute(
                f"CREATE TRIGGER {quote(name)} BEFORE INSERT OR UPDATE ON {quote(table)} FOR EACH ROW EXECUTE FUNCTION {quote(name)}()"
            )
        elif connection.vendor == "sqlite":
            for operation in ("INSERT", "UPDATE"):
                schema_editor.execute(
                    f"CREATE TRIGGER {quote(name + operation.lower())} BEFORE {operation} ON {quote(table)} FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Inconsistent semantic version relationship'); END"
                )
    # A cycle's process defines every model revision's version namespace.
    if connection.vendor == "postgresql":
        schema_editor.execute("""CREATE FUNCTION bpm_semver_process_guard() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.process_id IS DISTINCT FROM OLD.process_id AND EXISTS (SELECT 1 FROM governance_processmodelrevision WHERE cycle_id=OLD.id) THEN
                    RAISE EXCEPTION 'Version item is immutable' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END; $$""")
        schema_editor.execute(
            "CREATE TRIGGER bpm_semver_process_guard BEFORE UPDATE ON governance_processcycle FOR EACH ROW EXECUTE FUNCTION bpm_semver_process_guard()"
        )
    elif connection.vendor == "sqlite":
        schema_editor.execute("""CREATE TRIGGER bpm_semver_process_guard BEFORE UPDATE ON governance_processcycle
            FOR EACH ROW WHEN NEW.process_id IS NOT OLD.process_id AND EXISTS (SELECT 1 FROM governance_processmodelrevision WHERE cycle_id=OLD.id)
            BEGIN SELECT RAISE(ABORT, 'Version item is immutable'); END""")
    import_module("core.migrations.0017_restore_sqlite_identifier_protection").restore_sqlite_identifiers(
        apps, schema_editor
    )


def uninstall(apps, schema_editor):
    connection = schema_editor.connection
    quote = schema_editor.quote_name
    if connection.vendor == "postgresql":
        schema_editor.execute("DROP FUNCTION IF EXISTS bpm_semver_process_guard() CASCADE")
    elif connection.vendor == "sqlite":
        schema_editor.execute("DROP TRIGGER IF EXISTS bpm_semver_process_guard")
    for table in [row[0] for row in SPECS] + ["governance_itemversion"]:
        for suffix in ("_semver_immutable", "_semver_relationship"):
            name = table + suffix
            if connection.vendor == "postgresql":
                schema_editor.execute(f"DROP FUNCTION IF EXISTS {quote(name)}() CASCADE")
            elif connection.vendor == "sqlite":
                for ending in ("", "_delete", "insert", "update"):
                    schema_editor.execute(f"DROP TRIGGER IF EXISTS {quote(name + ending)}")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0027_business_semver_data"),
        ("governance", "0042_publication_draft_semver"),
        ("compliance", "0006_alter_baselinerevision_semver_and_more"),
    ]
    operations = [migrations.RunPython(install, uninstall)]
