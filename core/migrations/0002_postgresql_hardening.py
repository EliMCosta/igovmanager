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


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_initial"),
        ("governance", "0001_initial"),
    ]

    operations = [migrations.RunPython(harden_postgresql, unharden_postgresql)]
