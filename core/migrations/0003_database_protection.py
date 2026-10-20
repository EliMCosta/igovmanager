from django.db import migrations

from core.database_protection import drop_ledger_guards, ensure_identity_triggers, install_ledger_guards

# Versioned business records: table -> columns scoping its semantic version.
SEMVER_TABLES = {
    "governance_planningfoundationrevision": ("cycle_id",),
    "governance_ictplanrevision": ("plan_id",),
    "governance_guidingdocumentrevision": ("document_id",),
    "governance_riskpolicy": (),
    "governance_processmodelrevision": ("version_process_id",),
    "governance_grcreport": ("version_series",),
    "governance_publishedsnapshot": ("publication_id",),
    "compliance_baselinerevision": ("program_id",),
    "compliance_controltestrevision": ("test_id",),
    "compliance_externalauditdiligenceresponse": ("diligence_id",),
    "compliance_findingresponse": ("finding_id",),
}
ITEM_VERSION_IDENTITY = (
    "label",
    "legacy_label",
    "product_id",
    "service_id",
    "application_id",
    "configuration_item_id",
    "technical_document_id",
    "guiding_document_id",
)
# Derived scopes and document/catalog agreement must also hold for bulk SQL writes.
SEMVER_RELATIONSHIPS = {
    "governance_processmodelrevision": "NEW.version_process_id IS NOT (SELECT process_id FROM governance_processcycle WHERE id=NEW.cycle_id)",
    "governance_itemversion": "NEW.guiding_revision_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM governance_guidingdocumentrevision WHERE id=NEW.guiding_revision_id AND document_id=NEW.guiding_document_id AND semver=NEW.label)",
    "governance_grcreport": "NEW.predecessor_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM governance_grcreport WHERE id=NEW.predecessor_id AND version_series=NEW.version_series)",
}
# Service governance history: table -> (unlock column, mutable-once column, unlock value).
SERVICE_HISTORY_TABLES = {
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

POSTGRESQL_GUARDS = [
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE EXTENSION IF NOT EXISTS unaccent",
    "CREATE INDEX service_name_trgm_idx ON governance_service USING gin (name gin_trgm_ops)",
    "CREATE INDEX supplier_name_trgm_idx ON governance_supplier USING gin (legal_name gin_trgm_ops)",
    "CREATE INDEX contract_object_trgm_idx ON governance_contract USING gin (object gin_trgm_ops)",
    """
    CREATE FUNCTION govtic_prevent_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'core_auditevent is append-only';
    END;
    $$
    """,
    """
    CREATE TRIGGER govtic_audit_immutable BEFORE UPDATE OR DELETE ON core_auditevent
    FOR EACH ROW EXECUTE FUNCTION govtic_prevent_audit_mutation()
    """,
    "REVOKE UPDATE, DELETE ON TABLE core_auditevent FROM CURRENT_USER",
    """
    CREATE FUNCTION govtic_protect_published_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'published snapshots are append-only';
        END IF;
        IF (to_jsonb(NEW) - 'withdrawn_at') IS DISTINCT FROM (to_jsonb(OLD) - 'withdrawn_at') THEN
            RAISE EXCEPTION 'published snapshot contents are immutable';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER govtic_snapshot_immutable BEFORE UPDATE OR DELETE ON governance_publishedsnapshot
    FOR EACH ROW EXECUTE FUNCTION govtic_protect_published_snapshot()
    """,
    """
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
    $$
    """,
    *(
        f"CREATE TRIGGER release_history_immutable BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION govtic_release_immutable()"
        for table in (
            "governance_itemversion",
            "governance_releaseevent",
            "integrations_releaseexecution",
            "integrations_releasecallback",
        )
    ),
    """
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
    $$
    """,
    """
    CREATE TRIGGER release_dependencies_immutable BEFORE INSERT OR UPDATE OR DELETE ON governance_versiondependency
    FOR EACH ROW EXECUTE FUNCTION govtic_release_dependency_immutable()
    """,
    """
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
    END $$
    """,
    *(
        f"CREATE TRIGGER service_history_immutable BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION govtic_service_history_guard({', '.join(repr(arg) for arg in args)})"
        for table, args in SERVICE_HISTORY_TABLES.items()
    ),
    """
    CREATE FUNCTION govtic_policy_scope_guard() RETURNS trigger LANGUAGE plpgsql AS $$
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
    END $$
    """,
    """
    CREATE TRIGGER policy_scope_immutable BEFORE INSERT OR UPDATE OR DELETE ON governance_changepolicy_allowed_nodes
    FOR EACH ROW EXECUTE FUNCTION govtic_policy_scope_guard()
    """,
    """
    CREATE FUNCTION work_preserve_project_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'Project evidence is immutable; append a correction or a new baseline';
    END;
    $$
    """,
    """
    CREATE TRIGGER work_baseline_immutable BEFORE UPDATE OR DELETE ON work_schedulebaseline
    FOR EACH ROW EXECUTE FUNCTION work_preserve_project_evidence()
    """,
    *(
        statement
        for table, name in (
            ("governance_processevent", "process_event"),
            ("governance_operationalevent", "operational_event"),
        )
        for statement in (
            f"""
    CREATE FUNCTION govtic_prevent_{name}_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '{table} is append-only';
    END;
    $$
    """,
            f"""
    CREATE TRIGGER govtic_{name}_immutable BEFORE UPDATE OR DELETE ON {table}
    FOR EACH ROW EXECUTE FUNCTION govtic_prevent_{name}_mutation()
    """,
        )
    ),
    """
    CREATE FUNCTION govtic_preserve_identifiers() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'Record identifier is immutable' USING ERRCODE = '23514';
    END;
    $$
    """,
    """
    CREATE TRIGGER itemversion_creator_immutable BEFORE UPDATE ON governance_itemversion
    FOR EACH ROW WHEN (NEW.created_by_id IS DISTINCT FROM OLD.created_by_id)
    EXECUTE FUNCTION govtic_preserve_identifiers()
    """,
    """
    CREATE FUNCTION bpm_semver_process_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.process_id IS DISTINCT FROM OLD.process_id
            AND EXISTS (SELECT 1 FROM governance_processmodelrevision WHERE cycle_id=OLD.id) THEN
            RAISE EXCEPTION 'Version item is immutable' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $$
    """,
    """
    CREATE TRIGGER bpm_semver_process_guard BEFORE UPDATE ON governance_processcycle
    FOR EACH ROW EXECUTE FUNCTION bpm_semver_process_guard()
    """,
]

SQLITE_GUARDS = [
    """
    CREATE TRIGGER itemversion_creator_immutable BEFORE UPDATE ON governance_itemversion
    FOR EACH ROW WHEN NEW.created_by_id IS NOT OLD.created_by_id
    BEGIN SELECT RAISE(ABORT, 'Version creator is immutable'); END
    """,
    """
    CREATE TRIGGER bpm_semver_process_guard BEFORE UPDATE ON governance_processcycle
    FOR EACH ROW WHEN NEW.process_id IS NOT OLD.process_id
        AND EXISTS (SELECT 1 FROM governance_processmodelrevision WHERE cycle_id=OLD.id)
    BEGIN SELECT RAISE(ABORT, 'Version item is immutable'); END
    """,
]


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor not in {"postgresql", "sqlite"}:
        raise RuntimeError(f"Database protection is not supported on {vendor}")
    postgresql = vendor == "postgresql"
    quote = schema_editor.quote_name
    for statement in POSTGRESQL_GUARDS if postgresql else SQLITE_GUARDS:
        schema_editor.execute(statement)

    # Record identifiers never change, on every table including Django's own.
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or model._meta.proxy:
            continue
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        table = model._meta.db_table
        if postgresql:
            condition = " OR ".join(f"NEW.{quote(col)} IS DISTINCT FROM OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        else:
            condition = " OR ".join(f"NEW.{quote(col)} IS NOT OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_identity_immutable')} BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )

    # Published semantic versions and their scope are immutable.
    identities = {table: ("semver", *scope) for table, scope in SEMVER_TABLES.items()}
    identities["governance_itemversion"] = ITEM_VERSION_IDENTITY
    for table, columns in identities.items():
        name = quote(table + "_semver_immutable")
        if postgresql:
            condition = " OR ".join(f"NEW.{quote(col)} IS DISTINCT FROM OLD.{quote(col)}" for col in columns)
            schema_editor.execute(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {condition} THEN RAISE EXCEPTION 'Version identity is immutable' USING ERRCODE='23514'; END IF;
                    RETURN NEW;
                END; $$""")
            schema_editor.execute(
                f"CREATE TRIGGER {name} BEFORE UPDATE ON {quote(table)} FOR EACH ROW EXECUTE FUNCTION {name}()"
            )
        else:
            condition = " OR ".join(f"NEW.{quote(col)} IS NOT OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {name} BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} "
                "BEGIN SELECT RAISE(ABORT, 'Version identity is immutable'); END"
            )
    for table, condition in SEMVER_RELATIONSHIPS.items():
        name = table + "_semver_relationship"
        if postgresql:
            condition = condition.replace(" IS NOT (", " IS DISTINCT FROM (")
            schema_editor.execute(f"""CREATE FUNCTION {quote(name)}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {condition} THEN RAISE EXCEPTION 'Inconsistent semantic version relationship' USING ERRCODE='23514'; END IF;
                    RETURN NEW;
                END; $$""")
            schema_editor.execute(
                f"CREATE TRIGGER {quote(name)} BEFORE INSERT OR UPDATE ON {quote(table)} "
                f"FOR EACH ROW EXECUTE FUNCTION {quote(name)}()"
            )
        else:
            for operation in ("INSERT", "UPDATE"):
                schema_editor.execute(
                    f"CREATE TRIGGER {quote(name + operation.lower())} BEFORE {operation} ON {quote(table)} "
                    f"FOR EACH ROW WHEN {condition} "
                    "BEGIN SELECT RAISE(ABORT, 'Inconsistent semantic version relationship'); END"
                )


def uninstall(apps, schema_editor):
    # Every trigger in the schema belongs to this migration; dropping PostgreSQL
    # trigger functions cascades to their triggers.
    with schema_editor.connection.cursor() as cursor:
        if schema_editor.connection.vendor == "postgresql":
            cursor.execute(
                "SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = current_schema() AND p.prorettype = 'trigger'::regtype"
            )
            statements = [f"DROP FUNCTION {name} CASCADE" for (name,) in cursor.fetchall()]
            statements += [
                "DROP INDEX IF EXISTS service_name_trgm_idx",
                "DROP INDEX IF EXISTS supplier_name_trgm_idx",
                "DROP INDEX IF EXISTS contract_object_trgm_idx",
                "GRANT UPDATE, DELETE ON TABLE core_auditevent TO CURRENT_USER",
            ]
        else:
            cursor.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
            statements = [f"DROP TRIGGER {schema_editor.quote_name(name)}" for (name,) in cursor.fetchall()]
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):
    # Guards are installed after every table exists, including Django's.
    dependencies = [
        ("core", "0002_access_catalog"),
        ("governance", "0003_seed_reference_data"),
        ("work", "0002_routine_history_protection"),
        ("compliance", "0002_initial"),
        ("integrations", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("sessions", "0001_initial"),
    ]
    operations = [
        migrations.RunPython(install, uninstall),
        migrations.RunPython(install_ledger_guards, drop_ledger_guards),
        ensure_identity_triggers(),
    ]
