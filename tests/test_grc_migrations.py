from __future__ import annotations

from datetime import date, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

CURRENT_SCHEMA_TARGET = [
    ("core", "0013_alter_capability_code"),
    ("governance", "0039_treatment_submission_document"),
    ("compliance", "0015_preserve_legacy_procedures"),
    ("integrations", "0004_unique_external_local_owner"),
    ("work", "0005_project_legacy_unplanned"),
]


@pytest.fixture(autouse=True)
def restore_current_schema_after_migration_test(transactional_db):
    yield
    MigrationExecutor(connection).migrate(CURRENT_SCHEMA_TARGET)


@pytest.mark.django_db(transaction=True)
def test_existing_decisions_obligations_sources_and_owners_are_migrated():
    old_targets = [
        ("core", "0004_alter_roleassignment_role"),
        ("governance", "0011_it_process_management"),
        ("compliance", "0001_initial"),
    ]
    latest_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("governance", "0012_alter_publication_resource_type_and_more"),
        (
            "compliance",
            "0009_compliancefinding_remediation_summary",
        ),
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
        ControlTest = old_apps.get_model("compliance", "ControlTest")
        Campaign = old_apps.get_model("compliance", "AssessmentCampaign")
        Assessment = old_apps.get_model("compliance", "ControlAssessment")
        Finding = old_apps.get_model("compliance", "ComplianceFinding")
        RoleAssignment = old_apps.get_model("core", "RoleAssignment")

        manager = User.objects.create(username="migration-manager", is_active=True)
        legacy_auditor = User.objects.create(username="legacy-auditor", is_active=True)
        RoleAssignment.objects.create(user=legacy_auditor, role="AUDITOR")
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
        audit_owned_control = Control.objects.create(
            release=release,
            domain=domain,
            code="GOV-02",
            source_domain_name="Governance",
            title="Controle atribuído à auditoria",
            description="Responsabilidade operacional legada inválida.",
            cadence="ANNUAL",
            source_cadence="Annual",
            weight=5,
            content_hash="d" * 64,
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
        Mapping.objects.create(control=audit_owned_control, reference=reference)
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
        audit_program_control = ProgramControl.objects.create(
            baseline=baseline,
            control=audit_owned_control,
            classification="MCR",
            origins=[],
            owner=legacy_auditor,
        )
        control_test = ControlTest.objects.create(
            program_control=program_control,
            name="Teste legado",
            objective="Validar o controle legado.",
            procedure="Executar a verificação.",
            expected_result="Controle evidenciado.",
            default_executor=legacy_auditor,
        )
        Baseline.objects.filter(pk=baseline.pk).update(state="ACTIVE")
        campaign = Campaign.objects.create(
            program=program,
            baseline=baseline,
            name="Campanha legada",
            starts_on=date(2026, 1, 1),
            due_date=date(2026, 1, 31),
            created_by=manager,
        )
        assessment = Assessment.objects.create(
            campaign=campaign,
            program_control=program_control,
            executor=manager,
            reviewer=legacy_auditor,
            due_date=date(2026, 1, 31),
            state="SUBMETIDA",
            snapshot={},
        )
        finding = Finding.objects.create(
            assessment=assessment,
            title="Achado legado",
            description="Descrição legada",
            severity="HIGH",
            owner=manager,
            due_date=date(2026, 2, 28),
            remediation_plan="Executar a providência legada",
            status="ENCERRADO",
            verification_notes="Conclusão já validada",
            verified_by=manager,
            verified_at=timezone.now(),
        )
        ids = {
            "decision": decision.pk,
            "body": body.pk,
            "baseline": baseline.pk,
            "control": program_control.pk,
            "audit_control": audit_program_control.pk,
            "owner": manager.pk,
            "finding": finding.pk,
            "program": program.pk,
            "assessment": assessment.pk,
            "control_test": control_test.pk,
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
    NewFinding = new_apps.get_model("compliance", "ComplianceFinding")
    NewAssessment = new_apps.get_model("compliance", "ControlAssessment")
    FindingAction = new_apps.get_model("compliance", "FindingAction")
    NewControlTest = new_apps.get_model("compliance", "ControlTest")
    NewProgramControl = new_apps.get_model("compliance", "ProgramControl")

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
    assert NewProgramControl.objects.get(pk=ids["audit_control"]).owner_id is None
    assert not Responsibility.objects.filter(
        program_control_id=ids["audit_control"]
    ).exists()
    migrated_hash = NewBaseline.objects.get(pk=ids["baseline"]).snapshot_hash
    assert migrated_hash != "legacy-snapshot-hash"
    assert len(migrated_hash) == 64
    migrated_finding = NewFinding.objects.get(pk=ids["finding"])
    assert migrated_finding.program_id == ids["program"]
    assert migrated_finding.status == "CONCLUIDO_INTERNAMENTE"
    assert migrated_finding.completed_by_id == ids["owner"]
    assert NewAssessment.objects.get(pk=ids["assessment"]).reviewer_id is None
    assert NewControlTest.objects.get(pk=ids["control_test"]).default_executor_id is None
    migrated_action = FindingAction.objects.get(finding_id=ids["finding"])
    assert migrated_action.description == "Executar a providência legada"
    assert migrated_action.status == "COMPLETED"

    from compliance.models import ProgramControl as CurrentProgramControl
    from compliance.services.programs import _snapshot_hash

    migrated_controls = list(
        CurrentProgramControl.objects.filter(baseline_id=ids["baseline"])
        .select_related("control")
        .prefetch_related("responsibilities", "services", "processes", "contracts")
    )
    assert migrated_hash == _snapshot_hash(migrated_controls)


@pytest.mark.django_db(transaction=True)
def test_existing_external_reports_are_linked_to_a_migrated_audit_engagement():
    old_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("compliance", "0006_findingdeadlineextension"),
    ]
    latest_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("compliance", "0009_compliancefinding_remediation_summary"),
    ]
    executor = MigrationExecutor(connection)
    executor.migrate(old_targets)
    old_apps = executor.loader.project_state(old_targets).apps

    User = old_apps.get_model("auth", "User")
    Program = old_apps.get_model("compliance", "ComplianceProgram")
    Report = old_apps.get_model("compliance", "ExternalAuditReport")
    manager = User.objects.create(username="legacy-report-manager", is_active=True)
    program = Program.objects.create(code="LEG-EXT", name="Programa legado")
    report = Report(
        program=program,
        reference="RAI-LEG-01",
        title="Relatório externo legado",
        issuer="Auditoria Contratada Ltda.",
        issued_on=date(2026, 1, 15),
        received_on=date(2026, 1, 20),
        response_due_date=date(2026, 2, 20),
        file="compliance/external-audit-reports/legacy.pdf",
        original_name="legacy.pdf",
        mime_type="application/pdf",
        size=123,
        sha256="c" * 64,
        registered_by=manager,
    )
    Report.objects.bulk_create([report])

    executor = MigrationExecutor(connection)
    executor.migrate(latest_targets)
    new_apps = executor.loader.project_state(latest_targets).apps
    NewReport = new_apps.get_model("compliance", "ExternalAuditReport")
    Engagement = new_apps.get_model("compliance", "ExternalAuditEngagement")
    migrated_report = NewReport.objects.get(pk=report.pk)
    engagement = Engagement.objects.get(pk=migrated_report.engagement_id)
    assert engagement.program_id == program.pk
    assert engagement.audit_firm == "Auditoria Contratada Ltda."
    assert engagement.status == "REPORT_RECEIVED"


@pytest.mark.django_db(transaction=True)
def test_pending_external_response_is_released_from_legacy_auditor():
    old_targets = [
        ("compliance", "0007_externalauditdiligence_and_more"),
        ("core", "0005_alter_roleassignment_role"),
    ]
    latest_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("compliance", "0009_compliancefinding_remediation_summary"),
    ]
    executor = MigrationExecutor(connection)
    executor.migrate(old_targets)
    old_apps = executor.loader.project_state(old_targets).apps

    User = old_apps.get_model("auth", "User")
    RoleAssignment = old_apps.get_model("core", "RoleAssignment")
    Program = old_apps.get_model("compliance", "ComplianceProgram")
    Engagement = old_apps.get_model("compliance", "ExternalAuditEngagement")
    Report = old_apps.get_model("compliance", "ExternalAuditReport")
    Finding = old_apps.get_model("compliance", "ComplianceFinding")

    auditor = User.objects.create(username="legacy-response-auditor", is_active=True)
    RoleAssignment.objects.create(user=auditor, role="AUDITOR")
    program = Program.objects.create(code="LEG-RESP", name="Programa com resposta pendente")
    engagement = Engagement.objects.create(
        program=program,
        reference="AUD-LEG-RESP",
        title="Auditoria legada",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Escopo legado",
        starts_on=date(2026, 1, 1),
        status="REPORT_RECEIVED",
        registered_by=auditor,
    )
    report = Report(
        engagement=engagement,
        program=program,
        reference="RAI-LEG-RESP",
        title="Relatório com resposta pendente",
        issuer="Auditoria Contratada Ltda.",
        issued_on=date(2026, 1, 15),
        received_on=date(2026, 1, 20),
        response_due_date=date(2026, 2, 20),
        file="compliance/external-audit-reports/legacy-response.pdf",
        original_name="legacy-response.pdf",
        mime_type="application/pdf",
        size=123,
        sha256="e" * 64,
        registered_by=auditor,
    )
    Report.objects.bulk_create([report])
    finding = Finding.objects.create(
        program=program,
        external_report=report,
        reference="ACH-LEG-RESP",
        title="Achado com resposta pendente",
        description="Providências concluídas, mas resposta formal ainda não enviada.",
        owner=auditor,
        response_due_date=date(2026, 2, 20),
        status="CONCLUIDO_INTERNAMENTE",
    )

    executor = MigrationExecutor(connection)
    executor.migrate(latest_targets)
    new_apps = executor.loader.project_state(latest_targets).apps
    NewFinding = new_apps.get_model("compliance", "ComplianceFinding")

    assert NewFinding.objects.get(pk=finding.pk).owner_id is None


@pytest.mark.django_db(transaction=True)
def test_explicit_review_migration_returns_unassigned_decisions_and_preserves_terminal_history():
    old_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("governance", "0012_alter_publication_resource_type_and_more"),
        ("compliance", "0009_compliancefinding_remediation_summary"),
    ]
    latest_targets = [
        ("core", "0007_access_roles_and_capabilities"),
        ("governance", "0014_complete_business_cycles"),
        ("compliance", "0010_program_campaign_closure"),
    ]
    executor = MigrationExecutor(connection)
    executor.migrate(old_targets)
    old_apps = executor.loader.project_state(old_targets).apps

    User = old_apps.get_model("auth", "User")
    Unit = old_apps.get_model("core", "OrganizationUnit")
    AuditEvent = old_apps.get_model("core", "AuditEvent")
    ReferenceValue = old_apps.get_model("governance", "ReferenceValue")
    Instrument = old_apps.get_model("governance", "NormativeInstrument")
    Revision = old_apps.get_model("governance", "NormativeRevision")
    Publication = old_apps.get_model("governance", "Publication")
    Snapshot = old_apps.get_model("governance", "PublishedSnapshot")
    Change = old_apps.get_model("governance", "ChangeAssessment")
    Release = old_apps.get_model("compliance", "SCFCatalogRelease")
    Domain = old_apps.get_model("compliance", "SCFDomain")
    Control = old_apps.get_model("compliance", "SCFControl")

    actor = User.objects.create(username="legacy-workflow-actor", is_active=True)
    reviewer = User.objects.create(username="legacy-workflow-reviewer", is_active=True)
    unit = Unit.objects.create(code="WF-MIG", name="Unidade de workflow")
    release = Release.objects.create(
        version="workflow-migration",
        source_hash="a" * 64,
        source_name="scf.csv",
        imported_by=actor,
        summary={},
    )
    domain = Domain.objects.create(release=release, code="GOV", name="Governança")
    control = Control.objects.create(
        release=release,
        domain=domain,
        code="GOV-WF-01",
        source_domain_name="Governance",
        title="Controle de workflow",
        description="Controle usado para validar a migração.",
        cadence="ANNUAL",
        source_cadence="Annual",
        weight=5,
        content_hash="b" * 64,
    )

    review_instrument = Instrument.objects.create(
        code="POL-WF-REVIEW",
        kind="POLICY",
        slug="pol-wf-review",
        unit=unit,
        owner=actor,
        visibility="INTERNAL",
    )
    review_revision = Revision.objects.create(
        instrument=review_instrument,
        revision=1,
        state="REVIEW",
        title="Revisão aguardando decisão",
        summary="Conteúdo legado",
        issuer="GovTIC",
        reference="POL-WF-REVIEW-1",
        catalog_release=release,
        source_kind="LINK",
        url="https://example.gov/review",
        mime_type="text/uri-list",
        source_sha256="c" * 64,
        content_hash="d" * 64,
        created_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
    )
    review_revision.controls.add(control)

    approved_instrument = Instrument.objects.create(
        code="POL-WF-APPROVED",
        kind="POLICY",
        slug="pol-wf-approved",
        unit=unit,
        owner=actor,
        visibility="INTERNAL",
    )
    approved_revision = Revision.objects.create(
        instrument=approved_instrument,
        revision=1,
        state="APPROVED",
        title="Revisão aprovada",
        summary="Histórico terminal",
        issuer="GovTIC",
        reference="POL-WF-APPROVED-1",
        catalog_release=release,
        source_kind="LINK",
        url="https://example.gov/approved",
        mime_type="text/uri-list",
        source_sha256="e" * 64,
        content_hash="f" * 64,
        created_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    approved_revision.controls.add(control)
    Instrument.objects.filter(pk=approved_instrument.pk).update(
        current_revision_id=approved_revision.pk
    )

    review_publication = Publication.objects.create(
        resource_type="PAGE",
        resource_id=uuid4(),
        slug="workflow-em-revisao",
        title="Publicação em revisão",
        state="REVIEW",
        draft_payload={"title": "Em revisão"},
        created_by=actor,
        updated_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
    )
    published_publication = Publication.objects.create(
        resource_type="PAGE",
        resource_id=uuid4(),
        slug="workflow-publicado",
        title="Publicação vigente",
        state="PUBLISHED",
        draft_payload={"title": "Vigente"},
        created_by=actor,
        updated_by=actor,
        submitted_by=actor,
        submitted_at=timezone.now(),
    )
    snapshot = Snapshot.objects.create(
        id=uuid4(),
        publication=published_publication,
        revision=1,
        payload={"title": "Snapshot preservado"},
        checksum="1" * 64,
        approved_by=reviewer,
    )

    change_type = ReferenceValue.objects.create(
        kind="CHANGE_TYPE",
        code="NORMAL-WF",
        label="Normal",
    )
    change_data = {
        "title": "Mudança legada",
        "description": "Mudança usada na migração.",
        "unit": unit,
        "change_type": change_type,
        "owner": actor,
        "requester": actor,
        "planned_start": timezone.now() + timedelta(days=1),
        "planned_end": timezone.now() + timedelta(days=1, hours=1),
        "likelihood": 2,
        "impact_score": 2,
        "impact_snapshot": {"captured": True},
        "assessed_by": actor,
        "assessed_at": timezone.now(),
    }
    assessed_change = Change.objects.create(
        external_reference="CHG-WF-REVIEW",
        status="ASSESSED",
        **change_data,
    )
    approved_change = Change.objects.create(
        external_reference="CHG-WF-APPROVED",
        status="APPROVED",
        decision_by=reviewer,
        decision_at=timezone.now(),
        decision_notes="Decisão terminal preservada.",
        **change_data,
    )
    audit = AuditEvent.objects.create(
        actor=actor,
        actor_identifier=actor.username,
        action="LEGACY_WORKFLOW_EVENT",
        object_type="governance.normativerevision",
        object_id=str(review_revision.pk),
        entry_hash="2" * 64,
    )

    executor = MigrationExecutor(connection)
    executor.migrate(latest_targets)
    new_apps = executor.loader.project_state(latest_targets).apps
    NewRevision = new_apps.get_model("governance", "NormativeRevision")
    NewPublication = new_apps.get_model("governance", "Publication")
    NewSnapshot = new_apps.get_model("governance", "PublishedSnapshot")
    NewChange = new_apps.get_model("governance", "ChangeAssessment")
    NewAuditEvent = new_apps.get_model("core", "AuditEvent")

    migrated_revision = NewRevision.objects.get(pk=review_revision.pk)
    assert migrated_revision.state == "RETURNED"
    assert migrated_revision.reviewer_id is None
    assert "revisor nominal" in migrated_revision.return_reason
    assert NewRevision.objects.get(pk=approved_revision.pk).state == "APPROVED"

    migrated_publication = NewPublication.objects.get(pk=review_publication.pk)
    assert migrated_publication.state == "RETURNED"
    assert migrated_publication.reviewer_id is None
    assert "revisor nominal" in migrated_publication.return_reason
    assert NewPublication.objects.get(pk=published_publication.pk).state == "PUBLISHED"
    assert NewSnapshot.objects.get(pk=snapshot.pk).payload == {"title": "Snapshot preservado"}

    migrated_change = NewChange.objects.get(pk=assessed_change.pk)
    assert migrated_change.status == "RETURNED"
    assert migrated_change.decision_reviewer_id is None
    assert "revisor nominal" in migrated_change.return_reason
    assert NewChange.objects.get(pk=approved_change.pk).status == "APPROVED"
    assert NewAuditEvent.objects.get(pk=audit.pk).entry_hash == "2" * 64


@pytest.mark.django_db(transaction=True)
def test_finding_workflow_is_archived_without_changing_source_or_links():
    old_target = [("compliance", "0011_baselinerevision_legacy_unplanned")]
    new_target = [("compliance", "0012_finding_evaluation_record")]
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    apps = executor.loader.project_state(old_target).apps
    User = apps.get_model("auth", "User")
    Program = apps.get_model("compliance", "ComplianceProgram")
    Engagement = apps.get_model("compliance", "ExternalAuditEngagement")
    Report = apps.get_model("compliance", "ExternalAuditReport")
    Finding = apps.get_model("compliance", "ComplianceFinding")
    Action = apps.get_model("compliance", "FindingAction")
    Risk = apps.get_model("governance", "GovernanceRisk")
    Unit = apps.get_model("core", "OrganizationUnit")
    Reference = apps.get_model("governance", "ReferenceValue")
    user = User.objects.create(username="finding-history")
    unit = Unit.objects.create(code="HISTORY", name="Histórico")
    category = Reference.objects.create(kind="RISK_CATEGORY", code="HISTORY", label="Histórico")
    program = Program.objects.create(code="HISTORY", name="Histórico", unit=unit)
    today = timezone.localdate()
    engagement = Engagement.objects.create(
        program=program,
        reference="AUD-HISTORY",
        title="Auditoria histórica",
        audit_firm="Auditoria",
        scope="Controles",
        starts_on=today,
        registered_by=user,
    )
    report = Report.objects.create(
        program=program,
        engagement=engagement,
        reference="REL-HISTORY",
        title="Relatório",
        issuer="Auditoria",
        issued_on=today,
        received_on=today,
        response_due_date=today,
        registered_by=user,
    )
    finding = Finding.objects.create(
        program=program,
        external_report=report,
        reference="ACH-HISTORY",
        title="Constatação original",
        description="Descrição original",
        status="CONCLUIDO_INTERNAMENTE",
        owner=user,
        remediation_summary="Providências registradas",
        completion_notes="Validação antiga",
        completed_by=user,
        completed_at=timezone.now(),
        external_closure_notes="Manifestação externa",
        response_due_date=today,
    )
    action = Action.objects.create(finding=finding, title="Providência", owner=user, due_date=today)
    risk = Risk.objects.create(
        code="R-HISTORY",
        title="Risco original",
        description="Exposição",
        unit=unit,
        owner=user,
        category=category,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response="MITIGATE",
        treatment_plan="Plano original",
        next_review=today,
    )
    finding.risks.add(risk)
    executor = MigrationExecutor(connection)
    executor.migrate(new_target)
    apps = executor.loader.project_state(new_target).apps
    migrated = apps.get_model("compliance", "ComplianceFinding").objects.get(pk=finding.pk)
    assert "status" not in {field.name for field in migrated._meta.fields}
    assert migrated.legacy_workflow["status"] == "CONCLUIDO_INTERNAMENTE"
    assert migrated.legacy_workflow["completed_by_id"] == str(user.pk)
    assert migrated.legacy_workflow["completion_notes"] == "Validação antiga"
    assert migrated.legacy_workflow["external_closure_notes"] == "Manifestação externa"
    assert migrated.title == "Constatação original"
    assert migrated.external_report_id == report.pk
    assert list(migrated.risks.values_list("pk", flat=True)) == [risk.pk]
    assert migrated.actions.get().pk == action.pk
    # Reversing the migration also restores the original workflow data.
    executor = MigrationExecutor(connection)
    executor.migrate(old_target)
    restored = (
        executor.loader.project_state(old_target)
        .apps.get_model("compliance", "ComplianceFinding")
        .objects.get(pk=finding.pk)
    )
    assert restored.status == "CONCLUIDO_INTERNAMENTE"
    assert restored.completed_by_id == user.pk
    assert restored.completion_notes == "Validação antiga"
