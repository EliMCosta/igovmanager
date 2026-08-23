from __future__ import annotations

import csv
import io
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlCadence,
    ControlException,
    ControlTest,
    DiligenceArtifactDirection,
    DiligenceResponseStatus,
    EvidenceArtifact,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingActionStatus,
    FindingResponseStatus,
    FindingStatus,
    ReferenceSourceKind,
    ReportFormat,
    RequirementClass,
    RiskDisposition,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceSource,
)
from compliance.permissions import can_download_evidence
from compliance.services import catalog as catalog_service
from compliance.services import reports as report_service
from compliance.services.catalog import (
    CatalogParseError,
    confirm_catalog_import,
    create_catalog_import,
    parse_scf_csv,
    stage_catalog_import,
)
from compliance.services.diligences import (
    close_diligence,
    close_external_audit_engagement,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import (
    create_action_evidence,
    create_evidence,
    delete_evidence,
    inspect_evidence_file,
)
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding,
    transition_finding_action,
)
from compliance.services.programs import (
    activate_baseline,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.reports import build_report_snapshot, generate_report
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    inherited_result,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, BackgroundJob, JobStatus, Notification, Role, RoleAssignment
from governance.models import GovernanceRisk, ReferenceValue, ReferenceValueKind, RiskResponse
from governance.services.dashboard import build_personal_tasks


def synthetic_scf_csv(*, duplicate=False, bad_cadence=False) -> bytes:
    headers = [
        "SCF Domain",
        "SCF Control",
        "SCF #",
        "Secure Controls Framework (SCF) Control Description",
        "Conformity Validation Cadence",
        "Evidence Request List (ERL) #",
        "SCF Control Question",
        "Relative Control Weighting",
        "PPTDF Applicability",
        "NIST CSF Function Grouping",
        "Possible Solutions & Considerations - Micro-Small Business",
        "Possible Solutions & Considerations - Small Business",
        "Possible Solutions & Considerations - Medium Business",
        "Possible Solutions & Considerations - Large Business",
        "Possible Solutions & Considerations - Enterprise",
        "SCRM Focus - Tier 1 Strategic",
        "SCRM Focus - Tier 2 Operational",
        "SCRM Focus - Tier 3 Tactical",
        "SCR-CMM Level 0",
        "SCR-CMM Level 1",
        "SCR-CMM Level 2",
        "SCR-CMM Level 3",
        "SCR-CMM Level 4",
        "SCR-CMM Level 5",
        "SCF Community Derived",
        "SCF Profile Example",
        "ISO 27001\nInternational standard",
        "Minimum Security Requirements",
        "Risk Threat Summary",
        "Control Threat Summary",
        "Risk R-01",
        "Threat MT-01",
        "Errata 2026.2",
    ]

    def row(code, title, cadence="Annual"):
        values = {header: "" for header in headers}
        values.update(
            {
                "SCF Domain": "Governance",
                "SCF Control": title,
                "SCF #": code,
                "Secure Controls Framework (SCF) Control Description": "Descrição\nmultilinha literal",
                "Conformity Validation Cadence": cadence,
                "Evidence Request List (ERL) #": "ERL-01",
                "SCF Control Question": "O controle está implementado?",
                "Relative Control Weighting": "5",
                "PPTDF Applicability": "People",
                "NIST CSF Function Grouping": "Govern",
                "Possible Solutions & Considerations - Micro-Small Business": "Solução micro",
                "Possible Solutions & Considerations - Small Business": "Solução pequena",
                "Possible Solutions & Considerations - Medium Business": "Solução média",
                "Possible Solutions & Considerations - Large Business": "Solução grande",
                "Possible Solutions & Considerations - Enterprise": "Solução enterprise",
                "SCRM Focus - Tier 1 Strategic": "x",
                "SCR-CMM Level 0": "Inexistente",
                "SCR-CMM Level 1": "Inicial",
                "SCR-CMM Level 2": "Repetível",
                "SCR-CMM Level 3": "Definido",
                "SCR-CMM Level 4": "Medido",
                "SCR-CMM Level 5": "Otimizado",
                "SCF Community Derived": "SCF-C",
                "SCF Profile Example": "P-01",
                "ISO 27001\nInternational standard": "A.5.1\nA.5.2",
                "Risk Threat Summary": "Risk R-01",
                "Control Threat Summary": "Threat MT-01",
                "Risk R-01": "x",
                "Threat MT-01": "x",
                "Errata 2026.2": "",
            }
        )
        return [values[header] for header in headers]

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerow(row("GOV-01", "Governança", "" if bad_cadence else "Annual"))
    writer.writerow(row("GOV-01" if duplicate else "GOV-01.1", "Subcontrole", "Quarterly"))
    return ("\ufeff" + output.getvalue()).encode()


@pytest.fixture
def catalog_factory(user_factory):
    counter = 0

    def create(version="test"):
        nonlocal counter
        counter += 1
        importer = user_factory(role=None, username=f"importer{counter}")
        release = SCFCatalogRelease.objects.create(
            version=f"{version}-{counter}",
            source_hash=f"{counter:064x}",
            source_name="fixture.csv",
            imported_by=importer,
            summary={},
        )
        domain = SCFDomain.objects.create(release=release, code="GOV", name="Governança", sort_order=1)
        control = SCFControl.objects.create(
            release=release,
            domain=domain,
            code="GOV-01",
            source_domain_name="Governance",
            title="Governança",
            description="Descrição",
            cadence=ControlCadence.ANNUAL,
            source_cadence="Annual",
            question="Está implementado?",
            weight=5,
            maturity_criteria={str(level): f"Nível {level}" for level in range(6)},
            content_hash=f"{counter + 20:064x}",
        )
        erl = SCFEvidenceRequest.objects.create(release=release, code="ERL-01")
        SCFEvidenceRequest.controls.through.objects.bulk_create(
            [SCFEvidenceRequest.controls.through(scfevidencerequest=erl, scfcontrol=control)]
        )
        source = SCFReferenceSource.objects.create(
            release=release,
            key=f"external-{counter}",
            name="Lei de teste",
            raw_header="Lei de teste",
            kind=ReferenceSourceKind.EXTERNAL,
            header_lines=["Lei de teste"],
            mapping_count=1,
        )
        reference = SCFReference.objects.create(source=source, reference="Art. 1")
        SCFControlReferenceMapping.objects.create(control=control, reference=reference)
        return release, control, source

    return create


def configured_baseline(program, release, control, actor, *, parent_revision=None, mode=ExecutionMode.LOCAL):
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        parent_revision=parent_revision,
        revision=1,
        created_by=actor,
    )
    if parent_revision is None:
        BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="DSR")
    rebuild_baseline_controls(baseline)
    item = baseline.controls.get(control=control)
    item.owner = actor
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.execution_mode = mode
    item.save()
    return baseline, item


@pytest.mark.django_db
def test_parser_supports_bom_multiline_dynamic_sources_and_hierarchy():
    parsed = parse_scf_csv(synthetic_scf_csv(bad_cadence=True))
    assert parsed.version == "2026.2"
    assert parsed.summary == {
        "controls": 2,
        "domains": 1,
        "profiles": 1,
        "external_sources": 1,
        "active_external_sources": 1,
        "external_mappings": 4,
        "profile_mappings": 2,
        "risk_mappings": 2,
        "threat_mappings": 2,
        "erl_mappings": 2,
        "warnings": 1,
    }
    assert parsed.controls[0].description == "Descrição\nmultilinha literal"
    assert parsed.controls[1].parent_code == "GOV-01"
    assert parsed.controls[0].cadence == ControlCadence.UNSPECIFIED

    with pytest.raises(CatalogParseError, match="duplicado"):
        parse_scf_csv(synthetic_scf_csv(duplicate=True))
    with pytest.raises(CatalogParseError, match="NUL"):
        parse_scf_csv(synthetic_scf_csv() + b"\x00")
    with pytest.raises(CatalogParseError, match="estruturalmente inválido"):
        parse_scf_csv(synthetic_scf_csv() + b'"registro sem fechamento')


def test_provided_scf_2026_2_has_expected_totals():
    source = Path(__file__).resolve().parent.parent / "secure-controls-framework-scf-2026-2.csv"
    if not source.exists():
        pytest.skip("O CSV oficial é fornecido externamente e não é versionado.")
    parsed = parse_scf_csv(source.read_bytes())
    assert parsed.version == "2026.2"
    assert parsed.summary["controls"] == 1_534
    assert parsed.summary["domains"] == 34
    assert parsed.summary["external_sources"] == 252
    assert parsed.summary["active_external_sources"] == 249
    assert parsed.summary["external_mappings"] == 69_791


@pytest.mark.django_db
def test_catalog_import_rolls_back_and_confirmation_is_idempotent(user_factory, monkeypatch):
    user = user_factory(role=Role.ADMIN)
    batch = create_catalog_import(synthetic_scf_csv(), "scf.csv", user)
    batch = stage_catalog_import(batch)
    assert batch.status == "VALIDATED"
    original = catalog_service._bulk_create_catalog

    def fail_after_insert(parsed, target):
        original(parsed, target)
        raise RuntimeError("falha induzida")

    monkeypatch.setattr(catalog_service, "_bulk_create_catalog", fail_after_insert)
    with pytest.raises(RuntimeError, match="induzida"):
        confirm_catalog_import(batch)
    assert SCFCatalogRelease.objects.count() == 0
    batch.refresh_from_db()
    assert batch.status == "VALIDATED"

    monkeypatch.setattr(catalog_service, "_bulk_create_catalog", original)
    release = confirm_catalog_import(batch)
    assert release.controls.count() == 2
    assert release.reference_sources.filter(kind=ReferenceSourceKind.EXTERNAL).count() == 1
    assert confirm_catalog_import(batch).pk == release.pk
    assert AuditEvent.objects.filter(action="SCF_CATALOG_IMPORTED").count() == 1


@pytest.mark.django_db
def test_catalog_upload_is_started_from_operation_imports(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    response = client.post(
        reverse("management:scf-import-upload"),
        {"file": SimpleUploadedFile("scf.csv", synthetic_scf_csv(), content_type="text/csv")},
    )

    batch = SCFCatalogImport.objects.get()
    assert response.status_code == 302
    assert response.url == reverse("management:scf-import-detail", args=[batch.pk])


@pytest.mark.django_db
def test_catalog_detail_polls_while_confirmation_job_is_queued(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    batch = SCFCatalogImport.objects.create(
        original_name="scf.csv",
        source_hash="3" * 64,
        source_content=b"catalog upload",
        uploaded_by=manager,
        status=CatalogImportStatus.VALIDATED,
    )
    BackgroundJob.enqueue(
        "compliance.catalog.import",
        {"batch_id": str(batch.pk)},
        unique_key=f"compliance-catalog-import:{batch.pk}",
    )
    client.force_login(manager)

    response = client.get(reverse("management:scf-import-detail", args=[batch.pk]))

    assert response.status_code == 200
    assert b'hx-trigger="every 2s"' in response.content
    assert b"aguardando execu\xc3\xa7\xc3\xa3o pelo worker" in response.content
    assert b"Confirmar importa\xc3\xa7\xc3\xa3o" not in response.content


@pytest.mark.django_db
def test_catalog_confirmation_retries_a_dead_job(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    batch = SCFCatalogImport.objects.create(
        original_name="scf.csv",
        source_hash="4" * 64,
        source_content=b"catalog upload",
        uploaded_by=manager,
        status=CatalogImportStatus.VALIDATED,
    )
    job, _ = BackgroundJob.enqueue(
        "compliance.catalog.import",
        {"batch_id": str(batch.pk)},
        unique_key=f"compliance-catalog-import:{batch.pk}",
    )
    job.status = JobStatus.DEAD
    job.attempts = job.max_attempts
    job.finished_at = timezone.now()
    job.save(update_fields=["status", "attempts", "finished_at", "updated_at"])
    client.force_login(manager)

    response = client.post(reverse("management:scf-import-confirm", args=[batch.pk]))

    job.refresh_from_db()
    assert response.status_code == 302
    assert response.url == reverse("management:scf-import-detail", args=[batch.pk])
    assert job.status == JobStatus.RETRY
    assert job.attempts == 0
    assert job.finished_at is None


@pytest.mark.django_db
def test_mcr_precedes_dsr_and_all_origins_are_preserved(catalog_factory, user_factory):
    release, control, source = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    selected_source = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="SCF_SOURCE",
        classification=RequirementClass.DSR,
        title=source.name,
        reference=source.key,
        description=source.raw_header,
        content_hash="1" * 64,
    )
    selected_source.controls.add(control)
    obligation = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="LOCAL",
        classification=RequirementClass.MCR,
        title="Obrigação",
        reference="Lei 1",
        description="Obrigatória",
        content_hash="2" * 64,
    )
    obligation.controls.add(control)
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="Escolha")

    [item] = rebuild_baseline_controls(baseline)
    assert item.classification == RequirementClass.MCR
    assert {origin["type"] for origin in item.origins} == {
        "SCF_SOURCE",
        "LOCAL",
        "DIRECT",
    }


@pytest.mark.django_db
def test_baseline_activation_validates_configuration_and_becomes_immutable(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    obligation = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="LOCAL",
        classification=RequirementClass.MCR,
        title="Obrigação",
        reference="Lei",
        description="Teste",
        content_hash="3" * 64,
    )
    obligation.controls.add(control)
    rebuild_baseline_controls(baseline)
    with pytest.raises(ValidationError, match="responsável"):
        activate_baseline(baseline, manager)
    item = baseline.controls.get()
    item.owner = manager
    item.target_maturity = 4
    item.cadence = ControlCadence.ANNUAL
    item.save()
    activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.state == BaselineState.ACTIVE
    assert baseline.snapshot_hash
    baseline.notes = "tentativa"
    with pytest.raises(ValidationError, match="imutáveis"):
        baseline.save()
    item.local_title = "Alteração indevida"
    with pytest.raises(ValidationError, match="imutável"):
        item.save()
    ControlTest.objects.create(
        program_control=item,
        name="Teste reutilizável",
        objective="Validar",
        procedure="Inspecionar",
        expected_result="Evidência suficiente",
        default_executor=manager,
    )
    next_baseline, warnings = create_next_baseline(program, release, manager)
    assert warnings == []
    copied_test = next_baseline.controls.get().tests.get()
    assert copied_test.name == "Teste reutilizável"
    assert copied_test.default_executor == manager
    with pytest.raises(ValidationError, match="não podem ser excluídos"):
        item.delete()
    with pytest.raises(ValidationError, match="imutáveis"):
        obligation.controls.clear()


@pytest.mark.django_db
def test_baseline_defaults_rechecks_state_before_bulk_update(
    client,
    catalog_factory,
    user_factory,
    monkeypatch,
):
    release, control, _ = catalog_factory()
    original_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    replacement_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-LOCK", name="Defaults lock")
    baseline, item = configured_baseline(program, release, control, original_owner)

    class RacingDefaultsForm:
        def __init__(self, *args, **kwargs):
            self.cleaned_data = {
                "owner": replacement_owner,
                "target_maturity": 5,
                "execution_mode": ExecutionMode.CENTRAL,
                "cadence": ControlCadence.ANNUAL,
            }

        def is_valid(self):
            BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
            return True

    monkeypatch.setattr("compliance.views.BaselineDefaultsForm", RacingDefaultsForm)
    client.force_login(original_owner)

    response = client.post(reverse("compliance:baseline-defaults", args=[baseline.pk]), {})

    assert response.status_code == 403
    item.refresh_from_db()
    assert item.owner_id == original_owner.pk
    assert item.target_maturity == 3
    assert item.execution_mode == ExecutionMode.LOCAL


@pytest.mark.django_db
def test_explicit_unit_adoption_and_central_result_inheritance(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent_baseline, parent_item = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    activate_baseline(parent_baseline, executor)
    campaign = start_campaign(
        program=institutional,
        name="Central",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.save()
    create_evidence(
        actor=executor,
        program=institutional,
        assessment=assessment,
        title="Política restrita",
        url="https://example.org/politica-restrita",
    )
    shared_evidence = create_evidence(
        actor=executor,
        program=institutional,
        assessment=assessment,
        title="Política compartilhada",
        url="https://example.org/politica-compartilhada",
        shared=True,
    )
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    ControlTest.objects.create(
        program_control=parent_item,
        name="Teste institucional",
        objective="Uniformizar a verificação",
        procedure="Revisar a política",
        expected_result="Política aprovada",
    )

    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Unidade", unit=unit, parent=institutional)
    child_baseline, warnings = create_next_baseline(
        child, release, unit_manager, parent_revision=parent_baseline
    )
    assert warnings == []
    child_item = child_baseline.controls.get()
    assert child_item.inherited and child_item.execution_mode == ExecutionMode.CENTRAL
    assert child_item.tests.get().name == "Teste institucional"
    activate_baseline(child_baseline, unit_manager)
    child.refresh_from_db()
    assert inherited_result(child_item).pk == assessment.pk
    assert child.baseline_outdated is False
    report = ComplianceReport.objects.create(
        program=child,
        format=ReportFormat.CSV,
        requested_by=unit_manager,
    )
    snapshot = build_report_snapshot(report)
    assert snapshot["results"][0]["assessment_id"] == str(assessment.pk)
    assert snapshot["results"][0]["inherited"] is True
    assert [item["sha256"] for item in snapshot["evidence_manifest"]] == [shared_evidence.sha256]


@pytest.mark.django_db
def test_exception_requires_another_global_manager_and_expiration_notifies(
    catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent, _ = configured_baseline(institutional, release, control, global_manager)
    activate_baseline(parent, global_manager)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_manager, role=Role.GOVERNANCE_MANAGER, unit=None)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    baseline, _ = create_next_baseline(child, release, unit_manager, parent_revision=parent)
    item = baseline.controls.get()
    item.owner = unit_manager
    item.save()
    activate_baseline(baseline, unit_manager)
    exception = ControlException(
        program_control=item,
        justification="Impossibilidade temporária",
        compensating_controls="Revisão manual",
        valid_until=timezone.localdate() + timedelta(days=1),
        requested_by=unit_manager,
    )
    exception.full_clean()
    exception.save()
    with pytest.raises(ValidationError, match="solicitante"):
        decide_exception(exception, unit_manager, approve=True)
    another = user_factory(role=Role.GOVERNANCE_MANAGER)
    decide_exception(exception, another, approve=True)
    schedule_compliance_work()
    assert item.assessments.count() == 0
    ControlException.objects.filter(pk=exception.pk).update(
        valid_until=timezone.localdate() - timedelta(days=1)
    )
    result = schedule_compliance_work()
    exception.refresh_from_db()
    assert result["expired_exceptions"] == 1
    assert exception.status == ExceptionStatus.EXPIRED
    assert item.assessments.count() == 1
    assert unit_manager.notifications.filter(dedup_key__startswith="compliance-exception-expired").exists()


@pytest.mark.django_db
def test_assessment_requires_evidence_blocks_self_approval_and_opens_finding(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Teste",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    assert assessment.snapshot["executor_id"] == str(executor.pk)
    assert assessment.snapshot["reviewer_id"] == str(second_line.pk)
    assert assessment.snapshot["due_date"] == campaign.due_date.isoformat()
    assessment.result = ConformityResult.PARTIAL
    assessment.actual_maturity = 2
    assessment.justification = "Evidência incompleta"
    assessment.save()
    with pytest.raises(ValidationError, match="evidência"):
        submit_assessment(assessment, executor)
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Registro",
        url="https://example.org/evidencia",
    )
    submit_assessment(assessment, executor)
    with pytest.raises(ValidationError, match="própria"):
        approve_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.status == FindingStatus.OPEN
    assert ComplianceFinding.objects.filter(assessment=assessment).count() == 1
    with pytest.raises(ValidationError, match="imutáveis"):
        assessment.save()


@pytest.mark.django_db
def test_assessment_approval_advances_due_date_after_owner_role_is_removed(
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="OWNER-ROLE", name="Alteração de papel")
    baseline, item = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Teste após alteração de papel",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NOT_APPLICABLE
    assessment.actual_maturity = 0
    assessment.justification = "O controle não se aplica neste ciclo."
    assessment.save()
    submit_assessment(assessment, executor)
    RoleAssignment.objects.filter(user=executor).delete()

    approve_assessment(assessment, second_line)

    assessment.refresh_from_db()
    item.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    assert item.next_due is not None
    assert item.next_due > timezone.localdate()


@pytest.mark.django_db
def test_finding_requires_second_line_validation(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    remediation_executor = user_factory(role=Role.COMPLIANCE_MANAGER)
    verifier = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Teste",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=verifier,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Falha"
    assessment.save()
    submit_assessment(assessment, executor)
    approve_assessment(assessment, verifier)
    finding = assessment.findings.get()
    finding.response_due_date = timezone.localdate() + timedelta(days=10)
    with pytest.raises(ValidationError, match="só se aplica"):
        finding.full_clean()
    finding.response_due_date = None
    finding.severity = "HIGH"
    finding.owner = executor
    finding.remediation_due_date = timezone.localdate() + timedelta(days=20)
    finding.risk_disposition = RiskDisposition.NOT_APPLICABLE
    finding.risk_justification = "Desvio operacional sem alteração do cenário de risco."
    finding.save()
    client.force_login(executor)
    edit_response = client.get(reverse("compliance:finding-edit", args=[finding.pk]))
    assert edit_response.status_code == 200
    assert 'name="response_due_date"' not in edit_response.content.decode()
    action = create_finding_action(
        finding=finding,
        actor=executor,
        title="Corrigir configuração",
        description="Aplicar a configuração aprovada.",
        owner=remediation_executor,
        due_date=finding.remediation_due_date,
    )
    transition_finding(finding, executor, FindingStatus.REMEDIATING)
    action_evidence = create_action_evidence(
        actor=remediation_executor,
        action=action,
        title="Registro da correção",
        url="https://example.org/correcao",
    )
    with pytest.raises(ValidationError, match="avaliação e de providência"):
        create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Sucessão entre origens distintas",
            url="https://example.org/sucessao-invalida",
            supersedes=action_evidence,
        )
    transition_finding_action(
        action,
        remediation_executor,
        FindingActionStatus.COMPLETED,
        completion_notes="Configuração aplicada.",
    )
    conclusion_url = reverse(
        "compliance:finding-move",
        args=[finding.pk, FindingStatus.VERIFYING],
    )
    client.force_login(verifier)
    coordinator_detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert conclusion_url not in coordinator_detail.content.decode()
    client.force_login(executor)
    owner_detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert conclusion_url in owner_detail.content.decode()
    with pytest.raises(ValidationError, match="1ª linha responsável"):
        transition_finding(
            finding,
            verifier,
            FindingStatus.VERIFYING,
            notes="Coordenação tentando submeter e validar a conclusão.",
        )
    transition_finding(
        finding,
        executor,
        FindingStatus.VERIFYING,
        notes="Todas as providências foram executadas.",
    )
    with pytest.raises(ValidationError, match="2ª linha"):
        transition_finding(
            finding,
            executor,
            FindingStatus.INTERNALLY_COMPLETED,
            notes="Eu mesmo validei.",
        )
    with pytest.raises(ValidationError, match="executou"):
        transition_finding(
            finding,
            remediation_executor,
            FindingStatus.INTERNALLY_COMPLETED,
            notes="Validação pelo executor da providência.",
        )
    client.force_login(verifier)
    detail_response = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert "Todas as providências foram executadas." in detail_response.content.decode()
    transition_finding(
        finding,
        verifier,
        FindingStatus.INTERNALLY_COMPLETED,
        notes="Evidências e conclusão validadas.",
    )
    finding.refresh_from_db()
    assert finding.status == FindingStatus.INTERNALLY_COMPLETED
    assert finding.completed_by == verifier
    assert finding.remediation_summary == "Todas as providências foram executadas."
    assert finding.completion_notes == "Evidências e conclusão validadas."
    detail_response = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert reverse("compliance:finding-edit", args=[finding.pk]) not in detail_response.content.decode()
    assert client.get(reverse("compliance:finding-edit", args=[finding.pk])).status_code == 403
    assert (
        client.post(
            reverse("compliance:finding-link-risks", args=[finding.pk]),
            {"no_link_justification": "Tentativa posterior à conclusão."},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/conformidade/achados/{finding.pk}/",
            {"severity": "LOW"},
            content_type="application/json",
        ).status_code
        == 403
    )
    finding.severity = "LOW"
    with pytest.raises(ValidationError, match="reabertos"):
        finding.save()


@pytest.mark.django_db
def test_external_audit_finding_tracks_response_and_providences_separately(
    tmp_path, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.SERVICE_ARCHITECT)
    other_action_owner = user_factory(role=Role.SERVICE_ARCHITECT)
    program = ComplianceProgram.objects.create(code="AUD-EXT", name="Achados externos")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-2026",
        title="Auditoria anual",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Governança e controles de TI.",
        starts_on=timezone.localdate() - timedelta(days=3),
    )
    upload = SimpleUploadedFile(
        "relatorio.pdf",
        b"%PDF-1.4\nrelatorio independente\n%%EOF",
        content_type="application/pdf",
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-2026-01",
            title="Relatório anual",
            issued_on=timezone.localdate() - timedelta(days=2),
            received_on=timezone.localdate() - timedelta(days=2),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=upload,
        )
        assert ExternalAuditReport.objects.get(pk=report.pk).sha256
        with pytest.raises(ValidationError, match="anteceder o recebimento do relatório"):
            create_external_finding(
                report=report,
                actor=second_line,
                reference="ACH-PRAZO-ANTERIOR",
                title="Prazo anterior ao recebimento",
                description="O prazo informado antecede o recebimento do relatório.",
                severity="HIGH",
                owner=owner,
                response_due_date=report.received_on - timedelta(days=1),
            )
        deadline_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-PRAZO",
            title="Prazo inconsistente",
            description="O prazo do achado ainda não foi definido.",
            severity="HIGH",
            owner=owner,
        )
        deadline_finding.risk_disposition = RiskDisposition.NOT_APPLICABLE
        deadline_finding.risk_justification = "Triagem concluída sem vínculo adicional."
        deadline_finding.save()
        create_finding_action(
            finding=deadline_finding,
            actor=owner,
            title="Providência com prazo posterior",
            description="Executar a providência após o prazo proposto para o achado.",
            owner=action_owner,
            due_date=timezone.localdate() + timedelta(days=30),
        )
        deadline_finding.remediation_due_date = timezone.localdate() + timedelta(days=20)
        with pytest.raises(ValidationError, match="providência existente"):
            deadline_finding.full_clean()
        ComplianceFinding.objects.filter(pk=deadline_finding.pk).update(
            remediation_due_date=deadline_finding.remediation_due_date
        )
        deadline_finding.refresh_from_db()
        with pytest.raises(ValidationError, match="providência não pode ultrapassar"):
            transition_finding(
                deadline_finding,
                second_line,
                FindingStatus.REMEDIATING,
            )

        unanswered_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-SEM-RESPOSTA",
            title="Conclusão interna sem resposta externa",
            description="A providência terminou, mas a resposta externa continua pendente.",
            severity="LOW",
            owner=owner,
            response_due_date=timezone.localdate() - timedelta(days=1),
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
        ComplianceFinding.objects.filter(pk=unanswered_finding.pk).update(
            status=FindingStatus.INTERNALLY_COMPLETED
        )
        unanswered_finding.refresh_from_db()
        with pytest.raises(ValidationError, match="resposta formal"):
            transition_finding(
                unanswered_finding,
                second_line,
                FindingStatus.CLOSED,
                notes="Tentativa de encerramento sem resposta.",
            )
        assert any(
            item["url"]
            == reverse("compliance:finding-detail", args=[unanswered_finding.pk])
            for item in build_personal_tasks(owner, raw_domain="conformidade")["tasks"]
        )

        finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-01",
            title="Ausência de revisão periódica",
            description="A revisão não foi evidenciada.",
            recommendation="Formalizar e executar a revisão.",
            severity="HIGH",
            owner=owner,
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
        finding_notification = Notification.objects.get(
            recipient=owner,
            dedup_key=(
                f"compliance-external-finding-assigned:{finding.pk}:{finding.owner_id}"
            ),
        )
        assert BackgroundJob.objects.filter(
            job_type="notification.email",
            unique_key=f"email:{finding_notification.dedup_key}",
        ).exists()
        finding.risk_disposition = RiskDisposition.NOT_APPLICABLE
        finding.risk_justification = "O risco já está coberto pelo controle corretivo."
        finding.save()
        action = create_finding_action(
            finding=finding,
            actor=owner,
            title="R" * 240,
            description="Revisar e aprovar o procedimento.",
            owner=action_owner,
            due_date=finding.remediation_due_date,
        )
        with pytest.raises(ValidationError, match="Reatribua"):
            RoleAssignment.objects.create(user=action_owner, role=Role.AUDITOR)
        action_notification = Notification.objects.get(
            recipient=action_owner,
            dedup_key=f"compliance-finding-action-assigned:{action.pk}:{action.owner_id}",
        )
        notification_title_max_length = Notification._meta.get_field("title").max_length
        assert action.title == "R" * 240
        assert action_notification.title == (
            f"Providência atribuída: {action.title}"[:notification_title_max_length]
        )
        assert BackgroundJob.objects.filter(
            job_type="notification.email",
            unique_key=f"email:{action_notification.dedup_key}",
        ).exists()
        with pytest.raises(ValidationError, match="cadastrar providências"):
            create_finding_action(
                finding=finding,
                actor=action_owner,
                title="Providência sem autorização",
                description="Não deve ser criada pelo responsável de outra providência.",
                owner=action_owner,
                due_date=finding.remediation_due_date,
            )
        other_action = create_finding_action(
            finding=finding,
            actor=owner,
            title="Atualizar o procedimento",
            description="Publicar a versão revisada.",
            owner=other_action_owner,
            due_date=finding.remediation_due_date,
        )
        with pytest.raises(ValidationError, match="adicionar evidências"):
            create_action_evidence(
                actor=action_owner,
                action=other_action,
                title="Evidência em providência alheia",
                url="https://example.org/evidencia-indevida",
            )
        extended_due_date = finding.response_due_date + timedelta(days=5)
        extension = request_deadline_extension(
            finding,
            owner,
            kind="RESPONSE",
            requested_due_date=extended_due_date,
            justification="A área necessita consolidar evidências adicionais.",
        )
        decide_deadline_extension(
            extension,
            second_line,
            approve=True,
            notes="Prorrogação aprovada antes do vencimento.",
        )
        finding.refresh_from_db()
        assert finding.response_due_date == extended_due_date
        extension.justification = "Tentativa de alterar o histórico."
        with pytest.raises(ValidationError, match="imutável"):
            extension.save()
        transition_finding(finding, second_line, FindingStatus.REMEDIATING)

        response = submit_finding_response(
            finding,
            owner,
            response_text="Concordamos e executaremos a providência até o prazo informado.",
        )
        assert response.status == FindingResponseStatus.SUBMITTED
        with pytest.raises(ValidationError, match="2ª linha"):
            review_finding_response(response, owner, approve=True)
        review_finding_response(response, second_line, approve=True)
        pending_response_extension = request_deadline_extension(
            finding,
            owner,
            kind="RESPONSE",
            requested_due_date=finding.response_due_date + timedelta(days=2),
            justification="Solicitação criada enquanto a resposta estava em revisão.",
        )
        with pytest.raises(ValidationError, match="prorrogação pendente"):
            send_finding_response(
                response,
                second_line,
                delivery_reference="PROTOCOLO-BLOQUEADO",
            )
        decide_deadline_extension(
            pending_response_extension,
            second_line,
            approve=False,
            notes="A resposta já está pronta para envio.",
        )
        send_finding_response(response, second_line, delivery_reference="PROTOCOLO-123")
        response.refresh_from_db()
        finding.refresh_from_db()
        assert response.status == FindingResponseStatus.SENT
        assert finding.status == FindingStatus.REMEDIATING
        assert finding.response_overdue is False
        with pytest.raises(ValidationError, match="já foi enviada"):
            submit_finding_response(
                finding,
                owner,
                response_text="Tentativa de criar versão após o envio.",
            )
        response.response_text = "Tentativa de alterar a resposta já enviada."
        with pytest.raises(ValidationError, match="imutável"):
            response.save()
        stale_extension = request_deadline_extension(
            finding,
            owner,
            kind="REMEDIATION",
            requested_due_date=finding.remediation_due_date + timedelta(days=5),
            justification="Solicitação pendente antes da conclusão do achado.",
        )

        create_action_evidence(
            actor=action_owner,
            action=action,
            title="Ata da revisão",
            url="https://example.org/ata-revisao",
        )
        transition_finding_action(
            action,
            action_owner,
            FindingActionStatus.COMPLETED,
            completion_notes="Procedimento revisado e aprovado.",
        )
        create_action_evidence(
            actor=other_action_owner,
            action=other_action,
            title="Procedimento publicado",
            url="https://example.org/procedimento-publicado",
        )
        transition_finding_action(
            other_action,
            other_action_owner,
            FindingActionStatus.COMPLETED,
            completion_notes="Nova versão publicada.",
        )
        transition_finding(
            finding,
            owner,
            FindingStatus.VERIFYING,
            notes="Providência concluída com evidência anexada.",
        )
        with pytest.raises(ValidationError, match="prorrogação pendente"):
            transition_finding(
                finding,
                second_line,
                FindingStatus.INTERNALLY_COMPLETED,
                notes="Conclusão ainda não pode ser validada.",
            )
        decide_deadline_extension(
            stale_extension,
            second_line,
            approve=False,
            notes="As providências já foram concluídas no prazo vigente.",
        )
        transition_finding(
            finding,
            second_line,
            FindingStatus.INTERNALLY_COMPLETED,
            notes="Conclusão validada pela gestão de conformidade.",
        )
        with pytest.raises(ValidationError, match="após o envio"):
            request_deadline_extension(
                finding,
                owner,
                kind="RESPONSE",
                requested_due_date=finding.response_due_date + timedelta(days=1),
                justification="Tentativa de prorrogar uma resposta já enviada.",
            )
        with pytest.raises(ValidationError, match="conclusão interna"):
            request_deadline_extension(
                finding,
                owner,
                kind="REMEDIATION",
                requested_due_date=finding.remediation_due_date + timedelta(days=1),
                justification="Tentativa de prorrogar providências concluídas.",
            )
        transition_finding(
            finding,
            second_line,
            FindingStatus.CLOSED,
            notes="Encerramento confirmado no ofício EXT-45.",
        )
        finding.refresh_from_db()
        assert finding.status == FindingStatus.CLOSED
        assert finding.external_closure_notes == "Encerramento confirmado no ofício EXT-45."
        with pytest.raises(ValidationError, match="encerrados"):
            submit_finding_response(
                finding,
                owner,
                response_text="Tentativa de responder um achado encerrado.",
            )
        with pytest.raises(ValidationError, match="encerrados"):
            request_deadline_extension(
                finding,
                owner,
                kind="REMEDIATION",
                requested_due_date=finding.remediation_due_date + timedelta(days=1),
                justification="Tentativa de prorrogar um achado encerrado.",
            )
        with pytest.raises(ValidationError, match="já foi decidida"):
            decide_deadline_extension(
                stale_extension,
                second_line,
                approve=True,
                notes="Tentativa de aprovar uma solicitação obsoleta.",
            )


@pytest.mark.django_db
def test_external_audit_engagement_can_be_closed_after_pending_work_is_resolved(
    tmp_path, client, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-CLOSE", name="Encerramento de auditoria")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-CLOSE-2026",
        title="Auditoria pronta para encerramento",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Controles de encerramento.",
        starts_on=timezone.localdate(),
    )
    with pytest.raises(ValidationError, match="recebimento do relatório"):
        close_external_audit_engagement(engagement, second_line)

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-CLOSE-2026",
            title="Relatório sem pendências",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "relatorio-encerramento.pdf",
                b"%PDF-1.4\nrelatorio sem pendencias\n%%EOF",
                content_type="application/pdf",
            ),
        )

    client.force_login(second_line)
    response = client.post(
        reverse("compliance:external-audit-engagement-close", args=[engagement.pk])
    )

    assert response.status_code == 302
    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    detail = client.get(reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert "Encerrar auditoria" not in detail.content.decode()
    with pytest.raises(ValidationError, match="encerrada"):
        create_external_audit_diligence(
            engagement=engagement,
            actor=second_line,
            reference="DIL-APOS-CLOSE",
            title="Diligência tardia",
            request_text="Não deve ser registrada.",
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=5),
            owner=owner,
        )
    with pytest.raises(ValidationError, match="encerrada"):
        create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-APOS-CLOSE",
            title="Achado tardio",
            description="Não deve ser registrado.",
            owner=owner,
        )


@pytest.mark.django_db
def test_second_line_registers_external_report_and_finding_through_web(
    tmp_path, client, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="WEB-EXT", name="Achados externos pela web")
    client.force_login(second_line)
    response = client.post(
        reverse("compliance:external-audit-engagement-create", args=[program.pk]),
        {
            "reference": "AUD-WEB-01",
            "title": "Auditoria pela interface",
            "audit_firm": "Auditoria Contratada Ltda.",
            "scope": "Escopo contratado.",
            "starts_on": timezone.localdate().isoformat(),
            "notes": "Auditoria contratada.",
        },
    )
    engagement = ExternalAuditEngagement.objects.get(reference="AUD-WEB-01")
    assert response.status_code == 302
    assert response.url == reverse(
        "compliance:external-audit-engagement-detail", args=[engagement.pk]
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        response = client.post(
            reverse("compliance:external-report-create", args=[engagement.pk]),
            {
                "reference": "RAI-WEB-01",
                "title": "Relatório pela interface",
                "issued_on": timezone.localdate().isoformat(),
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "file": SimpleUploadedFile(
                    "relatorio-web.pdf",
                    b"%PDF-1.4\nrelatorio web\n%%EOF",
                    content_type="application/pdf",
                ),
                "notes": "Recebido por ofício.",
            },
        )
        report = ExternalAuditReport.objects.get(reference="RAI-WEB-01")
        assert response.status_code == 302
        assert response.url == reverse("compliance:external-report-detail", args=[report.pk])

        response = client.post(
            reverse("compliance:external-finding-create", args=[report.pk]),
            {
                "reference": "ACH-WEB-01",
                "title": "Achado registrado pela interface",
                "description": "Descrição original.",
                "recommendation": "Providenciar correção.",
                "severity": "HIGH",
                "owner": str(owner.pk),
                "response_due_date": report.response_due_date.isoformat(),
                "remediation_due_date": (
                    timezone.localdate() + timedelta(days=30)
                ).isoformat(),
            },
        )
        finding = ComplianceFinding.objects.get(reference="ACH-WEB-01")
        assert response.status_code == 302
        detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
        assert detail.status_code == 200
        assert "O envio da resposta e a conclusão das providências" in detail.content.decode()


@pytest.mark.django_db
def test_external_audit_reports_api_is_for_second_line_not_audit_unit(
    tmp_path, client, user_factory, unit
):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.SERVICE_ARCHITECT)
    program = ComplianceProgram.objects.create(code="API-EXT", name="Achados externos pela API")

    client.force_login(audit_user)
    management_response = client.get(reverse("management:dashboard"))
    assert management_response.status_code == 200
    assert reverse("compliance:compliance-dashboard") not in management_response.content.decode()
    assert client.get(reverse("compliance:compliance-dashboard")).status_code == 403
    assert client.get("/api/v1/conformidade/relatorios-auditoria/").status_code == 403

    client.force_login(second_line)
    with override_settings(MEDIA_ROOT=tmp_path):
        engagement_response = client.post(
            "/api/v1/conformidade/auditorias-externas/",
            {
                "program": str(program.pk),
                "reference": "AUD-API-01",
                "title": "Auditoria pela API",
                "audit_firm": "Auditoria Contratada Ltda.",
                "scope": "Escopo contratado.",
                "starts_on": timezone.localdate().isoformat(),
            },
        )
        assert engagement_response.status_code == 201
        engagement_id = engagement_response.json()["id"]
        diligence_response = client.post(
            "/api/v1/conformidade/diligencias-auditoria/",
            {
                "engagement": engagement_id,
                "reference": "DIL-API-01",
                "title": "Evidências prévias",
                "request_text": "Apresentar documentos antes da emissão do relatório.",
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (
                    timezone.localdate() + timedelta(days=5)
                ).isoformat(),
                "owner": str(owner.pk),
            },
        )
        assert diligence_response.status_code == 201
        assert diligence_response.json()["engagement"] == engagement_id
        response = client.post(
            "/api/v1/conformidade/relatorios-auditoria/",
            {
                "engagement": engagement_id,
                "reference": "RAI-API-01",
                "title": "Relatório pela API",
                "issued_on": timezone.localdate().isoformat(),
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "file": SimpleUploadedFile(
                    "relatorio-api.pdf",
                    b"%PDF-1.4\nrelatorio api\n%%EOF",
                    content_type="application/pdf",
                ),
            },
        )
        assert response.status_code == 201
        report_id = response.json()["id"]
        response = client.post(
            f"/api/v1/conformidade/relatorios-auditoria/{report_id}/achados/",
            {
                "reference": "ACH-AUDIT-01",
                "title": "Achado indevidamente atribuído à AUDIT",
                "description": "A 3ª linha não deve receber providências na plataforma.",
                "severity": "HIGH",
                "owner": str(audit_user.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert response.status_code == 400
        response = client.post(
            f"/api/v1/conformidade/relatorios-auditoria/{report_id}/achados/",
            {
                "reference": "ACH-API-01",
                "title": "Achado pela API",
                "description": "Descrição original.",
                "recommendation": "Executar a providência.",
                "severity": "HIGH",
                "owner": str(owner.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert response.status_code == 201
        assert response.json()["external_report"] == report_id
        visible_finding = ComplianceFinding.objects.get(pk=response.json()["id"])
        create_finding_action(
            finding=visible_finding,
            actor=owner,
            title="Providência atribuída",
            description="Providência visível ao responsável designado.",
            owner=action_owner,
            due_date=visible_finding.remediation_due_date,
        )
        sibling_response = client.post(
            f"/api/v1/conformidade/relatorios-auditoria/{report_id}/achados/",
            {
                "reference": "ACH-CONFIDENCIAL",
                "title": "Achado reservado a outra equipe",
                "description": "Este achado não pertence ao escopo do responsável da providência.",
                "severity": "MEDIUM",
                "owner": str(owner.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert sibling_response.status_code == 201

        risk_category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY,
            code="API-COMPLIANCE",
            label="Conformidade da API",
        )
        risk = GovernanceRisk.objects.create(
            code="R-API-COMPLIANCE",
            title="Risco vinculado pela API",
            description="Risco usado para validar a coerência da triagem.",
            category=risk_category,
            unit=unit,
            owner=owner,
            probability=2,
            impact=2,
            residual_probability=1,
            residual_impact=1,
            response=RiskResponse.MITIGATE,
            treatment_plan="Acompanhar o achado.",
            next_review=timezone.localdate() + timedelta(days=30),
        )
        inconsistent_risk_response = client.patch(
            f"/api/v1/conformidade/achados/{visible_finding.pk}/",
            {
                "risk_disposition": RiskDisposition.NOT_APPLICABLE,
                "risk_justification": "Justificativa incompatível com o vínculo.",
                "risks": [str(risk.pk)],
            },
            content_type="application/json",
        )
        assert inconsistent_risk_response.status_code == 400
        assert "risk_disposition" in inconsistent_risk_response.json()["error"]["detail"]

        client.force_login(action_owner)
        scoped_children = client.get(
            f"/api/v1/conformidade/relatorios-auditoria/{report_id}/achados/"
        )
        assert scoped_children.status_code == 200
        assert [item["id"] for item in scoped_children.json()] == [str(visible_finding.pk)]
        report_detail = client.get(
            reverse("compliance:external-report-detail", args=[report_id])
        )
        assert report_detail.status_code == 200
        assert "Achado pela API" in report_detail.content.decode()
        assert "Achado reservado a outra equipe" not in report_detail.content.decode()
        engagement_detail = client.get(
            reverse("compliance:external-audit-engagement-detail", args=[engagement_id])
        )
        assert engagement_detail.status_code == 200
        assert "Evidências prévias" not in engagement_detail.content.decode()
        report_list = client.get(reverse("compliance:external-report-list"))
        assert report_list.status_code == 200
        listed_report = list(report_list.context["reports"])[0]
        assert listed_report.findings.count() == 1
        engagement_list = client.get(reverse("compliance:external-audit-engagement-list"))
        assert engagement_list.status_code == 200
        listed_engagement = list(engagement_list.context["engagements"])[0]
        assert listed_engagement.diligences.count() == 0
        assert listed_engagement.reports.count() == 1

        client.force_login(second_line)
        response = client.post(
            f"/api/v1/conformidade/auditorias-externas/{engagement_id}/encerrar/"
        )
        assert response.status_code == 400


@pytest.mark.django_db
def test_audit_role_cannot_be_combined_with_compliance_roles(user_factory):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)

    with pytest.raises(ValidationError, match="não podem ser atribuídos"):
        RoleAssignment.objects.create(user=audit_user, role=Role.COMPLIANCE_MANAGER)
    with pytest.raises(ValidationError, match="não pode coexistir"):
        RoleAssignment.objects.create(user=second_line, role=Role.AUDITOR)


@pytest.mark.django_db
def test_pre_report_diligence_is_linked_reviewed_sent_and_closed(
    tmp_path, client, user_factory
):
    coordinator = user_factory(role=Role.COMPLIANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    governance_coordinator = user_factory(role=Role.GOVERNANCE_MANAGER)
    audit_user = user_factory(role=Role.AUDITOR)
    program = ComplianceProgram.objects.create(code="DIL-EXT", name="Diligências externas")
    engagement = create_external_audit_engagement(
        program=program,
        actor=coordinator,
        reference="AUD-DIL-2026",
        title="Auditoria independente 2026",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Controles de governança de TI.",
        starts_on=timezone.localdate() - timedelta(days=2),
        expected_report_on=timezone.localdate() + timedelta(days=30),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=coordinator,
        reference="DIL-001",
        title="Solicitação de evidências",
        request_text="Apresentar atas e documentos comprobatórios.",
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate() + timedelta(days=5),
        owner=owner,
    )
    assert diligence.engagement == engagement
    assert Notification.objects.filter(
        recipient=owner,
        dedup_key__startswith="external-audit-diligence-assigned:",
    ).exists()
    overdue_diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=coordinator,
        reference="DIL-ATRASADA",
        title="Solicitação vencida",
        request_text="Apresentar documento adicional.",
        received_on=timezone.localdate() - timedelta(days=2),
        response_due_date=timezone.localdate() - timedelta(days=1),
        owner=owner,
    )
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=owner,
        dedup_key__startswith=f"external-audit-diligence-due:{overdue_diligence.pk}:",
    ).exists()
    assert Notification.objects.filter(
        recipient=reviewer,
        dedup_key__startswith=(
            f"external-audit-diligence-escalation:{overdue_diligence.pk}:"
        ),
    ).exists()
    assert any(
        item["url"]
        == reverse(
            "compliance:external-audit-diligence-detail",
            args=[overdue_diligence.pk],
        )
        for item in build_personal_tasks(owner)["tasks"]
    )

    create_diligence_artifact(
        diligence=diligence,
        actor=coordinator,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Ofício da auditoria",
        url="https://example.org/oficio-diligencia",
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=owner,
        direction=DiligenceArtifactDirection.RESPONSE,
        title="Ata solicitada",
        url="https://example.org/ata",
    )
    diligence.refresh_from_db()
    assert diligence.status == ExternalAuditDiligenceStatus.IN_PROGRESS
    with pytest.raises(ValidationError, match="2ª linha"):
        create_diligence_artifact(
            diligence=diligence,
            actor=owner,
            direction=DiligenceArtifactDirection.DELIVERY,
            title="Protocolo indevido",
            url="https://example.org/protocolo",
        )

    extension = request_diligence_extension(
        diligence,
        owner,
        requested_due_date=diligence.response_due_date + timedelta(days=3),
        justification="Necessidade de consolidar documentos de duas áreas.",
    )
    with pytest.raises(ValidationError, match="2ª linha"):
        decide_diligence_extension(extension, owner, approve=True)
    decide_diligence_extension(
        extension,
        reviewer,
        approve=True,
        notes="Prazo compatível com a solicitação externa.",
    )
    diligence.refresh_from_db()
    assert diligence.response_due_date == extension.requested_due_date

    with pytest.raises(ValidationError, match="responsável ou a 2ª linha"):
        submit_diligence_response(
            diligence,
            governance_coordinator,
            response_text="Resposta preparada por coordenador sem responsabilidade.",
        )
    client.force_login(governance_coordinator)
    detail = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert detail.status_code == 200
    assert (
        reverse("compliance:external-audit-diligence-response-submit", args=[diligence.pk])
        not in detail.content.decode()
    )

    response = submit_diligence_response(
        diligence,
        owner,
        response_text="Encaminhamos as atas e evidências solicitadas.",
    )
    assert response.status == DiligenceResponseStatus.SUBMITTED
    with pytest.raises(ValidationError, match="2ª linha"):
        review_diligence_response(response, owner, approve=True)
    review_diligence_response(response, coordinator, approve=True)
    pending_extension = request_diligence_extension(
        diligence,
        owner,
        requested_due_date=diligence.response_due_date + timedelta(days=2),
        justification="Solicitação criada durante a revisão da resposta.",
    )
    with pytest.raises(ValidationError, match="prorrogação pendente"):
        send_diligence_response(
            response,
            coordinator,
            delivery_reference="PROTOCOLO-DIL-BLOQUEADO",
        )
    decide_diligence_extension(
        pending_extension,
        reviewer,
        approve=False,
        notes="A resposta já está pronta para envio.",
    )
    client.force_login(coordinator)
    send_result = client.post(
        reverse("compliance:external-audit-diligence-response-send", args=[response.pk]),
        {"delivery_reference": "PROTOCOLO-DIL-001"},
    )
    assert send_result.status_code == 302
    response.refresh_from_db()
    assert response.status == DiligenceResponseStatus.SENT
    create_diligence_artifact(
        diligence=diligence,
        actor=coordinator,
        direction=DiligenceArtifactDirection.DELIVERY,
        title="Comprovante de envio",
        url="https://example.org/protocolo-dil-001",
    )
    close_diligence(
        diligence,
        reviewer,
        notes="Recebimento confirmado pela empresa de auditoria.",
    )
    diligence.refresh_from_db()
    assert diligence.status == ExternalAuditDiligenceStatus.CLOSED

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=coordinator,
            reference="RAI-DIL-2026",
            title="Relatório resultante da auditoria",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "relatorio-diligencia.pdf",
                b"%PDF-1.4\nrelatorio vinculado\n%%EOF",
                content_type="application/pdf",
            ),
        )
    assert report.engagement == engagement
    assert ExternalAuditEngagement.objects.get(pk=engagement.pk).reports.get() == report

    client.force_login(owner)
    detail = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert detail.status_code == 200
    assert "PROTOCOLO-DIL-001" in detail.content.decode()
    client.force_login(audit_user)
    assert (
        client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])).status_code
        == 403
    )


@pytest.mark.django_db
def test_evidence_signature_hash_private_sharing_and_approved_immutability(
    tmp_path, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Evidência",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    outsider = user_factory(role=Role.VIEWER)
    with pytest.raises(ValidationError, match="executor designado"):
        create_evidence(
            actor=outsider,
            program=program,
            assessment=assessment,
            title="Sem autorização",
            url="https://example.org/sem-autorizacao",
        )
    invalid = SimpleUploadedFile("malware.pdf", b"MZ executable", content_type="application/pdf")
    with pytest.raises(ValidationError, match="executáveis"):
        inspect_evidence_file(invalid)
    upload = SimpleUploadedFile("prova.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")
    with override_settings(MEDIA_ROOT=tmp_path):
        evidence = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Prova",
            upload=upload,
            erl_code="ERL-01",
        )
        assert evidence.file.name != "prova.pdf"
        assert len(evidence.sha256) == 64
        assert evidence.erl_code == "ERL-01"
        with pytest.raises(ValidationError, match="ERL"):
            create_evidence(
                actor=executor,
                program=program,
                assessment=assessment,
                title="ERL inválido",
                url="https://example.org/erl-invalido",
                erl_code="ERL-999",
            )
        prior = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Versão anterior",
            url="https://example.org/anterior",
        )
        successor = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Versão sucessora",
            url="https://example.org/sucessora",
            supersedes=prior,
        )
        evidence_ids = [prior.pk, successor.pk]
        with pytest.raises(ValidationError, match="sucessora"):
            delete_evidence(actor=executor, evidence=prior)
        delete_evidence(actor=executor, evidence=successor)
        delete_evidence(actor=executor, evidence=prior)
        assert not EvidenceArtifact.objects.filter(pk__in=evidence_ids).exists()
        descendant = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=program)
        del descendant
        unit_viewer = user_factory(role=Role.VIEWER, unit=unit)
        assert can_download_evidence(unit_viewer, evidence) is False
        evidence.shared_with_descendants = True
        evidence.save()
        assert can_download_evidence(unit_viewer, evidence) is True
        EvidenceArtifact.objects.filter(pk=evidence.pk).update(shared_with_descendants=False)
        assessment.result = ConformityResult.NOT_APPLICABLE
        assessment.actual_maturity = 0
        assessment.justification = "Fora do escopo"
        assessment.save()
        submit_assessment(assessment, executor)
        reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
        approve_assessment(assessment, reviewer)
        evidence.title = "Tentativa"
        with pytest.raises(ValidationError, match="imutáveis"):
            evidence.save()
        with pytest.raises(ValidationError, match="não podem ser excluídas"):
            evidence.delete()


@pytest.mark.django_db
def test_scheduler_does_not_duplicate_open_assessments(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, item = configured_baseline(program, release, control, executor, mode=ExecutionMode.CENTRAL)
    activate_baseline(baseline, executor)
    item.refresh_from_db()
    assert item.next_due == timezone.localdate()
    child_program = ComplianceProgram.objects.create(code="LOCAL", name="Unidade", unit=unit, parent=program)
    child_baseline, child_item = configured_baseline(
        child_program,
        release,
        control,
        executor,
        parent_revision=baseline,
        mode=ExecutionMode.CENTRAL,
    )
    activate_baseline(child_baseline, executor)
    first = schedule_compliance_work()
    second = schedule_compliance_work()
    assert first["created"] == 1
    assert second["created"] == 0
    assert item.assessments.exclude(state=AssessmentState.APPROVED).count() == 1
    assert child_item.assessments.count() == 0


@pytest.mark.django_db
def test_csv_report_uses_snapshot_and_evidence_manifest(tmp_path, catalog_factory, user_factory, monkeypatch):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Relatório",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Controle ainda não implementado"
    assessment.save()
    evidence = create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Registro externo",
        url="https://example.com/evidencia",
    )
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = assessment.findings.get()
    action = create_finding_action(
        finding=finding,
        actor=executor,
        title="Corrigir o controle",
        description="Executar a correção registrada no achado.",
        owner=executor,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    action_evidence = create_action_evidence(
        actor=executor,
        action=action,
        title="Comprovação da providência",
        url="https://example.com/evidencia-providencia",
    )
    report = ComplianceReport.objects.create(
        program=program,
        campaign=campaign,
        format=ReportFormat.CSV,
        requested_by=executor,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        generate_report(report)
        report.refresh_from_db()
        baseline.refresh_from_db()
        assert report.status == "READY"
        assert report.snapshot["baseline"]["snapshot_hash"] == baseline.snapshot_hash
        assert len(report.sha256) == 64
        csv_content = report.file.read().decode("utf-8-sig")
        assert "ACHADOS" in csv_content
        assert assessment.findings.get().title in csv_content
        assert "MANIFESTO" in csv_content
        assert evidence.sha256 in csv_content
        assert action_evidence.sha256 in csv_content
        assert {item["sha256"] for item in report.snapshot["evidence_manifest"]} == {
            evidence.sha256,
            action_evidence.sha256,
        }
        report.filename = "alterado.csv"
        with pytest.raises(ValidationError, match="imutáveis"):
            report.save()

        pdf = ComplianceReport.objects.create(
            program=program,
            campaign=campaign,
            format=ReportFormat.PDF,
            requested_by=executor,
        )
        rendered = {}

        class CapturingHTML:
            def __init__(self, *, string):
                rendered["html"] = string

            def write_pdf(self):
                return b"%PDF-test"

        monkeypatch.setattr(report_service, "HTML", CapturingHTML)
        pdf = generate_report(pdf)
        assert pdf.file.read().startswith(b"%PDF")
        assert "<td>Avaliação de controle</td>" in rendered["html"]

        failed = ComplianceReport.objects.create(
            program=program,
            campaign=campaign,
            format=ReportFormat.CSV,
            requested_by=executor,
        )
        monkeypatch.setattr(
            report_service,
            "_csv_content",
            lambda snapshot: (_ for _ in ()).throw(RuntimeError("falha controlada")),
        )
        with pytest.raises(RuntimeError, match="falha controlada"):
            generate_report(failed)
        failed.refresh_from_db()
        assert failed.status == "FAILED"
        assert failed.error == "falha controlada"


@pytest.mark.django_db
def test_navigation_and_api_are_authenticated_and_menu_precedes_risks(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)
    response = client.get(reverse("compliance:compliance-dashboard"))
    assert response.status_code == 200
    body = response.content.decode()
    assert body.index("Conformidade") < body.index("Riscos")
    assert body.count('class="table-responsive dashboard-summary-table"') == 2
    api_response = client.get("/api/v1/conformidade/catalogos/")
    assert api_response.status_code == 200


@pytest.mark.django_db
def test_api_enforces_unit_scope_assignment_access_and_viewer_read_only(
    client, catalog_factory, user_factory, unit, other_unit
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    unrelated = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    institutional_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent, _ = configured_baseline(institutional, release, control, institutional_manager)
    activate_baseline(parent, institutional_manager)
    local = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    other = ComplianceProgram.objects.create(
        code="OUTRA", name="Outra", unit=other_unit, parent=institutional
    )

    client.force_login(viewer)
    listed = client.get("/api/v1/conformidade/programas/")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["results"]} == {str(local.pk)}
    assert client.get(f"/api/v1/conformidade/programas/{other.pk}/").status_code == 404
    assert client.delete(f"/api/v1/conformidade/programas/{local.pk}/").status_code == 403

    client.force_login(unrelated)
    assert client.get("/api/v1/conformidade/catalogos/").status_code == 403

    baseline, _ = create_next_baseline(local, release, manager, parent_revision=parent)
    item = baseline.controls.get()
    item.execution_mode = ExecutionMode.LOCAL
    item.owner = unrelated
    item.save()
    activate_baseline(baseline, manager)
    campaign = start_campaign(
        program=local,
        name="Atribuição",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    client.force_login(unrelated)
    response = client.get("/api/v1/conformidade/avaliacoes/")
    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()["results"]] == [str(assessment.pk)]
