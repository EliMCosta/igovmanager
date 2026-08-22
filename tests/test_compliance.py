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
    EvidenceArtifact,
    ExceptionStatus,
    ExecutionMode,
    FindingStatus,
    ReferenceSourceKind,
    ReportFormat,
    RequirementClass,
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
from compliance.services.evidence import create_evidence, delete_evidence, inspect_evidence_file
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
    move_finding,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, BackgroundJob, JobStatus, Role, RoleAssignment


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
    auditor = user_factory(role=Role.AUDITOR)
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
        reviewer=auditor,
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
    approve_assessment(assessment, auditor)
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
    auditor = user_factory(role=Role.AUDITOR)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Teste",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=auditor,
    )
    assessment = campaign.assessments.get()
    assert assessment.snapshot["executor_id"] == str(executor.pk)
    assert assessment.snapshot["reviewer_id"] == str(auditor.pk)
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
    approve_assessment(assessment, auditor)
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
    auditor = user_factory(role=Role.AUDITOR)
    program = ComplianceProgram.objects.create(code="OWNER-ROLE", name="Alteração de papel")
    baseline, item = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Teste após alteração de papel",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=auditor,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NOT_APPLICABLE
    assessment.actual_maturity = 0
    assessment.justification = "O controle não se aplica neste ciclo."
    assessment.save()
    submit_assessment(assessment, executor)
    RoleAssignment.objects.filter(user=executor).delete()

    approve_assessment(assessment, auditor)

    assessment.refresh_from_db()
    item.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    assert item.next_due is not None
    assert item.next_due > timezone.localdate()


@pytest.mark.django_db
def test_finding_requires_independent_verification(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    verifier = user_factory(role=Role.AUDITOR)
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
    finding = assessment.finding
    finding.severity = "HIGH"
    finding.owner = executor
    finding.due_date = timezone.localdate() + timedelta(days=20)
    finding.remediation_plan = "Corrigir"
    finding.save()
    move_finding(finding, executor, FindingStatus.REMEDIATING)
    move_finding(finding, executor, FindingStatus.VERIFYING)
    with pytest.raises(ValidationError, match="independente"):
        move_finding(finding, executor, FindingStatus.CLOSED, notes="Eu mesmo verifiquei")
    move_finding(finding, verifier, FindingStatus.CLOSED, notes="Correção comprovada")
    finding.refresh_from_db()
    assert finding.status == FindingStatus.CLOSED
    assert finding.verified_by == verifier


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
        reviewer = user_factory(role=Role.AUDITOR)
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
    auditor = user_factory(role=Role.AUDITOR)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Relatório",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=auditor,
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
    approve_assessment(assessment, auditor)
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
        assert assessment.finding.title in csv_content
        assert "MANIFESTO" in csv_content
        assert evidence.sha256 in csv_content
        report.filename = "alterado.csv"
        with pytest.raises(ValidationError, match="imutáveis"):
            report.save()

        pdf = ComplianceReport.objects.create(
            program=program,
            campaign=campaign,
            format=ReportFormat.PDF,
            requested_by=executor,
        )
        pdf = generate_report(pdf)
        assert pdf.file.read().startswith(b"%PDF")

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
