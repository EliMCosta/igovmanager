from django.db import migrations


def create_upper_trgm_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        # Django 5.2 compiles __icontains to UPPER(col::text) LIKE UPPER(%s), so expression
        # trigram indexes on UPPER(col) are required for PostgreSQL to use pg_trgm scans.
        # Keep the canonical index names expected by migration verification and DBA tooling.
        cursor.execute("DROP INDEX IF EXISTS service_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS supplier_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS contract_object_trgm_idx")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS service_name_trgm_idx "
            "ON governance_service USING gin (UPPER(name) gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS supplier_name_trgm_idx "
            "ON governance_supplier USING gin (UPPER(legal_name) gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS contract_object_trgm_idx "
            "ON governance_contract USING gin (UPPER(object) gin_trgm_ops)"
        )


def revert_upper_trgm_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX IF EXISTS service_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS supplier_name_trgm_idx")
        cursor.execute("DROP INDEX IF EXISTS contract_object_trgm_idx")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS service_name_trgm_idx "
            "ON governance_service USING gin (name gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS supplier_name_trgm_idx "
            "ON governance_supplier USING gin (legal_name gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS contract_object_trgm_idx "
            "ON governance_contract USING gin (object gin_trgm_ops)"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0015_performance_indexes"),
        ("governance", "0026_architecture_togaf_gaps"),
    ]

    operations = [
        migrations.RunPython(create_upper_trgm_indexes, revert_upper_trgm_indexes),
    ]
