from __future__ import annotations

from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_existing_decisions_obligations_sources_and_owners_are_migrated():
    old_targets = [
        ("governance", "0011_it_process_management"),
        ("compliance", "0001_initial"),
    ]
    latest_targets = [
        ("governance", "0012_alter_publication_resource_type_and_more"),
        ("compliance", "0004_controlresponsibility_uniq_control_accountable"),
    ]
    executor = MigrationExecutor(connection)
    executor.migrate(old_targets)
    old_apps = executor.loader.project_state(old_targets).apps

    try:
        User = old_apps.get_model("auth", "User")
        Unit = old_apps.get_model("core", "OrganizationUnit")
        ReferenceValue = old_apps.get_model("governance", "ReferenceValue")
        Decision = old_apps.get_model("governance", "GovernanceDecision")
        Release = old_apps.get_model("compliance", "SCFCatalogRelease")
        Domain = old_apps.get_model("compliance", "SCFDomain")
        Control = old_apps.get_model("compliance", "SCFControl")
        Source = old_apps.get_model("compliance", "SCFReferenceSource")
        Reference = old_apps.get_model("compliance", "SCFReference")
        Mapping = old_apps.get_model("compliance", "SCFControlReferenceMapping")
        Program = old_apps.get_model("compliance", "ComplianceProgram")
        Baseline = old_apps.get_model("compliance", "BaselineRevision")
        BaselineSource = old_apps.get_model("compliance", "BaselineSource")
        LocalObligation = old_apps.get_model("compliance", "LocalObligation")
        ProgramControl = old_apps.get_model("compliance", "ProgramControl")

        manager = User.objects.create(username="migration-manager", is_active=True)
        unit = Unit.objects.create(code="MIG", name="Unidade migrada")
        body = ReferenceValue.objects.create(
            kind="DECISION_BODY",
            code="CGOV",
            label="Comitê legado",
            description="Mandato legado",
        )
        decision = Decision.objects.create(
            reference="DEC-MIG",
            title="Decisão legada",
            unit=unit,
            decision_body=body,
            decided_on=date(2026, 1, 1),
            decision="Migrar",
            rationale="Preservar histórico",
            owner=manager,
        )
        release = Release.objects.create(
            version="migration",
            source_hash="a" * 64,
            source_name="scf.csv",
            imported_by=manager,
            summary={},
        )
        domain = Domain.objects.create(release=release, code="GOV", name="Governança")
        control = Control.objects.create(
            release=release,
            domain=domain,
            code="GOV-01",
            source_domain_name="Governance",
            title="Controle legado",
            description="Descrição",
            cadence="ANNUAL",
            source_cadence="Annual",
            weight=5,
            content_hash="b" * 64,
        )
        source = Source.objects.create(
            release=release,
            key="legacy-source",
            name="Fonte legada",
            raw_header="Fonte legada",
            kind="EXTERNAL",
            mapping_count=1,
        )
        reference = Reference.objects.create(source=source, reference="Art. 1")
        Mapping.objects.create(control=control, reference=reference)
        program = Program.objects.create(code="MIG", name="Programa migrado")
        baseline = Baseline.objects.create(
            program=program,
            release=release,
            revision=1,
            created_by=manager,
            snapshot_hash="legacy-snapshot-hash",
        )
        BaselineSource.objects.create(
            baseline=baseline,
            source=source,
            classification="DSR",
            rationale="Fonte existente",
        )
        obligation = LocalObligation.objects.create(
            baseline=baseline,
            classification="MCR",
            title="Obrigação legada",
            reference="LEI-1",
            description="Obrigação existente",
        )
        obligation.controls.add(control)
        program_control = ProgramControl.objects.create(
            baseline=baseline,
            control=control,
            classification="MCR",
            origins=[],
            owner=manager,
        )
        Baseline.objects.filter(pk=baseline.pk).update(state="ACTIVE")
        ids = {
            "decision": decision.pk,
            "body": body.pk,
            "baseline": baseline.pk,
            "control": program_control.pk,
            "owner": manager.pk,
        }
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE compliance_scfreferencesource DROP COLUMN raw_header")
    finally:
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(latest_targets)
        except Exception:
            with connection.cursor() as cursor:
                columns = {
                    column.name
                    for column in connection.introspection.get_table_description(
                        cursor,
                        "compliance_scfreferencesource",
                    )
                }
                if "raw_header" not in columns:
                    cursor.execute(
                        "ALTER TABLE compliance_scfreferencesource "
                        "ADD COLUMN raw_header text NOT NULL DEFAULT ''"
                    )
            raise

    new_apps = executor.loader.project_state(latest_targets).apps
    NewDecision = new_apps.get_model("governance", "GovernanceDecision")
    NewBody = new_apps.get_model("governance", "GovernanceBody")
    NewReferenceValue = new_apps.get_model("governance", "ReferenceValue")
    Snapshot = new_apps.get_model("compliance", "BaselineRequirementSnapshot")
    NewBaseline = new_apps.get_model("compliance", "BaselineRevision")
    Responsibility = new_apps.get_model("compliance", "ControlResponsibility")

    with connection.cursor() as cursor:
        source_columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                "compliance_scfreferencesource",
            )
        }
    assert "raw_header" in source_columns
    assert NewDecision.objects.get(pk=ids["decision"]).decision_body_id == ids["body"]
    assert NewBody.objects.get(pk=ids["body"]).name == "Comitê legado"
    assert not NewReferenceValue.objects.filter(kind="DECISION_BODY").exists()
    assert set(
        Snapshot.objects.filter(baseline_id=ids["baseline"]).values_list("source_type", flat=True)
    ) == {"SCF_SOURCE", "LOCAL"}
    assert set(
        Responsibility.objects.filter(program_control_id=ids["control"]).values_list(
            "user_id", "responsibility"
        )
    ) == {(ids["owner"], "R"), (ids["owner"], "A")}
    migrated_hash = NewBaseline.objects.get(pk=ids["baseline"]).snapshot_hash
    assert migrated_hash != "legacy-snapshot-hash"
    assert len(migrated_hash) == 64

    from compliance.models import ProgramControl as CurrentProgramControl
    from compliance.services.programs import _snapshot_hash

    migrated_controls = list(
        CurrentProgramControl.objects.filter(baseline_id=ids["baseline"])
        .select_related("control")
        .prefetch_related("responsibilities", "services", "processes", "contracts")
    )
    assert migrated_hash == _snapshot_hash(migrated_controls)
