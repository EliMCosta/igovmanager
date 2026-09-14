from django.db import migrations


TABLES = {
    "governance_changeauthorization": ("", "", ""),
    "governance_processcapabilityassessment": ("", "", ""),
    "governance_configurationobservation": ("", "", ""),
    "governance_collectedexecutionevidence": ("", "", ""),
    "governance_serviceobservation": ("", "measurement_id", ""),
    "governance_changepolicy": ("approved_at", "revoked_at", ""),
    "governance_serviceagreement": ("approved_at", "", ""),
    "governance_changereview": ("verified_at", "", ""),
    "governance_serviceimprovement": ("effective", "", "true"),
}


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("""
        CREATE FUNCTION govtic_service_history_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE original jsonb := to_jsonb(OLD); replacement jsonb := to_jsonb(NEW);
        BEGIN
          IF TG_ARGV[0] <> '' AND (original->>TG_ARGV[0] IS NULL OR
              (TG_ARGV[2] <> '' AND original->>TG_ARGV[0] <> TG_ARGV[2])) THEN
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
          END IF;
          IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Service governance history is immutable'; END IF;
          IF (original - 'updated_at' - TG_ARGV[1]) IS DISTINCT FROM
             (replacement - 'updated_at' - TG_ARGV[1]) OR
             (TG_ARGV[1] <> '' AND original->>TG_ARGV[1] IS NOT NULL AND
              original->TG_ARGV[1] IS DISTINCT FROM replacement->TG_ARGV[1]) THEN
            RAISE EXCEPTION 'Service governance history is immutable';
          END IF;
          RETURN NEW;
        END $$;
        """)
        for table, arguments in TABLES.items():
            args = ", ".join(f"'{value}'" for value in arguments)
            cursor.execute(
                f"CREATE TRIGGER service_history_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION govtic_service_history_guard({args})"
            )
        cursor.execute("""
        CREATE FUNCTION govtic_policy_scope_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE policy_id uuid;
        BEGIN
          IF TG_OP <> 'INSERT' THEN
            PERFORM 1 FROM governance_changepolicy WHERE id = OLD.changepolicy_id FOR UPDATE;
            IF EXISTS (SELECT 1 FROM governance_changepolicy WHERE id = OLD.changepolicy_id AND approved_at IS NOT NULL)
              THEN RAISE EXCEPTION 'Approved policy scope is immutable'; END IF;
          END IF;
          IF TG_OP <> 'DELETE' THEN
            PERFORM 1 FROM governance_changepolicy WHERE id = NEW.changepolicy_id FOR UPDATE;
            IF EXISTS (SELECT 1 FROM governance_changepolicy WHERE id = NEW.changepolicy_id AND approved_at IS NOT NULL)
              THEN RAISE EXCEPTION 'Approved policy scope is immutable'; END IF;
            RETURN NEW;
          END IF;
          RETURN OLD;
        END $$;
        CREATE TRIGGER policy_scope_immutable BEFORE INSERT OR UPDATE OR DELETE
          ON governance_changepolicy_allowed_nodes FOR EACH ROW EXECUTE FUNCTION govtic_policy_scope_guard();
        """)


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for table in TABLES:
            cursor.execute(f"DROP TRIGGER IF EXISTS service_history_immutable ON {table}")
        cursor.execute("DROP FUNCTION IF EXISTS govtic_service_history_guard()")
        cursor.execute(
            "DROP TRIGGER IF EXISTS policy_scope_immutable ON governance_changepolicy_allowed_nodes"
        )
        cursor.execute("DROP FUNCTION IF EXISTS govtic_policy_scope_guard()")


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0021_service_outcome_evidence"),
        ("integrations", "0009_service_workflow_validation"),
    ]
    operations = [migrations.RunPython(install, uninstall)]
