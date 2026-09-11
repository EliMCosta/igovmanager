from django.db import migrations

TABLES = (
    "governance_itemversion",
    "governance_versiondependency",
    "governance_technicaldocument",
    "governance_release",
    "governance_releaseitem",
    "governance_releasestage",
    "governance_stageitem",
    "governance_deploymenttarget",
    "governance_deploymentstate",
    "governance_releaseevent",
    "governance_release_risks",
    "governance_release_contracts",
    "governance_release_continuity_plans",
    "governance_release_evidence",
    "integrations_releaseexecutor",
    "integrations_releaseexecution",
    "integrations_releasecallback",
    "work_versionproject",
    "work_releasedelivery",
    "work_managementrelation",
    "work_executivereport",
    "work_managementmembership",
    "work_managementportfolio",
    "work_program",
)


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    for table in TABLES:
        if vendor == "postgresql":
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {table} FOR EACH ROW WHEN (NEW.id IS DISTINCT FROM OLD.id) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        elif vendor == "sqlite":
            schema_editor.execute(
                f"CREATE TRIGGER {table}_identity_immutable BEFORE UPDATE ON {table} FOR EACH ROW WHEN NEW.id IS NOT OLD.id BEGIN SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )
    if vendor != "postgresql":
        return
    schema_editor.execute("""
        CREATE FUNCTION govtic_release_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR TG_TABLE_NAME IN ('governance_releaseevent', 'integrations_releasecallback') THEN
                RAISE EXCEPTION 'Release history is immutable' USING ERRCODE = '23514';
            END IF;
            IF TG_TABLE_NAME = 'governance_itemversion' THEN
                IF OLD.state <> 'DRAFT' AND
                    (to_jsonb(NEW) - ARRAY['state','owner_id','unit_id','updated_at','approved_by_id','approved_at'])
                    IS DISTINCT FROM
                    (to_jsonb(OLD) - ARRAY['state','owner_id','unit_id','updated_at','approved_by_id','approved_at']) THEN
                    RAISE EXCEPTION 'Approved version is immutable' USING ERRCODE = '23514';
                END IF;
                IF OLD.state <> 'DRAFT' AND NEW.state NOT IN (OLD.state, 'RETIRED') THEN
                    RAISE EXCEPTION 'Approved version cannot return to development' USING ERRCODE = '23514';
                END IF;
            ELSIF TG_TABLE_NAME = 'integrations_releaseexecution' THEN
                IF (to_jsonb(NEW) - ARRAY['state','result','dispatched_at','deadline','completed_at','last_sequence','error','updated_at'])
                    IS DISTINCT FROM
                    (to_jsonb(OLD) - ARRAY['state','result','dispatched_at','deadline','completed_at','last_sequence','error','updated_at']) THEN
                    RAISE EXCEPTION 'Execution request is immutable' USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    for table in (
        "governance_itemversion",
        "governance_releaseevent",
        "integrations_releaseexecution",
        "integrations_releasecallback",
    ):
        schema_editor.execute(
            f"CREATE TRIGGER release_history_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION govtic_release_immutable()"
        )
    schema_editor.execute("""
        CREATE FUNCTION govtic_release_dependency_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' AND EXISTS (SELECT 1 FROM governance_itemversion WHERE id=OLD.source_id AND state <> 'DRAFT') THEN
                RAISE EXCEPTION 'Approved dependencies are immutable' USING ERRCODE = '23514';
            END IF;
            IF TG_OP <> 'DELETE' AND EXISTS (SELECT 1 FROM governance_itemversion WHERE id=NEW.source_id AND state <> 'DRAFT') THEN
                RAISE EXCEPTION 'Approved dependencies are immutable' USING ERRCODE = '23514';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER release_dependencies_immutable BEFORE INSERT OR UPDATE OR DELETE ON governance_versiondependency
            FOR EACH ROW EXECUTE FUNCTION govtic_release_dependency_immutable();
    """)


def uninstall(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    for table in TABLES:
        if vendor == "postgresql":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS govtic_identity_immutable ON {table}")
        elif vendor == "sqlite":
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {table}_identity_immutable")
    if vendor == "postgresql":
        schema_editor.execute("DROP FUNCTION IF EXISTS govtic_release_immutable() CASCADE")
        schema_editor.execute("DROP FUNCTION IF EXISTS govtic_release_dependency_immutable() CASCADE")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0013_release_permissions"),
        ("governance", "0014_alter_changeassessment_external_reference"),
        ("work", "0012_versionproject_releasedelivery_and_more"),
        ("integrations", "0002_releaseexecutor_releaseexecution_releasecallback_and_more"),
    ]
    operations = [migrations.RunPython(install, uninstall)]
