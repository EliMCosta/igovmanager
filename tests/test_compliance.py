from __future__ import annotations

import csv
import io
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlCadence,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    DiligenceResponseStatus,
    EvidenceArtifact,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingResponseStatus,
    FindingStatus,
    ProgramStatus,
    ReferenceSourceKind,
    ReportFormat,
    RequirementClass,
    ResponsibilityKind,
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
    archive_program,
    baseline_readiness,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.reports import build_report_snapshot, generate_report
from compliance.services.workflow import (
    approve_assessment,
    cancel_campaign,
    decide_exception,
    inherited_result,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    Notification,
    Role,
    RoleAssignment,
)
from governance.models import (
    GovernanceRisk,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
    Service,
    ServiceType,
)
from governance.services.responsibilities import collect_open_responsibilities
from tests.planning_helpers import plan_execution


def _passive_pdf_bytes() -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    return output.getvalue()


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


@pytest.mark.django_db(transaction=True)
def test_concurrent_campaign_cancellation_prevents_assessment_approval(catalog_factory, user_factory):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent campaign transitions require PostgreSQL")
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-RACE", name="Cancelamento concorrente")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    campaign = start_campaign(
        program=program,
        name="Campanha concorrente",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.save()
    submit_assessment(assessment, executor)
    backend_pid = Queue()

    def approve_in_other_connection():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            try:
                approve_assessment(assessment, reviewer)
            except ValidationError:
                return "rejected"
            return "approved"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            cancel_campaign(campaign, executor, reason="Campanha cancelada durante a revisão")
            result = pool.submit(approve_in_other_connection)
            pid = backend_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            blocked = False
            while time.monotonic() < deadline and not result.done():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
                    blocked = cursor.fetchone()[0] > 0
                if blocked:
                    break
                time.sleep(0.01)
            assert blocked, "A aprovação deve aguardar a transação concorrente."
        assert result.result(timeout=10) == "rejected"
    campaign.refresh_from_db()
    assessment.refresh_from_db()
    assert campaign.status == CampaignStatus.CANCELLED
    assert campaign.completed_at is None
    assert assessment.state == AssessmentState.SUBMITTED
    assert not assessment.findings.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["program", "campaign"])
def test_compliance_closure_api_rejects_nontext_reasons(client, catalog_factory, user_factory, kind):
    from compliance.models import AssessmentCampaign

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REASON", name="Justificativa de encerramento")
    target = program
    url = f"/api/v1/conformidade/programas/{program.pk}/archive/"
    if kind == "campaign":
        release, control, _ = catalog_factory()
        baseline, _ = configured_baseline(program, release, control, manager)
        target = AssessmentCampaign.objects.create(
            program=program,
            baseline=baseline,
            name="Campanha",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=5),
            status=CampaignStatus.ACTIVE,
            created_by=manager,
        )
        url = f"/api/v1/conformidade/campanhas/{target.pk}/cancel/"
    initial_status = target.status
    client.force_login(manager)
    for value in (None, [], {}):
        assert client.post(url, {"reason": value}, content_type="application/json").status_code == 400
        target.refresh_from_db()
        assert target.status == initial_status
    assert client.post(url, {"reason": "Encerramento autorizado"}).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("destination", ["other_unit", "institutional"])
def test_program_api_cannot_move_draft_outside_management_scope(
    client, unit, other_unit, user_factory, destination
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    parent = ComplianceProgram.objects.create(code="PARENT", name="Institucional")
    program = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=parent)
    client.force_login(manager)
    changes = {"unit": str(other_unit.pk)} if destination == "other_unit" else {"unit": None, "parent": None}
    response = client.patch(
        f"/api/v1/conformidade/programas/{program.pk}/", changes, content_type="application/json"
    )
    assert response.status_code == 403
    program.refresh_from_db()
    assert program.unit == unit
    assert program.parent == parent


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("endpoint", "parameter"),
    [("dominios", "release"), ("controles", "release"), ("fontes", "release")],
)
def test_catalog_filters_reject_malformed_identifiers(client, user_factory, endpoint, parameter):
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.get(f"/api/v1/conformidade/{endpoint}/", {parameter: "invalid-uuid"})
    assert response.status_code == 400


@pytest.mark.django_db
def test_baseline_adoption_rejects_invalid_identifier_without_creating_revision(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ADOPT", name="Adotar catálogo")
    client.force_login(manager)
    response = client.post(f"/api/v1/conformidade/programas/{program.pk}/adotar/", {"release": "invalid"})
    assert response.status_code == 400
    assert not program.baselines.exists()


@pytest.mark.django_db
def test_compliance_api_campaign_review_recovery_and_report_job(client, catalog_factory, user_factory):
    from compliance.jobs import report_generate

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="API-JOURNEY", name="Ciclo completo")
    baseline, item = configured_baseline(program, release, control, manager)
    client.force_login(manager)
    base = "/api/v1/conformidade/"
    plan_execution(baseline=baseline)
    assert client.post(base + f"baselines/{baseline.pk}/ativar/").status_code == 200
    response = client.post(
        base + "campanhas/",
        {
            "program": str(program.pk),
            "name": "Campanha via API",
            "starts_on": str(timezone.localdate()),
            "due_date": str(timezone.localdate() + timedelta(days=30)),
            "controls": [str(item.pk)],
            "reviewer": reviewer.pk,
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    campaign = program.campaigns.get(pk=response.json()["id"])
    assessment = campaign.assessments.get()
    url = base + f"avaliacoes/{assessment.pk}/"
    assert client.post(url + "submeter/").status_code == 400
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    response = client.patch(
        url,
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": 3,
            "justification": "Controle implementado",
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    assert client.post(url + "submeter/").status_code == 400
    evidence = client.post(
        base + "evidencias/",
        {
            "assessment": str(assessment.pk),
            "title": "Registro de execução",
            "url": "https://evidence.example/record",
        },
    )
    assert evidence.status_code == 201
    assert client.post(url + "submeter/").status_code == 200
    assert (
        client.patch(
            url, {"justification": "Alteração indevida"}, content_type="application/json"
        ).status_code
        == 403
    )
    client.force_login(reviewer)
    assert client.post(url + "devolver/", {"notes": ""}).status_code == 400
    assert client.post(url + "devolver/", {"notes": "Detalhar a execução"}).status_code == 200
    client.force_login(manager)
    assert (
        client.patch(
            url, {"justification": "Execução detalhada"}, content_type="application/json"
        ).status_code
        == 200
    )
    assert client.post(url + "submeter/").status_code == 200
    client.force_login(reviewer)
    assert client.post(url + "aprovar/", {"notes": "Evidência conferida"}).status_code == 200
    assert client.post(url + "aprovar/", {"notes": "Duplicada"}).status_code == 400
    campaign.refresh_from_db()
    assert campaign.status == CampaignStatus.COMPLETED
    report = client.post(base + "relatorios/", {"program": str(program.pk), "format": ReportFormat.PDF})
    assert report.status_code == 201
    result = report_generate({"report_id": report.json()["id"]})
    assert result["sha256"]
    download = client.get(base + f"relatorios/{report.json()['id']}/download/")
    assert download.status_code == 200
    assert b"".join(download.streaming_content).startswith(b"%PDF")


@pytest.mark.django_db
def test_readiness_campaign_cancellation_and_program_archival_complete_the_cycle(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CICLO", name="Programa de ciclo completo")
    baseline, _ = configured_baseline(program, release, control, manager)

    plan_execution(baseline=baseline)
    readiness = baseline_readiness(baseline)
    assert readiness
    assert all(item["ready"] for item in readiness)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    campaign = start_campaign(
        program=program,
        name="Campanha a cancelar",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=manager,
        reviewer=reviewer,
    )
    assert campaign.status == CampaignStatus.ACTIVE

    with pytest.raises(ValidationError, match="campanhas ativas"):
        archive_program(program, manager, reason="Encerramento do programa.")
    with pytest.raises(ValidationError, match="motivo"):
        cancel_campaign(campaign, manager, reason="")
    cancel_campaign(
        campaign,
        manager,
        reason="Campanha substituída por novo calendário institucional.",
    )
    campaign.refresh_from_db()
    assert campaign.status == CampaignStatus.CANCELLED
    assert campaign.cancelled_by == manager
    assert campaign.cancelled_at is not None

    with pytest.raises(ValidationError, match="motivo"):
        archive_program(program, manager, reason="")
    archive_program(program, manager, reason="Programa sucedido por nova política.")
    program.refresh_from_db()
    assert program.status == ProgramStatus.ARCHIVED
    assert program.archived_by == manager
    assert program.archived_at is not None
    with pytest.raises(ValidationError, match="arquivados"):
        create_next_baseline(program, release, manager)
    with pytest.raises(ValidationError, match="arquivados"):
        start_campaign(
            program=program,
            name="Campanha indevida",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=30),
            actor=manager,
        )

    events = AuditEvent.objects.filter(
        object_id__in=[str(campaign.pk), str(program.pk)]
    ).values_list("action", flat=True)
    assert set(events) >= {
        "COMPLIANCE_CAMPAIGN_CANCELLED",
        "COMPLIANCE_PROGRAM_ARCHIVED",
    }


@pytest.mark.django_db
def test_cancelled_campaign_freezes_test_runs_and_evidence(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-FREEZE", name="Histórico cancelado")
    baseline, item = configured_baseline(program, release, control, manager)
    ControlTest.objects.create(
        program_control=item,
        name="Teste de desenho",
        objective="Validar o desenho do controle.",
        procedure="Inspecionar a configuração.",
        expected_result="Configuração adequada.",
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    campaign = start_campaign(
        program=program,
        name="Campanha com histórico",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
        controls=[item],
    )
    assessment = campaign.assessments.get()
    test_run = assessment.test_runs.get()
    evidence = create_evidence(
        actor=manager,
        program=program,
        assessment=assessment,
        title="Evidência preservada",
        url="https://example.org/evidencia-preservada",
    )
    cancel_campaign(campaign, manager, reason="Execução encerrada sem conclusão.")

    test_run.notes = "Tentativa de alteração posterior"
    with pytest.raises(ValidationError, match="campanha encerrada"):
        test_run.save()
    with pytest.raises(ValidationError, match="não está em execução"):
        create_evidence(
            actor=manager,
            program=program,
            assessment=assessment,
            title="Nova evidência",
            url="https://example.org/nova-evidencia",
        )
    evidence.title = "Tentativa de alteração"
    with pytest.raises(ValidationError, match="campanha encerrada"):
        evidence.save()
    with pytest.raises(ValidationError, match="campanha encerrada"):
        delete_evidence(actor=manager, evidence=evidence)

    client.force_login(manager)
    response = client.patch(
        f"/api/v1/conformidade/execucoes-testes/{test_run.pk}/",
        {"notes": "Tentativa pela API"},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["detail"] == ["A campanha não está em execução."]
    evidence.refresh_from_db()
    test_run.refresh_from_db()
    assert evidence.title == "Evidência preservada"
    assert test_run.notes == ""


@pytest.mark.django_db
def test_scheduler_does_not_create_work_for_an_archived_program(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ARCH-SCHED", name="Programa arquivado")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    archive_program(program, manager, reason="Programa substituído.")

    result = schedule_compliance_work()

    assert result["created"] == 0
    assert item.assessments.count() == 0
    assert program.campaigns.count() == 0


@pytest.mark.django_db
def test_scheduler_replaces_cancelled_work_without_overdue_alerts(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-SCHED", name="Campanha cancelada")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    yesterday = timezone.localdate() - timedelta(days=1)
    cancelled = start_campaign(
        program=program,
        name="Recorrência cancelada",
        starts_on=yesterday,
        due_date=yesterday,
        actor=manager,
        controls=[item],
    )
    cancelled_assessment = cancelled.assessments.get()
    cancel_campaign(cancelled, manager, reason="Execução substituída.")

    result = schedule_compliance_work()

    assert result["created"] == 1
    assert item.assessments.count() == 2
    assert program.campaigns.filter(status=CampaignStatus.ACTIVE).count() == 1
    assert not Notification.objects.filter(
        dedup_key=f"compliance-overdue:{cancelled_assessment.pk}:{timezone.localdate().isoformat()}"
    ).exists()


@pytest.mark.django_db
def test_scheduler_does_not_recreate_a_same_day_cancelled_recurrence(
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-TODAY", name="Recorrência do dia")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)

    first = schedule_compliance_work()
    campaign = program.campaigns.get(status=CampaignStatus.ACTIVE)
    cancel_campaign(campaign, manager, reason="Recorrência cancelada para o ciclo atual.")
    second = schedule_compliance_work()

    assert first["created"] == 1
    assert second["created"] == 0
    assert program.campaigns.count() == 1
    assert not program.campaigns.filter(status=CampaignStatus.ACTIVE).exists()
    assert item.assessments.count() == 1


@pytest.mark.django_db
def test_readiness_validates_all_rasci_assignees_and_link_scope(
    catalog_factory, user_factory, unit, other_unit
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supporting = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    program = ComplianceProgram.objects.create(
        code="READY-SCOPE",
        name="Prontidão completa",
        unit=unit,
    )
    baseline, item = configured_baseline(program, release, control, manager)
    ControlResponsibility.objects.create(
        program_control=item,
        user=supporting,
        responsibility=ResponsibilityKind.SUPPORTIVE,
    )
    supporting.is_active = False
    supporting.save(update_fields=["is_active"])
    foreign_service = Service.objects.create(
        name="Serviço de outra unidade",
        service_type=ServiceType.TECHNICAL,
        description="Fora do escopo do programa.",
        unit=other_unit,
    )
    item.services.add(foreign_service)

    readiness = {entry["label"]: entry for entry in baseline_readiness(baseline)}

    assert readiness["Matriz RASCI válida"]["ready"] is False
    assert readiness["Vínculos no escopo"]["ready"] is False


@pytest.mark.django_db
def test_internal_program_list_is_paginated_in_groups_of_thirty(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    ComplianceProgram.objects.bulk_create(
        [
            ComplianceProgram(code=f"PAG-{index:02d}", name=f"Programa {index:02d}")
            for index in range(31)
        ]
    )
    client.force_login(manager)

    first = client.get(reverse("compliance:program-list"))
    second = client.get(reverse("compliance:program-list"), {"page": 2})

    assert first.status_code == 200
    assert first.context["page"].paginator.per_page == 30
    assert len(first.context["programs"]) == 30
    assert len(second.context["programs"]) == 1


@pytest.mark.django_db
def test_campaign_api_requires_explicit_controls_from_the_active_baseline(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="API-CAMP", name="Campanha pela API")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    client.force_login(manager)
    payload = {
        "program": str(program.pk),
        "name": "Campanha explícita",
        "starts_on": timezone.localdate().isoformat(),
        "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
    }

    missing = client.post(
        "/api/v1/conformidade/campanhas/",
        payload,
        content_type="application/json",
    )
    valid = client.post(
        "/api/v1/conformidade/campanhas/",
        {**payload, "controls": [str(item.pk)]},
        content_type="application/json",
    )

    assert missing.status_code == 400
    assert "controls" in missing.json()["error"]["detail"]
    assert valid.status_code == 201
    assert AssessmentState.DRAFT in {
        assessment.state for assessment in program.campaigns.get(pk=valid.json()["id"]).assessments.all()
    }


@pytest.mark.django_db
def test_campaign_rejects_mixed_local_and_central_control_selection(
    client, catalog_factory, user_factory, unit
):
    release, local_control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    central_control = SCFControl.objects.create(
        release=release,
        domain=local_control.domain,
        code="GOV-02",
        source_domain_name="Governance",
        title="Controle central",
        description="Executado institucionalmente.",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="O controle central foi executado?",
        weight=5,
        maturity_criteria={str(level): f"Nível {level}" for level in range(6)},
        content_hash="f" * 64,
    )
    program = ComplianceProgram.objects.create(
        code="API-LOCAL",
        name="Campanha de unidade",
        unit=unit,
    )
    baseline, local_item = configured_baseline(program, release, local_control, manager)
    BaselineDirectControl.objects.create(
        baseline=baseline,
        control=central_control,
        rationale="Controle central para teste.",
    )
    rebuild_baseline_controls(baseline)
    central_item = baseline.controls.get(control=central_control)
    central_item.owner = manager
    central_item.target_maturity = 3
    central_item.cadence = ControlCadence.ANNUAL
    central_item.execution_mode = ExecutionMode.CENTRAL
    central_item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    campaign_args = {
        "program": program,
        "name": "Seleção mista",
        "starts_on": timezone.localdate(),
        "due_date": timezone.localdate() + timedelta(days=30),
        "actor": manager,
        "controls": [local_item, central_item],
    }

    with pytest.raises(ValidationError, match="disponíveis para execução"):
        start_campaign(**campaign_args)

    client.force_login(manager)
    response = client.post(
        "/api/v1/conformidade/campanhas/",
        {
            "program": str(program.pk),
            "name": campaign_args["name"],
            "starts_on": campaign_args["starts_on"].isoformat(),
            "due_date": campaign_args["due_date"].isoformat(),
            "controls": [str(local_item.pk), str(central_item.pk)],
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    assert "controls" in response.json()["error"]["detail"]
    assert program.campaigns.count() == 0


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
    plan_execution(baseline=baseline)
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
def test_explicit_unit_adoption_and_central_result_inheritance(
    client, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent_baseline, parent_item = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    plan_execution(baseline=parent_baseline)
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
    plan_execution(baseline=child_baseline)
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
    client.force_login(unit_manager)
    response = client.get(
        reverse("compliance:effective-control-list"),
        {"result": ConformityResult.CONFORMS},
    )
    assert response.status_code == 200
    assert response.context["total"] == 1
    row = response.context["page"].object_list[0]
    assert row["program_control"] == child_item
    assert row["assessment"] == assessment
    assert row["inherited_assessment"] is True
    assert response.context["posture"]["coverage"] == 100


@pytest.mark.django_db
def test_exception_requires_another_global_manager_and_expiration_notifies(
    client, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent, _ = configured_baseline(institutional, release, control, global_manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, global_manager)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_manager, role=Role.GOVERNANCE_MANAGER, unit=None)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    baseline, _ = create_next_baseline(child, release, unit_manager, parent_revision=parent)
    item = baseline.controls.get()
    item.owner = unit_manager
    item.save()
    plan_execution(baseline=baseline)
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
    client.force_login(unit_manager)
    exception_response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "exception"},
    )
    assert exception_response.status_code == 200
    assert exception_response.context["total"] == 1
    assert exception_response.context["page"].object_list[0]["exception"].pk == exception.pk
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
    plan_execution(baseline=baseline)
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
def test_compliance_lists_expose_creation_at_the_required_context(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    ready_program = ComplianceProgram.objects.create(code="READY", name="Programa preparado")
    baseline, _ = configured_baseline(ready_program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    unready_program = ComplianceProgram.objects.create(code="SETUP", name="Programa sem baseline")
    archived_program = ComplianceProgram.objects.create(code="ARCH", name="Programa arquivado")
    archived_baseline, _ = configured_baseline(archived_program, release, control, manager)
    plan_execution(baseline=archived_baseline)
    activate_baseline(archived_baseline, manager)
    archive_program(archived_program, manager, reason="Programa substituído.")
    client.force_login(manager)

    program_page = client.get(reverse("compliance:program-list")).content.decode()
    assert "crie o programa, configure e ative uma revisão" in program_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in program_page
    assert reverse("compliance:baseline-create", args=[unready_program.pk]) in program_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in program_page
    assert reverse("compliance:baseline-create", args=[archived_program.pk]) not in program_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in program_page

    campaign_page = client.get(reverse("compliance:campaign-list")).content.decode()
    assert "Nova campanha" in campaign_page
    assert "gera automaticamente uma avaliação" in campaign_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in campaign_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in campaign_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in campaign_page

    campaign_form_page = client.get(
        reverse("compliance:campaign-create", args=[ready_program.pk])
    ).content.decode()
    assert 'data-multiple="true"' in campaign_form_page

    assessment_page = client.get(reverse("compliance:assessment-list")).content.decode()
    assert "As avaliações não são criadas individualmente" in assessment_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in assessment_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in assessment_page

    campaign = start_campaign(
        program=ready_program,
        name="Campanha navegável",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    evidence_page = client.get(reverse("compliance:evidence-list")).content.decode()
    assert "Adicionar evidência" in evidence_page
    assert "Este é o inventário de evidências" in evidence_page
    assert reverse("compliance:assessment-detail", args=[assessment.pk]) in evidence_page

    exports_page = client.get(reverse("compliance:report-list")).content.decode()
    assert "Nova exportação" in exports_page
    assert reverse("compliance:report-request", args=[ready_program.pk]) in exports_page
    assert reverse("compliance:report-request", args=[unready_program.pk]) not in exports_page


@pytest.mark.django_db
def test_program_form_cancel_returns_creation_to_list_and_edit_to_detail(
    client, user_factory
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(
        code="CANCEL-CONTEXT",
        name="Programa com retorno determinístico",
    )
    client.force_login(manager)

    creation = client.get(reverse("compliance:program-create"))
    edition = client.get(reverse("compliance:program-edit", args=[program.pk]))

    assert creation.context["cancel_url"] == reverse("compliance:program-list")
    assert edition.context["cancel_url"] == reverse(
        "compliance:program-detail", args=[program.pk]
    )


@pytest.mark.django_db
def test_external_audit_lists_expose_the_next_allowed_creation_step(
    tmp_path,
    client,
    user_factory,
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXT-NAV", name="Auditoria navegável")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-NAV-01",
        title="Auditoria independente",
        audit_firm="Auditoria Externa Ltda.",
        scope="Controles institucionais.",
        starts_on=timezone.localdate(),
    )
    client.force_login(second_line)

    engagements_page = client.get(
        reverse("compliance:external-audit-engagement-list")
    ).content.decode()
    assert "Nova auditoria externa" in engagements_page
    assert reverse(
        "compliance:external-audit-engagement-create",
        args=[program.pk],
    ) in engagements_page

    reports_page = client.get(reverse("compliance:external-report-list")).content.decode()
    assert "Registrar relatório" in reports_page
    assert reverse("compliance:external-report-create", args=[engagement.pk]) in reports_page

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="REL-NAV-01",
            title="Relatório independente",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "relatorio-navegacao.pdf",
                _passive_pdf_bytes(),
                content_type="application/pdf",
            ),
        )
        external_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-NAV-01",
            title="Constatação da auditoria",
            description="Achado externo usado para validar o agrupamento da lista.",
        )
        findings_response = client.get(reverse("compliance:finding-list"))
        findings_page = findings_response.content.decode()
    assert "Registrar achado externo" in findings_page
    assert findings_page.index("Achados internos") < findings_page.index("Achados externos")
    assert findings_response.context["internal_findings"].paginator.count == 0
    assert list(findings_response.context["external_findings"]) == [external_finding]
    assert reverse("compliance:external-finding-create", args=[report.pk]) in findings_page

    engagement.status = ExternalAuditEngagementStatus.CLOSED
    engagement.save(update_fields=["status", "updated_at"])
    reports_page = client.get(reverse("compliance:external-report-list")).content.decode()
    findings_page = client.get(reverse("compliance:finding-list")).content.decode()
    assert reverse("compliance:external-report-create", args=[engagement.pk]) not in reports_page
    assert reverse("compliance:external-finding-create", args=[report.pk]) not in findings_page

    engagement.status = ExternalAuditEngagementStatus.REPORT_RECEIVED
    engagement.save(update_fields=["status", "updated_at"])
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)
    engagements_page = client.get(
        reverse("compliance:external-audit-engagement-list")
    ).content.decode()
    reports_page = client.get(reverse("compliance:external-report-list")).content.decode()
    findings_page = client.get(reverse("compliance:finding-list")).content.decode()
    assert "Nova auditoria externa" not in engagements_page
    assert "Registrar relatório" not in reports_page
    assert "Registrar achado externo" not in findings_page


@pytest.mark.django_db
def test_external_audit_manager_can_open_creation_without_program_review_capability(
    client,
    user_factory,
):
    role = AccessRole.objects.create(
        code="EXTERNAL_AUDIT_MANAGER",
        name="Gestor de auditorias externas",
    )
    role.capabilities.add(
        Capability.objects.get(pk=CapabilityCode.COMPLIANCE_VIEW),
        Capability.objects.get(pk=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE),
    )
    manager = user_factory(role=None)
    RoleAssignment.objects.create(user=manager, role=role, unit=None)
    program = ComplianceProgram.objects.create(
        code="EXT-CAPABILITY",
        name="Auditoria por capacidade",
    )
    client.force_login(manager)

    response = client.get(
        reverse("compliance:external-audit-engagement-create", args=[program.pk])
    )

    assert response.status_code == 200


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
    plan_execution(baseline=baseline)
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
    plan_execution(baseline=baseline)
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
    findings_response = client.get(reverse("compliance:finding-list"))
    assert list(findings_response.context["internal_findings"]) == [finding]
    assert findings_response.context["external_findings"].paginator.count == 0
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
        _passive_pdf_bytes(),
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
            for item in collect_open_responsibilities(owner, raw_domain="conformidade")["tasks"]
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
                _passive_pdf_bytes(),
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
                    _passive_pdf_bytes(),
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
    # Independent auditors hold the assurance-read capability: read-only access.
    assert reverse("compliance:compliance-dashboard") in management_response.content.decode()
    assert client.get(reverse("compliance:compliance-dashboard")).status_code == 200
    assert client.get("/api/v1/conformidade/relatorios-auditoria/").status_code == 200
    engagement_attempt = client.post(
        "/api/v1/conformidade/auditorias-externas/",
        {
            "program": str(program.pk),
            "reference": "AUD-API-AUDITOR",
            "title": "Tentativa indevida",
            "audit_firm": "Auditoria Contratada Ltda.",
            "scope": "Escopo contratado.",
            "starts_on": timezone.localdate().isoformat(),
        },
    )
    assert engagement_attempt.status_code == 403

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
                    _passive_pdf_bytes(),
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
        assert (
            client.get(
                reverse("compliance:external-report-download", args=[report_id])
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/conformidade/relatorios-auditoria/{report_id}/download/"
            ).status_code
            == 403
        )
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
        for item in collect_open_responsibilities(owner)["tasks"]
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
                _passive_pdf_bytes(),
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
    # Assurance-read grants visibility of the diligence, never write access.
    assert (
        client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])).status_code
        == 200
    )
    assert (
        client.post(
            reverse("compliance:external-audit-diligence-response-submit", args=[diligence.pk])
        ).status_code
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
    plan_execution(baseline=baseline)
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
    upload = SimpleUploadedFile("prova.pdf", _passive_pdf_bytes(), content_type="application/pdf")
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
    plan_execution(baseline=baseline)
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
    plan_execution(baseline=child_baseline)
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
    plan_execution(baseline=baseline)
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
        rows = list(csv.reader(io.StringIO(csv_content), delimiter=";"))
        assert rows[0] == [
            "Programa",
            "Versão SCF",
            "Baseline",
            "Campanha",
            "Controle",
            "Título",
            "Classificação",
            "Execução",
            "Resultado",
            "Maturidade atual",
            "Maturidade alvo",
            "Executor",
            "Aprovador",
            "Aprovado em",
            "Justificativa",
        ]
        assert rows[1][0] == program.name
        assert rows[1][4] == control.code
        assert rows[1][8] == assessment.get_result_display()
        assert rows[1][14] == assessment.justification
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
def test_compliance_dashboard_drilldowns_and_unified_followups_use_the_same_records(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(code="TRACE", name="Programa rastreável")
    baseline, program_control = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)

    cancelled_campaign = start_campaign(
        program=program,
        name="Campanha cancelada",
        starts_on=today - timedelta(days=10),
        due_date=today + timedelta(days=1),
        actor=owner,
        reviewer=reviewer,
    )
    cancelled_assessment = cancelled_campaign.assessments.get()
    cancelled_campaign.assessments.update(due_date=today - timedelta(days=4))
    cancel_campaign(cancelled_campaign, owner, reason="Substituída por uma campanha vigente.")
    active_campaign = start_campaign(
        program=program,
        name="Campanha vigente",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        reviewer=reviewer,
    )
    assert active_campaign.assessments.count() == 1

    internal_finding = ComplianceFinding.objects.create(
        program=program,
        assessment=cancelled_assessment,
        title="Achado interno",
        description="Falha identificada na avaliação.",
        owner=owner,
        remediation_due_date=today - timedelta(days=2),
    )
    FindingAction.objects.create(
        finding=internal_finding,
        title="Providência interna",
        description="Corrigir o controle.",
        owner=owner,
        due_date=today - timedelta(days=2),
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-TRACE",
        title="Auditoria rastreável",
        audit_firm="Auditoria Externa",
        scope="Controles do programa.",
        starts_on=today - timedelta(days=10),
        status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-TRACE",
        title="Relatório rastreável",
        issuer=engagement.audit_firm,
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today - timedelta(days=1),
        file="compliance/external-audit-reports/trace.pdf",
        original_name="trace.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=reviewer,
    )
    external_finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="AE-01",
        title="Achado externo",
        description="Falha apontada pela auditoria.",
        owner=owner,
        response_due_date=today - timedelta(days=1),
        remediation_due_date=today + timedelta(days=5),
    )
    FindingAction.objects.create(
        finding=external_finding,
        title="Providência externa",
        description="Responder ao relatório.",
        owner=owner,
        due_date=today + timedelta(days=2),
    )
    ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-TRACE",
        title="Diligência rastreável",
        request_text="Apresentar evidências.",
        received_on=today - timedelta(days=5),
        response_due_date=today - timedelta(days=3),
        owner=owner,
    )

    client.force_login(owner)
    dashboard_response = client.get(reverse("compliance:compliance-dashboard"))
    assert dashboard_response.status_code == 200
    assert dashboard_response.context["overdue_count"] == 0
    assert dashboard_response.context["open_findings"] == 2
    assert dashboard_response.context["open_diligences"] == 1
    assert dashboard_response.context["open_tracking_count"] == 3
    assert dashboard_response.context["late_responses"] == 1
    assert dashboard_response.context["late_remediations"] == 1
    assert dashboard_response.context["late_diligences"] == 1
    assert [
        item.source_snapshot["type_label"]
        for item in dashboard_response.context["my_followups"]
    ] == [
        "Diligência externa",
        "Providência interna",
        "Providência externa",
    ]
    body = dashboard_response.content.decode()
    assert "2 / 1" not in body
    assert "3 <span class=\"metric-value-unit\">itens em aberto</span>" in body
    for index in range(6):
        FindingAction.objects.create(
            finding=external_finding,
            title=f"Providência adicional {index}",
            description="Complementar a resposta.",
            owner=owner,
            due_date=today + timedelta(days=3 + index % 3),
        )
    limited_dashboard = client.get(reverse("compliance:compliance-dashboard"))
    assert len(limited_dashboard.context["my_followups"]) == 8
    assert (
        limited_dashboard.context["my_followups"][0].source_snapshot["type_label"]
        == "Diligência externa"
    )

    effective_response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "no-test"},
    )
    assert effective_response.status_code == 200
    assert effective_response.context["total"] == 1
    assert effective_response.context["page"].object_list[0]["program_control"] == program_control
    invalid_response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "desconhecido"},
    )
    assert invalid_response.context["issue"] == ""
    assert invalid_response.context["total"] == 1

    assert client.get(
        reverse("compliance:assessment-list"), {"focus": "overdue"}
    ).context["total"] == 0
    for deadline in ["response-overdue", "remediation-overdue", "diligence-overdue"]:
        response = client.get(reverse("compliance:tracking-list"), {"deadline": deadline})
        assert response.status_code == 200
        assert response.context["total"] == 1
    default_tracking = client.get(reverse("compliance:tracking-list"))
    assert default_tracking.context["total"] == 3

    task_response = client.get(
        reverse("management:task-list"),
        {"domain": "conformidade"},
    )
    assert task_response.status_code == 200
    assert {
        item.title.split(" · ", 1)[0]
        for item in task_response.context["page"].object_list
    } == {"Achado", "Avaliação", "Diligência", "Providência"}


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
    plan_execution(baseline=parent)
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
    plan_execution(baseline=baseline)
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


@pytest.mark.django_db
def test_report_download_is_audited_for_web_and_api(tmp_path, client, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DOWN", name="Downloads auditados")
    report = ComplianceReport(
        program=program,
        format=ReportFormat.CSV,
        requested_by=manager,
        status="READY",
        filename="relatorio-down.csv",
        sha256="a" * 64,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report.file.save("relatorio-down.csv", ContentFile(b"programa;baseline"), save=True)

        client.force_login(manager)
        web_response = client.get(reverse("compliance:report-download", args=[report.pk]))
        assert web_response.status_code == 200
        api_response = client.get(f"/api/v1/conformidade/relatorios/{report.pk}/download/")
        assert api_response.status_code == 200

    assert set(
        AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(report.pk))
        .values_list("source", flat=True)
    ) == {"WEB", "API"}


@pytest.mark.django_db
def test_direct_control_uses_search_picker_and_preserves_singular_post_field(catalog_factory, user_factory):
    from django.template.loader import render_to_string

    from compliance.forms import DirectControlForm

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="PICKER", name="Programa")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    form = DirectControlForm(
        data={"control": str(control.pk), "rationale": "Justificativa"}, baseline=baseline
    )
    assert form.is_valid(), form.errors
    body = render_to_string("management/_form_field.html", {"form": form, "field": form["control"]})
    assert "data-control-picker" in body
    assert 'data-multiple="false"' in body
    assert f'name="control" value="{control.pk}"' in body
    assert "<select" not in body
