from django.db import migrations


def harden_postgresql(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    statements = [
        "CREATE EXTENSION IF NOT EXISTS pg_trgm",
        "CREATE EXTENSION IF NOT EXISTS unaccent",
        """
        CREATE OR REPLACE FUNCTION govtic_prevent_audit_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'core_auditevent is append-only';
        END;
        $$
        """,
        """
        CREATE TRIGGER govtic_audit_immutable
        BEFORE UPDATE OR DELETE ON core_auditevent
        FOR EACH ROW EXECUTE FUNCTION govtic_prevent_audit_mutation()
        """,
        "REVOKE UPDATE, DELETE ON TABLE core_auditevent FROM CURRENT_USER",
        "CREATE INDEX service_name_trgm_idx ON governance_service USING gin (name gin_trgm_ops)",
        "CREATE INDEX supplier_name_trgm_idx ON governance_supplier USING gin (legal_name gin_trgm_ops)",
        "CREATE INDEX contract_object_trgm_idx ON governance_contract USING gin (object gin_trgm_ops)",
    ]
    with schema_editor.connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


def unharden_postgresql(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("GRANT UPDATE, DELETE ON TABLE core_auditevent TO CURRENT_USER")
        cursor.execute("DROP TRIGGER IF EXISTS govtic_audit_immutable ON core_auditevent")
        cursor.execute("DROP FUNCTION IF EXISTS govtic_prevent_audit_mutation()")
        cursor.execute("DROP INDEX IF EXISTS service_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS supplier_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS contract_object_trgm_idx")


def identity_columns(apps):
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or model._meta.proxy:
            continue
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        yield model._meta.db_table, columns


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor not in {"postgresql", "sqlite"}:
        raise RuntimeError(f"Immutable identifiers are not supported on {vendor}")
    quote = schema_editor.quote_name
    if vendor == "postgresql":
        schema_editor.execute("""
            CREATE FUNCTION govtic_preserve_identifiers() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'Record identifier is immutable'
                    USING ERRCODE = '23514';
            END;
            $$ LANGUAGE plpgsql;
        """)
    for table, columns in identity_columns(apps):
        if vendor == "postgresql":
            condition = " OR ".join(f"NEW.{quote(col)} IS DISTINCT FROM OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        else:
            condition = " OR ".join(f"NEW.{quote(col)} IS NOT OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_identity_immutable')} BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN {condition} BEGIN "
                "SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )


def uninstall(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    quote = schema_editor.quote_name
    for table, _ in identity_columns(apps):
        if vendor == "postgresql":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS govtic_identity_immutable ON {quote(table)}")
        elif vendor == "sqlite":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {quote(table + '_identity_immutable')}")
    if vendor == "postgresql":
        schema_editor.execute("DROP FUNCTION IF EXISTS govtic_preserve_identifiers()")


class Migration(migrations.Migration):
    # Identifier triggers must be installed after every table, including Django's.
    dependencies = [
        ("core", "0002_access_catalog"),
        ("governance", "0003_initial_data_and_snapshot_protection"),
        ("work", "0002_project_evidence_protection"),
        ("compliance", "0002_initial"),
        ("integrations", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("sessions", "0001_initial"),
    ]
    operations = [
        migrations.RunPython(harden_postgresql, unharden_postgresql),
        migrations.RunPython(install, uninstall),
    ]
