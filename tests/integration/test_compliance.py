from __future__ import annotations

import csv
import io
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    CLOSED_ACTION_STATUSES,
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
    ControlAssessment,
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
    FindingDeadlineKind,
    FindingDisposition,
    FindingResponseStatus,
    ProgramStatus,
    ReferenceSourceKind,
    ReportFormat,
    RequirementClass,
    ResponsibilityKind,
    RiskDisposition,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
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
    cancel_finding_action,
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    reassign_finding,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.programs import (
    activate_baseline,
    apply_baseline_defaults,
    archive_program,
    baseline_readiness,
    create_next_baseline,
    rebuild_baseline_controls,
    schedule_baseline_controls,
)
from compliance.services.reports import build_report_snapshot, generate_report
from compliance.services.workflow import (
    RECURRENCE_DUE_DAYS,
    add_assessment_test,
    approve_assessment,
    cancel_campaign,
    decide_exception,
    inherited_result,
    reassign_assessment_reviewer,
    request_exception,
    revoke_exception,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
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
from tests.support.client import institutional_url, without_analysis, without_analysis_html
from tests.support.compliance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import complete_control_test as complete_control_test
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import synthetic_scf_csv as synthetic_scf_csv
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import approve_test as approve_test
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = _fixture_catalog_factory


@pytest.mark.postgres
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
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha concorrente",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Deficiência registrada para testar a deliberação concorrente."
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
    url = f"/api/v1/management/compliance/programs/{program.pk}/archive/"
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
        url = f"/api/v1/management/compliance/campaigns/{target.pk}/cancel/"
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
        f"/api/v1/management/compliance/programs/{program.pk}/", changes, content_type="application/json"
    )
    assert response.status_code == 403
    program.refresh_from_db()
    assert program.unit == unit
    assert program.parent == parent


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("endpoint", "parameter"),
    [("domains", "release"), ("controls", "release"), ("sources", "release")],
)
def test_catalog_filters_reject_malformed_identifiers(client, user_factory, endpoint, parameter):
    client.force_login(user_factory(role=Role.VIEWER))
    response = client.get(f"/api/v1/management/compliance/{endpoint}/", {parameter: "invalid-uuid"})
    assert response.status_code == 400


@pytest.mark.django_db
def test_baseline_adoption_rejects_invalid_identifier_without_creating_revision(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ADOPT", name="Adotar catálogo")
    client.force_login(manager)
    response = client.post(
        f"/api/v1/management/compliance/programs/{program.pk}/adopt/", {"release": "invalid"}
    )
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
    base = "/api/v1/management/compliance/"
    plan_execution(baseline=baseline)
    assert client.post(base + f"baselines/{baseline.pk}/activate/").status_code == 200
    prepare_procedures(program)
    response = client.post(
        base + "campaigns/",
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
    complete_control_test(assessment, manager)
    url = base + f"assessments/{assessment.pk}/"
    assert client.post(url + "submit/").status_code == 400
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
    assert client.post(url + "submit/").status_code == 400
    evidence = client.post(
        base + "evidence/",
        {
            "assessment": str(assessment.pk),
            "title": "Registro de execução",
            "url": "https://evidence.example/record",
        },
    )
    assert evidence.status_code == 201
    assert client.post(url + "submit/").status_code == 200
    assert (
        client.patch(
            url, {"justification": "Alteração indevida"}, content_type="application/json"
        ).status_code
        == 403
    )
    client.force_login(reviewer)
    assert client.post(url + "return/", {"notes": ""}).status_code == 400
    assert client.post(url + "return/", {"notes": "Detalhar a execução"}).status_code == 200
    client.force_login(manager)
    assert (
        client.patch(
            url, {"justification": "Execução detalhada"}, content_type="application/json"
        ).status_code
        == 200
    )
    assert client.post(url + "submit/").status_code == 200
    client.force_login(reviewer)
    assert client.post(url + "approve/", {"notes": "Evidência conferida"}).status_code == 200
    assert client.post(url + "approve/", {"notes": "Duplicada"}).status_code == 400
    campaign.refresh_from_db()
    assert campaign.status == CampaignStatus.COMPLETED
    report = client.post(base + "reports/", {"program": str(program.pk), "format": ReportFormat.PDF})
    assert report.status_code == 201
    result = report_generate({"report_id": report.json()["id"]})
    assert result["sha256"]
    download = client.get(base + f"reports/{report.json()['id']}/download/")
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
    prepare_procedures(program)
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
        prepare_procedures(program)
        start_campaign(
            program=program,
            name="Campanha indevida",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=30),
            actor=manager,
        )

    events = AuditEvent.objects.filter(object_id__in=[str(campaign.pk), str(program.pk)]).values_list(
        "action", flat=True
    )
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
    prepare_procedures(program)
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
        f"/api/v1/management/compliance/test-executions/{test_run.pk}/",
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
def test_scheduler_does_not_create_work_for_an_archived_program(catalog_factory, user_factory):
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
def test_scheduler_replaces_cancelled_work_without_overdue_alerts(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CANCEL-SCHED", name="Campanha cancelada")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())
    yesterday = timezone.localdate() - timedelta(days=1)
    prepare_procedures(program)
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
        dedup_key__startswith=f"compliance-overdue:{cancelled_assessment.pk}:"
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
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())

    prepare_procedures(program)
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
        [ComplianceProgram(code=f"PAG-{index:02d}", name=f"Programa {index:02d}") for index in range(31)]
    )
    client.force_login(manager)

    first = client.get(institutional_url(reverse("compliance:program-list")))
    second = client.get(
        reverse("compliance:program-list"),
        {**{"page": 2}, "scope_content": "institutional", "scope_unit": "all"},
    )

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
    prepare_procedures(program)
    client.force_login(manager)
    payload = {
        "program": str(program.pk),
        "name": "Campanha explícita",
        "starts_on": timezone.localdate().isoformat(),
        "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
    }

    missing = client.post(
        "/api/v1/management/compliance/campaigns/",
        payload,
        content_type="application/json",
    )
    valid = client.post(
        "/api/v1/management/compliance/campaigns/",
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
        "/api/v1/management/compliance/campaigns/",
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
def test_campaign_scope_by_filter_selects_all_matching_baseline_controls(
    client, catalog_factory, user_factory
):
    release, control, source = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="SCOPE", name="Escopo por filtro")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    client.force_login(manager)

    response = client.post(
        reverse("compliance:campaign-create", args=[program.pk]),
        {
            "name": "Campanha por domínio",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "reviewer": "",
            "domains": [str(control.domain_id)],
        },
    )
    assert response.status_code == 302
    campaign = program.campaigns.get()
    assert list(campaign.assessments.values_list("program_control_id", flat=True)) == [item.pk]

    response = client.post(
        reverse("compliance:campaign-create", args=[program.pk]),
        {
            "name": "Campanha sem escopo",
            "starts_on": timezone.localdate().isoformat(),
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "reviewer": "",
        },
    )
    assert response.status_code == 200
    assert "controls" in response.context["form"].errors
    assert program.campaigns.count() == 1

    search_response = client.get(
        reverse("compliance:program-control-search", args=[program.pk]),
        {"domains": [str(control.domain_id)]},
    )
    assert search_response.status_code == 200
    assert search_response.context["total"] == 1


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


@pytest.mark.external
def test_provided_scf_2026_2_has_expected_totals():
    source = ARTIFACTS / "fixtures/scf-2026-2.csv"
    if not source.exists():
        pytest.fail("The external SCF CSV fixture is required for this selected test.")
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
    assert without_analysis(response.url) == reverse("management:scf-import-detail", args=[batch.pk])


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
    assert without_analysis(response.url) == reverse("management:scf-import-detail", args=[batch.pk])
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
def test_effective_control_list_flags_and_filters_controls_due_for_retest(
    client, catalog_factory, user_factory
):
    from compliance.permissions import scoped_programs
    from compliance.services.dashboard import compliance_posture

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="RETEST", name="Reteste")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, manager)
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.save()
    create_evidence(
        actor=manager,
        program=program,
        assessment=assessment,
        title="Evidência",
        url="https://example.org/evidencia",
    )
    submit_assessment(assessment, manager)
    approve_assessment(assessment, reviewer)

    posture = compliance_posture(scoped_programs(manager))
    assert posture["evaluated_count"] == 1
    assert posture["retest_due_count"] == 0

    item.refresh_from_db()
    item.next_due = timezone.localdate() - timedelta(days=1)
    item.save(update_fields=["next_due"])

    posture = compliance_posture(scoped_programs(manager))
    assert posture["evaluated_count"] == 0
    assert posture["retest_due_count"] == 1
    assert posture["rows"][0]["retest_due"] is True
    assert posture["rows"][0]["assessment"].pk == assessment.pk

    client.force_login(manager)
    response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "retest-due", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.status_code == 200
    assert response.context["total"] == 1
    assert response.context["page"].object_list[0]["program_control"] == item
    assert response.context["posture"]["retest_due_count"] == 1

    unfiltered = client.get(
        reverse("compliance:effective-control-list"),
        {"scope_content": "institutional", "scope_unit": "all"},
    )
    assert unfiltered.context["total"] == 1
    assert unfiltered.context["posture"]["evaluated_count"] == 0


@pytest.mark.django_db
def test_reviewer_queue_focus_campaign_filter_and_approve_and_open_next(
    client, catalog_factory, user_factory
):
    from compliance.services.dashboard import build_compliance_dashboard

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)

    def make_submitted_assessment(code):
        release, control, _ = catalog_factory(control_code=code)
        program = ComplianceProgram.objects.create(code=f"QUEUE-{code}", name=f"Fila {code}")
        baseline, _item = configured_baseline(program, release, control, manager)
        plan_execution(baseline=baseline)
        activate_baseline(baseline, manager)
        prepare_procedures(program)
        campaign = start_campaign(
            program=program,
            name=f"Campanha {code}",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=10),
            actor=manager,
            reviewer=reviewer,
        )
        assessment = campaign.assessments.get()
        complete_control_test(assessment, manager)
        assessment.result = ConformityResult.CONFORMS
        assessment.actual_maturity = 3
        assessment.save()
        create_evidence(
            actor=manager,
            program=program,
            assessment=assessment,
            title="Evidência",
            url="https://example.org/evidencia",
        )
        submit_assessment(assessment, manager)
        return campaign, assessment

    campaign_a, assessment_a = make_submitted_assessment("QA-01")
    campaign_b, assessment_b = make_submitted_assessment("QB-01")

    dashboard = build_compliance_dashboard(reviewer)
    assert dashboard["review_queue_count"] == 2

    client.force_login(reviewer)
    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "review", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.status_code == 200
    assert {a.pk for a in response.context["page"].object_list} == {assessment_a.pk, assessment_b.pk}

    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "mine", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.context["total"] == 0

    client.force_login(manager)
    response = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "mine", "scope_content": "institutional", "scope_unit": "all"},
    )
    assert {a.pk for a in response.context["page"].object_list} == {assessment_a.pk, assessment_b.pk}

    response = client.get(
        reverse("compliance:assessment-list"),
        {"campaign": str(campaign_a.pk), "scope_content": "institutional", "scope_unit": "all"},
    )
    assert response.context["total"] == 1
    assert response.context["page"].object_list[0].pk == assessment_a.pk

    client.force_login(reviewer)
    response = client.post(
        reverse("compliance:assessment-review", args=[assessment_a.pk, "approve"]),
        {"notes": "", "next": "1"},
    )
    assert response.status_code == 302
    assert response.url.split("?")[0] == reverse("compliance:assessment-detail", args=[assessment_b.pk])

    response = client.post(
        reverse("compliance:assessment-review", args=[assessment_b.pk, "approve"]),
        {"notes": "", "next": "1"},
    )
    assert response.status_code == 302
    redirect_path, _, redirect_query = response.url.partition("?")
    assert redirect_path == reverse("compliance:assessment-list")
    assert "focus=review" in redirect_query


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
                "only_unset": False,
                "domains": [],
            }

        def is_valid(self):
            BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
            return True

    monkeypatch.setattr("compliance.views.BaselineDefaultsForm", RacingDefaultsForm)
    client.force_login(original_owner)

    response = client.post(reverse("compliance:baseline-defaults", args=[baseline.pk]), {"confirm": "1"})

    assert response.status_code == 403
    item.refresh_from_db()
    assert item.owner_id == original_owner.pk
    assert item.target_maturity == 3
    assert item.execution_mode == ExecutionMode.LOCAL


@pytest.mark.django_db
def test_apply_baseline_defaults_only_unset_and_domain_scope_and_accountable_reassignment(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    other_domain = SCFDomain.objects.create(release=release, code="RSK", name="Riscos", sort_order=2)
    other_control = SCFControl.objects.create(
        release=release,
        domain=other_domain,
        code="RSK-01",
        source_domain_name="Risk",
        title="Risco",
        description="Descrição",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="Está implementado?",
        weight=5,
        content_hash="f" * 64,
    )
    owner_a = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner_b = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-SCOPE", name="Defaults scope")
    baseline, configured_item = configured_baseline(program, release, control, owner_a)
    BaselineDirectControl.objects.create(baseline=baseline, control=other_control, rationale="DSR")
    rebuild_baseline_controls(baseline)
    unset_item = baseline.controls.get(control=other_control)
    assert unset_item.owner_id is None

    changed = apply_baseline_defaults(
        baseline,
        owner_a,
        owner=owner_b,
        target_maturity=4,
        execution_mode=ExecutionMode.LOCAL,
        cadence=None,
        only_unset=True,
        domain_ids=[other_domain.pk],
    )

    assert changed == 1
    configured_item.refresh_from_db()
    unset_item.refresh_from_db()
    # Already-set control, outside the domain scope, untouched.
    assert configured_item.owner_id == owner_a.pk
    assert configured_item.target_maturity == 3
    assert (
        configured_item.responsibilities.get(responsibility=ResponsibilityKind.ACCOUNTABLE).user_id
        == owner_a.pk
    )
    # Unset control inside the domain scope received the defaults, including a
    # freshly created Accountable assignment (owner was actually applied here).
    assert unset_item.owner_id == owner_b.pk
    assert unset_item.target_maturity == 4
    assert (
        unset_item.responsibilities.get(responsibility=ResponsibilityKind.ACCOUNTABLE).user_id == owner_b.pk
    )


@pytest.mark.django_db
def test_apply_baseline_defaults_skips_execution_mode_on_inherited_central_controls_and_reassigns_accountable(
    catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST-DEFAULTS", name="Institucional")
    parent_baseline, _ = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    prepare_procedures(institutional)

    unit_program = ComplianceProgram.objects.create(code="UNIT-DEFAULTS", name="Unidade", unit=unit)
    unit_baseline = BaselineRevision.objects.create(
        program=unit_program,
        release=release,
        parent_revision=parent_baseline,
        revision=1,
        created_by=executor,
    )
    rebuild_baseline_controls(unit_baseline)
    inherited_item = unit_baseline.controls.get(control=control)
    assert inherited_item.inherited is True
    assert inherited_item.execution_mode == ExecutionMode.CENTRAL
    original_owner_id = inherited_item.owner_id

    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    changed = apply_baseline_defaults(
        unit_baseline,
        executor,
        owner=new_owner,
        target_maturity=4,
        execution_mode=ExecutionMode.LOCAL,
        cadence=None,
        only_unset=False,
        domain_ids=None,
    )

    assert changed == 1
    inherited_item.refresh_from_db()
    # execution_mode is left alone: it stays inherited from the CENTRAL parent.
    assert inherited_item.execution_mode == ExecutionMode.CENTRAL
    assert inherited_item.target_maturity == 4
    assert inherited_item.owner_id == new_owner.pk
    assert original_owner_id != new_owner.pk
    accountable = inherited_item.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE)
    assert accountable.count() == 1
    assert accountable.get().user_id == new_owner.pk


@pytest.mark.django_db
@pytest.mark.parametrize("referrer", ["detail", "", "https://untrusted.example/"])
@pytest.mark.locale("en")
def test_baseline_add_validation_error_returns_to_readable_page(
    client, catalog_factory, user_factory, referrer
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="VALIDATION-RETURN", name="Validation return")
    baseline, item = configured_baseline(program, release, control, owner)
    values = {
        field.attname: getattr(control, field.attname)
        for field in control._meta.concrete_fields
        if field.name not in {"id", "created_at", "updated_at"}
    }
    values.update(code="GOV-02", content_hash="f" * 64)
    second_control = SCFControl.objects.create(**values)
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    client.force_login(manager)
    expected = (
        reverse("compliance:baseline-detail", args=[baseline.pk]) + "?q=GOV"
        if referrer == "detail"
        else reverse("management:index")
    )
    response = client.post(
        reverse("compliance:baseline-add-direct", args=[baseline.pk]),
        {"control": str(second_control.pk), "rationale": "Additional control"},
        HTTP_REFERER=expected if referrer == "detail" else referrer,
        follow=True,
    )
    assert response.status_code == 200
    assert without_analysis(response.redirect_chain[0][0]) == expected
    assert b"The operational manager shall be active." in response.content
    assert not baseline.direct_controls.filter(control=second_control).exists()
    assert baseline.controls.get().pk == item.pk


@pytest.mark.django_db
def test_baseline_defaults_view_requires_confirmation_before_applying(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-CONFIRM", name="Defaults confirm")
    baseline, item = configured_baseline(program, release, control, owner)
    client.force_login(owner)

    payload = {
        "owner": str(new_owner.pk),
        "target_maturity": "4",
        "execution_mode": ExecutionMode.LOCAL,
        "cadence": "",
    }
    response = client.post(reverse("compliance:baseline-defaults", args=[baseline.pk]), payload)
    assert response.status_code == 200
    from django.utils.translation import ngettext

    expected_preview = ngettext(
        "This will change %(count)s control.", "This will change %(count)s controls.", 1
    ) % {"count": 1}
    assert expected_preview in response.content.decode()
    item.refresh_from_db()
    assert item.owner_id == owner.pk  # preview only: nothing applied yet

    response = client.post(
        reverse("compliance:baseline-defaults", args=[baseline.pk]), {**payload, "confirm": "1"}
    )
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.owner_id == new_owner.pk
    assert item.target_maturity == 4


@pytest.mark.django_db
def test_explicit_unit_adoption_and_central_result_inheritance(client, catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent_baseline, parent_item = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    plan_execution(baseline=parent_baseline)
    activate_baseline(parent_baseline, executor)
    prepare_procedures(institutional)
    campaign = start_campaign(
        program=institutional,
        name="Central",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    test = ControlTest.objects.create(
        program_control=parent_item,
        name="Teste institucional",
        objective="Uniformizar a verificação",
        procedure="Revisar a política",
        expected_result="Política aprovada",
    )
    approve_test(test)
    assessment.test_runs.update(result="PASS")
    run = add_assessment_test(assessment, executor, test.pk)
    run.result = "PASS"
    run.save()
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

    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Unidade", unit=unit, parent=institutional)
    child_baseline, warnings = create_next_baseline(
        child, release, unit_manager, parent_revision=parent_baseline
    )
    assert warnings == []
    child_item = child_baseline.controls.get()
    assert child_item.inherited and child_item.execution_mode == ExecutionMode.CENTRAL
    assert child_item.tests.filter(name="Teste institucional").exists()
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
    schedule_baseline_controls(parent, global_manager, first_due=timezone.localdate())
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_manager, role=Role.GOVERNANCE_MANAGER, unit=None)
    RoleAssignment.objects.create(user=unit_manager, role=Role.COMPLIANCE_MANAGER, unit=None)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    baseline, _ = create_next_baseline(child, release, unit_manager, parent_revision=parent)
    item = baseline.controls.get()
    item.owner = unit_manager
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, unit_manager)
    schedule_baseline_controls(baseline, unit_manager, first_due=timezone.localdate())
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
    another = user_factory(role=Role.COMPLIANCE_MANAGER)
    decide_exception(exception, another, approve=True)
    client.force_login(unit_manager)
    exception_response = client.get(
        reverse("compliance:effective-control-list"),
        {"issue": "exception"},
    )
    assert exception_response.status_code == 200
    assert exception_response.context["total"] == 1
    assert exception_response.context["page"].object_list[0]["exception"].pk == exception.pk
    prepare_procedures(child)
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
def test_schedule_compliance_work_sends_pre_expiry_exception_reminders(catalog_factory, user_factory, unit):
    # Exceptions only apply to inherited (unit-adopted) controls, so reuse the
    # institutional-parent + unit-child setup already used for exception tests.
    item, owner = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    requester = user_factory(role=Role.COMPLIANCE_MANAGER)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER)
    exception = ControlException(
        program_control=item,
        justification="Aguardando substituição do fornecedor",
        compensating_controls="Monitoramento manual",
        valid_until=timezone.localdate() + timedelta(days=3),
        requested_by=requester,
        status=ExceptionStatus.APPROVED,
        decided_by=decider,
        decided_at=timezone.now(),
    )
    exception.full_clean()
    exception.save()

    schedule_compliance_work()
    assert owner.notifications.filter(dedup_key__startswith="compliance-exception-expiring").count() == 1
    assert requester.notifications.filter(dedup_key__startswith="compliance-exception-expiring").count() == 1

    # Same day, same valid_until: re-running must not duplicate the reminder.
    schedule_compliance_work()
    assert owner.notifications.filter(dedup_key__startswith="compliance-exception-expiring").count() == 1

    # Two days later valid_until is 1 day out -- still in {7,3,1,0}, so a second,
    # distinct reminder fires (dedup key includes valid_until).
    ControlException.objects.filter(pk=exception.pk).update(
        valid_until=timezone.localdate() + timedelta(days=1)
    )
    schedule_compliance_work()
    assert owner.notifications.filter(dedup_key__startswith="compliance-exception-expiring").count() == 2

    # 2 days out is not in {7,3,1,0}: no further reminder.
    ControlException.objects.filter(pk=exception.pk).update(
        valid_until=timezone.localdate() + timedelta(days=2)
    )
    schedule_compliance_work()
    assert owner.notifications.filter(dedup_key__startswith="compliance-exception-expiring").count() == 2


def _institutional_and_child_exception_setup(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST-C3", name="Institucional C3")
    parent, _ = configured_baseline(institutional, release, control, global_manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, global_manager)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(
        code="LOCAL-C3", name="Local C3", unit=unit, parent=institutional
    )
    baseline, _ = create_next_baseline(child, release, unit_manager, parent_revision=parent)
    item = baseline.controls.get()
    item.owner = unit_manager
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, unit_manager)
    return item, unit_manager


@pytest.mark.django_db
def test_request_exception_notifies_global_deciders_and_supports_withdrawal(
    catalog_factory, user_factory, unit
):
    from work.models import TERMINAL_TASK_STATUSES, Task

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)

    exception = request_exception(
        item,
        unit_manager,
        justification="Impossibilidade temporária",
        compensating_controls="Revisão manual",
        valid_until=timezone.localdate() + timedelta(days=1),
    )

    assert decider.notifications.filter(
        dedup_key=f"compliance-exception-requested:{exception.pk}:{decider.pk}"
    ).exists()
    task = Task.objects.get(source_key=f"compliance.controlexception:{exception.pk}:grc-pending")
    assert task.assignee_id is None
    assert task.required_capability_id
    assert task.status not in TERMINAL_TASK_STATUSES
    from work.models import TaskPoolPolicy
    from work.permissions import can_view_task
    from work.services import claim_task, return_task_to_pool

    assert not can_view_task(decider, task)
    TaskPoolPolicy.objects.create(
        required_capability_id=task.required_capability_id, self_claim_enabled=True, configured_by=decider
    )
    assert can_view_task(decider, task)
    task = claim_task(actor=decider, task=task)
    assert task.assignee_id == decider.pk
    task = return_task_to_pool(actor=decider, task=task, justification="Sem disponibilidade.")
    assert task.assignee_id is None

    with pytest.raises(ValidationError, match="solicitante"):
        revoke_exception(exception, decider, reason="Não posso retirar por outra pessoa.")

    revoke_exception(exception, unit_manager, reason="Controle deixou de se aplicar.")

    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REVOKED
    task.refresh_from_db()
    assert task.status in TERMINAL_TASK_STATUSES
    assert decider.notifications.filter(
        dedup_key=f"compliance-exception:{exception.pk}:REVOKED:{decider.pk}"
    ).exists()


@pytest.mark.django_db
def test_decider_can_revoke_an_approved_exception_and_notifies_the_requester(
    catalog_factory, user_factory, unit
):
    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    other_decider = user_factory(role=Role.COMPLIANCE_MANAGER)

    exception = request_exception(
        item,
        unit_manager,
        justification="Impossibilidade temporária",
        compensating_controls="Revisão manual",
        valid_until=timezone.localdate() + timedelta(days=1),
    )
    decide_exception(exception, decider, approve=True)
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.APPROVED

    with pytest.raises(ValidationError):
        revoke_exception(exception, unit_manager, reason="Não sou decisor.")

    revoke_exception(exception, other_decider, reason="Risco mudou de patamar.")

    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REVOKED
    assert unit_manager.notifications.filter(
        dedup_key=f"compliance-exception:{exception.pk}:REVOKED"
    ).exists()


@pytest.mark.django_db
def test_exception_api_decision_check_is_global_not_unit_scoped(catalog_factory, user_factory, unit, client):
    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    exception = ControlException(
        program_control=item,
        justification="Impossibilidade temporária",
        compensating_controls="Revisão manual",
        valid_until=timezone.localdate() + timedelta(days=1),
        requested_by=unit_manager,
    )
    exception.full_clean()
    exception.save()

    # Scoped only to the program's own unit: the service always decides exceptions globally,
    # so the API must reject this reviewer instead of letting it through to a 400.
    local_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    client.force_login(local_reviewer)
    response = client.post(f"/api/v1/management/compliance/exceptions/{exception.pk}/approve/", {})
    assert response.status_code == 403
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REQUESTED

    global_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(global_reviewer)
    response = client.post(f"/api/v1/management/compliance/exceptions/{exception.pk}/approve/", {})
    assert response.status_code == 200
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.APPROVED


@pytest.mark.django_db
def test_recurring_assessment_is_due_in_thirty_days(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C4-RECUR", name="Recorrência C4")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    schedule_baseline_controls(baseline, manager, first_due=timezone.localdate())
    prepare_procedures(program)

    result = schedule_compliance_work()

    assert result["created"] == 1
    campaign = program.campaigns.get(status=CampaignStatus.ACTIVE)
    assessment = item.assessments.get()
    expected_due_date = timezone.localdate() + timedelta(days=RECURRENCE_DUE_DAYS)
    assert campaign.starts_on == timezone.localdate()
    assert campaign.due_date == expected_due_date
    assert assessment.due_date == expected_due_date


@pytest.mark.django_db
def test_overdue_finding_action_alert_fires_once_per_milestone_on_repeated_runs(
    catalog_factory, user_factory, monkeypatch
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C7-MILE", name="Marco de atraso")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Controle ausente"
    assessment.save()
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    action = create_finding_action(
        finding=finding,
        actor=second_line,
        title="Corrigir controle",
        description="Reimplantar o controle ausente.",
        owner=finding.owner,
        due_date=timezone.localdate() - timedelta(days=10),
    )

    prefix = f"compliance-finding-action:{action.pk}:overdue:"

    def milestones():
        keys = Notification.objects.filter(dedup_key__startswith=prefix).values_list("dedup_key", flat=True)
        return sorted(key.rsplit(":", 1)[1] for key in keys)

    today = timezone.localdate()
    schedule_compliance_work()
    assert milestones() == ["7"]

    # A later run within the same milestone sends nothing new.
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=5))
    schedule_compliance_work()
    assert milestones() == ["7"]

    # Crossing into the next milestone fires a new, distinct alert.
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=21))
    schedule_compliance_work()
    assert milestones() == ["30", "7"]

    # An extended due date that lapses again re-alerts at milestones already reached before.
    FindingAction.objects.filter(pk=action.pk).update(due_date=today + timedelta(days=25))
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=33))
    schedule_compliance_work()
    assert milestones() == ["30", "7", "7"]


@pytest.mark.django_db
def test_archived_program_excludes_overdue_actions_from_alerts_and_responsibilities(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C7-ARCH", name="Programa arquivado com achados")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Controle ausente"
    assessment.save()
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    action = create_finding_action(
        finding=finding,
        actor=second_line,
        title="Corrigir controle",
        description="Reimplantar o controle ausente.",
        owner=finding.owner,
        due_date=timezone.localdate() - timedelta(days=10),
    )
    archive_program(program, executor, reason="Programa substituído.")

    schedule_compliance_work()

    assert not Notification.objects.filter(
        dedup_key__startswith=f"compliance-finding-action:{action.pk}:"
    ).exists()
    assert not any(
        item["url"] == reverse("compliance:finding-detail", args=[finding.pk])
        for item in collect_open_responsibilities(finding.owner, raw_domain="conformidade")["tasks"]
    )


@pytest.mark.django_db
def test_assessment_requires_evidence_blocks_self_approval_and_opens_finding(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institucional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Teste",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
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
    assert finding.assessment_id == assessment.pk
    assert ComplianceFinding.objects.filter(assessment=assessment).count() == 1
    with pytest.raises(ValidationError, match="imutáveis"):
        assessment.save()


@pytest.mark.django_db
def test_approved_finding_pending_task_reflects_applied_remediation_due_date(catalog_factory, user_factory):
    from work.models import Task

    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST2", name="Institucional 2")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Teste",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.PARTIAL
    assessment.actual_maturity = 2
    assessment.justification = "Evidência incompleta"
    assessment.save()
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Registro",
        url="https://example.org/evidencia",
    )
    submit_assessment(assessment, executor)
    remediation_due_date = timezone.localdate() + timedelta(days=30)

    approve_assessment(
        assessment,
        second_line,
        finding_details={"remediation_due_date": remediation_due_date},
    )

    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.remediation_due_date == remediation_due_date
    disposition = FindingDisposition.objects.get(finding=finding)
    task = Task.objects.get(source_key=f"compliance.findingdisposition:{disposition.pk}:grc-pending")
    # create_pending() now runs after finding_details are applied, so the pending
    # task's due date carries the remediation date instead of the pre-update None.
    assert task.due_date == remediation_due_date


def _submitted_assessment(catalog_factory, user_factory, code):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code=code, name=f"Programa {code}")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Controle ausente"
    assessment.save()
    submit_assessment(assessment, executor)
    return assessment, executor, reviewer


@pytest.mark.django_db
def test_assessment_executor_task_and_late_alert_stop_on_submission(
    catalog_factory, user_factory, monkeypatch
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    other_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C5-EXEC", name="Tarefa do executor e do revisor")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    schedule_baseline_controls(baseline, executor, first_due=timezone.localdate())
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campanha",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    assessment_url = reverse("compliance:assessment-detail", args=[assessment.pk])
    today = timezone.localdate()
    ControlAssessment.objects.filter(pk=assessment.pk).update(due_date=today - timedelta(days=10))
    assessment.refresh_from_db()

    def has_task(user):
        return any(
            item["url"] == assessment_url
            for item in collect_open_responsibilities(user, raw_domain="conformidade")["tasks"]
        )

    # DRAFT: only the executor has a task, and the overdue assessment alerts them.
    assert has_task(executor)
    assert not has_task(reviewer)
    assert not has_task(other_reviewer)
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=executor, dedup_key__startswith=f"compliance-overdue:{assessment.pk}:"
    ).exists()

    # No reviewer was designated: submitting gives the eligible pool a task, not a
    # specific person — and drops the executor's task and its overdue alert.
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Controle ausente"
    assessment.save()
    submit_assessment(assessment, executor)

    assert not has_task(executor)
    assert has_task(reviewer)
    assert has_task(other_reviewer)
    # Crossing into a new overdue milestone (30) would fire a fresh alert if the
    # executor still had the late-alert loop applied to them while SUBMITTED.
    alerts_before = Notification.objects.filter(
        dedup_key__startswith=f"compliance-overdue:{assessment.pk}:"
    ).count()
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=25))
    schedule_compliance_work()
    assert (
        Notification.objects.filter(dedup_key__startswith=f"compliance-overdue:{assessment.pk}:").count()
        == alerts_before
    )

    # Once a reviewer is designated, only they hold the task — not the whole pool.
    reassign_assessment_reviewer(assessment, executor, reviewer, reason="Revisor designado")
    assert has_task(reviewer)
    assert not has_task(other_reviewer)


@pytest.mark.django_db
def test_reassigning_submitted_assessment_reviewer_enforces_separation(catalog_factory, user_factory):
    from work.models import TERMINAL_TASK_STATUSES, Task

    assessment, executor, reviewer = _submitted_assessment(catalog_factory, user_factory, "REATRIB-AV")
    replacement = user_factory(role=Role.COMPLIANCE_MANAGER)
    # Review-eligible now, so only the campaign-wide separation of duties can refuse the executor.
    executor.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)

    with pytest.raises(ValidationError, match="não pode reatribuir"):
        reassign_assessment_reviewer(assessment, user_factory(role=Role.VIEWER), replacement, reason="Férias")
    with pytest.raises(ValidationError, match="não pode ser executor de um controle da campanha"):
        reassign_assessment_reviewer(assessment, reviewer, executor, reason="Férias")
    reassign_assessment_reviewer(assessment, reviewer, replacement, reason="Férias")

    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.reviewer == replacement
    # The executor's own task (held while the assessment was still with them) is a
    # separate, now-terminal row; only the live reviewer task is looked up here.
    task = Task.objects.exclude(status__in=TERMINAL_TASK_STATUSES).get(
        source_type="compliance", source_object_id=str(assessment.pk)
    )
    assert task.assignee == replacement and not task.is_terminal


@pytest.mark.django_db
def test_reassigned_finding_moves_its_pending_disposition_task(catalog_factory, user_factory):
    from work.models import Task

    assessment, _executor, reviewer = _submitted_assessment(catalog_factory, user_factory, "REATRIB-ACH")
    approve_assessment(assessment, reviewer)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    disposition = FindingDisposition.objects.get(finding=finding)
    task = Task.objects.get(source_key=f"compliance.findingdisposition:{disposition.pk}:grc-pending")
    assert task.assignee == finding.owner
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER)

    reassign_finding(finding, reviewer, replacement, reason="Troca de responsável")

    task.refresh_from_db()
    assert task.assignee == replacement and not task.is_terminal


@pytest.mark.django_db
def test_edited_finding_owner_moves_its_pending_disposition_task(catalog_factory, user_factory, client):
    from work.models import Task

    assessment, _executor, reviewer = _submitted_assessment(catalog_factory, user_factory, "EDITA-ACH")
    approve_assessment(assessment, reviewer)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    disposition = FindingDisposition.objects.get(finding=finding)
    task = Task.objects.get(source_key=f"compliance.findingdisposition:{disposition.pk}:grc-pending")
    form_owner, api_owner = (user_factory(role=Role.GOVERNANCE_MANAGER) for _ in range(2))
    client.force_login(reviewer)

    response = client.post(
        reverse("compliance:finding-edit", args=[finding.pk]),
        {"severity": finding.severity, "owner": str(form_owner.pk)},
    )
    assert response.status_code == 302
    task.refresh_from_db()
    assert task.assignee == form_owner

    response = client.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {"owner": str(api_owner.pk)},
        content_type="application/json",
    )
    assert response.status_code == 200
    task.refresh_from_db()
    assert task.assignee == api_owner and not task.is_terminal


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_assessment_submission_and_project_creation_use_consistent_locks(catalog_factory, user_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection, connections

    from core.management.commands.verify_audit import verify_chain
    from tests.support.work import grant_work_management
    from work.services import create_project

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory locks required")
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    grant_work_management(executor)
    program = ComplianceProgram.objects.create(code="LOCKS", name="Concurrent assessment")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="Concurrent submission",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.PARTIAL
    assessment.actual_maturity = 2
    assessment.justification = "Verified evidence"
    assessment.save()
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Record",
        url="https://example.org/evidence",
    )
    barrier = Barrier(2)

    def write(submit):
        close_old_connections()
        checked = False

        def check_lock_order(execute, sql, params, many, context):
            nonlocal checked
            if not checked and "pg_advisory_xact_lock" in sql and params == [734_821_047]:
                checked = True
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                        "AND locktype = 'advisory' AND classid = 0 AND objid = %s AND granted)",
                        [734_821_057],
                    )
                    assert cursor.fetchone()[0], "Audit lock acquired before task graph lock"
            return execute(sql, params, many, context)

        try:
            barrier.wait(timeout=15)
            with connection.execute_wrapper(check_lock_order):
                if submit:
                    submit_assessment(assessment, executor)
                else:
                    create_project(
                        actor=executor,
                        manager=executor,
                        code="CONCURRENT-ASSESSMENT",
                        title="Concurrent project",
                        description="Lock-order regression",
                        planned_start=today,
                        planned_end=today + timedelta(days=5),
                    )
            assert checked
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, submit) for submit in (True, False)]
        for future in futures:
            future.result(timeout=30)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert verify_chain()["status"] == "ok"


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
    unready_program = ComplianceProgram.objects.create(code="SETUP", name="Programa sem linha de base")
    archived_program = ComplianceProgram.objects.create(code="ARCH", name="Programa arquivado")
    archived_baseline, _ = configured_baseline(archived_program, release, control, manager)
    plan_execution(baseline=archived_baseline)
    activate_baseline(archived_baseline, manager)
    archive_program(archived_program, manager, reason="Programa substituído.")
    client.force_login(manager)

    program_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:program-list"))).content.decode()
    )
    assert "crie o programa, configure e ative uma revisão" in program_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in program_page
    assert reverse("compliance:baseline-create", args=[unready_program.pk]) in program_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in program_page
    assert reverse("compliance:baseline-create", args=[archived_program.pk]) not in program_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in program_page

    campaign_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:campaign-list"))).content.decode()
    )
    assert "Nova campanha" in campaign_page
    assert "gera automaticamente uma avaliação" in campaign_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in campaign_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in campaign_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in campaign_page

    campaign_form_page = without_analysis_html(
        client.get(
            institutional_url(reverse("compliance:campaign-create", args=[ready_program.pk]))
        ).content.decode()
    )
    assert 'data-multiple="true"' in campaign_form_page

    assessment_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:assessment-list"))).content.decode()
    )
    assert "As avaliações não são criadas individualmente" in assessment_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in assessment_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in assessment_page

    prepare_procedures(ready_program)
    campaign = start_campaign(
        program=ready_program,
        name="Campanha navegável",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    evidence_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:evidence-list"))).content.decode()
    )
    assert "Adicionar evidência" in evidence_page
    assert "Este é o inventário de evidências" in evidence_page
    assert reverse("compliance:assessment-detail", args=[assessment.pk]) in evidence_page

    exports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:report-list"))).content.decode()
    )
    assert "Nova exportação" in exports_page
    assert reverse("compliance:report-request", args=[ready_program.pk]) in exports_page
    assert reverse("compliance:report-request", args=[unready_program.pk]) not in exports_page

    request_url = reverse("compliance:report-request", args=[ready_program.pk])
    report_form = client.get(institutional_url(request_url))
    assert report_form.status_code == 200
    assert report_form.context["cancel_url"] == reverse("compliance:report-list")
    assert report_form.context["management_navigation"]["item"] == "exports"
    assert report_form.context["management_navigation"]["local_item"] == "compliance-reports"
    submitted = client.post(request_url, {"format": ReportFormat.CSV, "campaign": campaign.pk})
    assert submitted.status_code == 302
    assert without_analysis(submitted.url) == reverse("compliance:report-list")
    assert ComplianceReport.objects.filter(
        program=ready_program, campaign=campaign, requested_by=manager
    ).exists()


@pytest.mark.django_db
def test_program_form_cancel_returns_creation_to_list_and_edit_to_detail(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(
        code="CANCEL-CONTEXT",
        name="Programa com retorno determinístico",
    )
    client.force_login(manager)

    creation = client.get(reverse("compliance:program-create"))
    edition = client.get(reverse("compliance:program-edit", args=[program.pk]))

    assert creation.context["cancel_url"] == reverse("compliance:program-list")
    assert edition.context["cancel_url"] == reverse("compliance:program-detail", args=[program.pk])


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

    engagements_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-audit-engagement-list"))).content.decode()
    )
    assert "Nova auditoria externa" in engagements_page
    assert (
        reverse(
            "compliance:external-audit-engagement-create",
            args=[program.pk],
        )
        in engagements_page
    )

    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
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
        findings_response = client.get(institutional_url(reverse("compliance:finding-list")))
        findings_page = without_analysis_html(findings_response.content.decode())
    assert "Registrar achado externo" in findings_page
    assert findings_page.index("Achados internos") < findings_page.index("Achados externos")
    assert findings_response.context["internal_findings"].paginator.count == 0
    assert list(findings_response.context["external_findings"]) == [external_finding]
    assert reverse("compliance:external-finding-create", args=[report.pk]) in findings_page

    engagement.status = ExternalAuditEngagementStatus.CLOSED
    engagement.save(update_fields=["status", "updated_at"])
    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
    findings_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:finding-list"))).content.decode()
    )
    assert reverse("compliance:external-report-create", args=[engagement.pk]) not in reports_page
    assert reverse("compliance:external-finding-create", args=[report.pk]) not in findings_page

    engagement.status = ExternalAuditEngagementStatus.REPORT_RECEIVED
    engagement.save(update_fields=["status", "updated_at"])
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)
    engagements_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-audit-engagement-list"))).content.decode()
    )
    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
    findings_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:finding-list"))).content.decode()
    )
    assert "Nova auditoria externa" not in engagements_page
    assert "Registrar relatório" not in reports_page
    assert "Registrar achado externo" not in findings_page


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_finding_list_internal_origin_heading_is_translated(client, user_factory):
    # The internal findings table used to pass a hard-coded Portuguese
    # origin_heading="Controle" regardless of the active UI language.
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(manager)

    findings_page = without_analysis_html(client.get(reverse("compliance:finding-list")).content.decode())

    assert "<th>Control</th>" in findings_page
    assert "Controle" not in findings_page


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
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.external-audits.read",
                "compliance.external-audits.create",
            }
        )
    )
    manager = user_factory(role=None)
    RoleAssignment.objects.create(user=manager, role=role, unit=None)
    program = ComplianceProgram.objects.create(
        code="EXT-CAPABILITY",
        name="Auditoria por capacidade",
    )
    client.force_login(manager)

    response = client.get(reverse("compliance:external-audit-engagement-create", args=[program.pk]))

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
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Teste após alteração de papel",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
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
def test_external_audit_finding_tracks_response_and_providences_separately(
    client, tmp_path, user_factory, unit
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    other_action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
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

        unanswered_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-SEM-RESPOSTA",
            title="Providência sem resposta externa",
            description="A providência terminou, mas a resposta externa continua pendente.",
            severity="LOW",
            owner=owner,
            response_due_date=timezone.localdate() - timedelta(days=1),
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
        unanswered_finding.refresh_from_db()
        assert any(
            item["url"] == reverse("compliance:finding-detail", args=[unanswered_finding.pk])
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
        for manager in (owner, second_line):
            client.force_login(manager)
            detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
            assert detail.status_code == 200
            assert detail.context["can_submit_response"]
            assert detail.context["can_request_extension"]

        scoped_role = AccessRole.objects.create(code="FINDING_CONTROLS", name="Finding controls")
        reader = user_factory(role=None)
        RoleAssignment.objects.create(user=reader, role=scoped_role)
        client.force_login(reader)
        for action in ("read", "create", "update", "publish"):
            scoped_role.capabilities.set(
                {"compliance.read", "compliance.findings.read", f"compliance.findings.{action}"}
            )
            detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
            assert detail.status_code == 200
            assert detail.context["can_submit_response"] == (action == "update")
            assert detail.context["can_request_extension"] == (action == "create")

        finding_notification = Notification.objects.get(
            recipient=owner,
            dedup_key=(f"compliance-external-finding-assigned:{finding.pk}:{finding.owner_id}"),
        )
        assert BackgroundJob.objects.filter(
            job_type="notification.email",
            unique_key=f"email:{finding_notification.dedup_key}",
        ).exists()
        from tests.support.risk_governance import create_risk

        finding.risks.add(create_risk(unit, owner))
        finding.risk_disposition = RiskDisposition.LINKED
        finding.save()
        action = create_finding_action(
            finding=finding,
            actor=owner,
            title="R" * 240,
            description="Revisar e aprovar o procedimento.",
            owner=action_owner,
            due_date=finding.remediation_due_date,
        )
        with pytest.raises(ValidationError, match="Matriz de Segregação"):
            RoleAssignment.objects.create(user=action_owner, role=Role.AUDITOR)
        action_notification = Notification.objects.get(
            recipient=action_owner,
            dedup_key=f"compliance-finding-action-assigned:{action.pk}:{action.owner_id}",
        )
        notification_title_max_length = Notification._meta.get_field("title").max_length
        assert action.title == "R" * 240
        assert (
            action_notification.title
            == (f"Providência atribuída: {action.title}"[:notification_title_max_length])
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
        assert Notification.objects.filter(
            recipient=second_line,
            dedup_key=f"compliance-finding-extension:{extension.pk}:{second_line.pk}",
        ).exists()
        decide_deadline_extension(
            extension,
            second_line,
            approve=True,
            notes="Prorrogação aprovada antes do vencimento.",
        )
        extension.refresh_from_db()
        assert Notification.objects.filter(
            recipient=owner,
            dedup_key=f"compliance-finding-extension-decided:{extension.pk}:{extension.status}",
        ).exists()
        finding.refresh_from_db()
        assert finding.response_due_date == extended_due_date
        extension.justification = "Tentativa de alterar o histórico."
        with pytest.raises(ValidationError, match="imutável"):
            extension.save()

        response = submit_finding_response(
            finding,
            owner,
            response_text="Concordamos e executaremos a providência até o prazo informado.",
        )
        assert response.status == FindingResponseStatus.SUBMITTED
        assert Notification.objects.filter(
            recipient=second_line,
            dedup_key=f"compliance-finding-response-review:{response.pk}:{second_line.pk}",
        ).exists()
        with pytest.raises(ValidationError, match="2ª linha"):
            review_finding_response(response, owner, approve=True)
        review_finding_response(response, second_line, approve=True)
        response.refresh_from_db()
        assert Notification.objects.filter(
            recipient=owner,
            dedup_key=f"compliance-finding-response-reviewed:{response.pk}:{response.status}",
        ).exists()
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
        assert finding.response_overdue is False
        assert Notification.objects.filter(
            recipient=finding.owner,
            dedup_key=f"compliance-finding-response-sent:{response.pk}",
        ).exists()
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
            justification="Solicitação pendente durante a execução da providência.",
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
        decide_deadline_extension(
            stale_extension,
            second_line,
            approve=False,
            notes="As providências já foram concluídas no prazo vigente.",
        )
        with pytest.raises(ValidationError, match="após o envio"):
            request_deadline_extension(
                finding,
                owner,
                kind="RESPONSE",
                requested_due_date=finding.response_due_date + timedelta(days=1),
                justification="Tentativa de prorrogar uma resposta já enviada.",
            )
        finding.refresh_from_db()
        with pytest.raises(ValidationError, match="já foi decidida"):
            decide_deadline_extension(
                stale_extension,
                second_line,
                approve=True,
                notes="Tentativa de aprovar uma solicitação obsoleta.",
            )


@pytest.mark.django_db
def test_finding_owner_gets_response_task_before_the_deadline(tmp_path, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C8-PRAZO", name="Resposta antes do prazo")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-C8-2026",
        title="Auditoria com resposta futura",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Controle com resposta pendente.",
        starts_on=timezone.localdate(),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-C8-2026",
            title="Relatório com achado a responder",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=30),
            upload=SimpleUploadedFile(
                "relatorio-c8.pdf", _passive_pdf_bytes(), content_type="application/pdf"
            ),
        )
    future_due_date = timezone.localdate() + timedelta(days=15)
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-C8",
        title="Achado com resposta futura",
        description="A resposta ainda não venceu.",
        severity="HIGH",
        owner=owner,
        response_due_date=future_due_date,
    )

    finding_url = reverse("compliance:finding-detail", args=[finding.pk])
    tasks = collect_open_responsibilities(owner, raw_domain="conformidade")["tasks"]
    task = next(item for item in tasks if item["url"] == finding_url)
    assert task["due_date"] == future_due_date
    assert task["urgency"] != 0


@pytest.mark.django_db
def test_finding_action_cancel_and_edit_permissions_and_extension_moves_qualifying_due_dates(
    client, tmp_path, user_factory
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    bystander = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-ACT", name="Providências e prazos")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-ACT-2026",
        title="Auditoria de providências",
        audit_firm="Firma Auditora",
        scope="Escopo de teste.",
        starts_on=timezone.localdate() - timedelta(days=2),
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-ACT-01",
            title="Relatório de providências",
            issued_on=timezone.localdate() - timedelta(days=1),
            received_on=timezone.localdate() - timedelta(days=1),
            response_due_date=timezone.localdate() + timedelta(days=15),
            upload=SimpleUploadedFile("r.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
        finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-ACT",
            title="Achado com providências",
            description="Providências para teste de cancelamento e prorrogação.",
            severity="HIGH",
            owner=owner,
            remediation_due_date=timezone.localdate() + timedelta(days=30),
        )
    previous_due_date = finding.remediation_due_date
    early_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Ação anterior ao prazo vigente",
        description="Não deve se mover com a prorrogação.",
        owner=action_owner,
        due_date=previous_due_date - timedelta(days=20),
    )
    qualifying_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Ação no prazo vigente",
        description="Deve se mover com a prorrogação.",
        owner=action_owner,
        due_date=previous_due_date,
    )
    cancelled_action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Ação cancelada",
        description="Não deve mais contar como aberta.",
        owner=action_owner,
        due_date=previous_due_date,
    )

    # Permissions: a user unrelated to the finding or the action cannot edit or cancel it.
    client.force_login(bystander)
    edit_url = reverse("compliance:finding-action-edit", args=[cancelled_action.pk])
    cancel_url = reverse("compliance:finding-action-cancel", args=[cancelled_action.pk])
    assert client.get(edit_url).status_code == 403
    assert client.post(cancel_url, {"reason": "Sem relação com a providência."}).status_code == 403

    # The action owner can edit it (including reassigning the owner) and cancel it.
    client.force_login(action_owner)
    edit_response = client.post(
        edit_url,
        {
            "title": cancelled_action.title,
            "description": cancelled_action.description,
            "owner": new_owner.pk,
            "due_date": cancelled_action.due_date.isoformat(),
        },
    )
    assert edit_response.status_code == 302
    cancelled_action.refresh_from_db()
    assert cancelled_action.owner_id == new_owner.pk
    assert Notification.objects.filter(
        recipient=new_owner,
        dedup_key__startswith=f"compliance-finding-action-reassigned:{cancelled_action.pk}:",
    ).exists()

    with pytest.raises(ValidationError, match="motivo do cancelamento"):
        cancel_finding_action(cancelled_action, new_owner, reason="")
    cancel_finding_action(cancelled_action, new_owner, reason="Não é mais necessária.")
    cancelled_action.refresh_from_db()
    assert cancelled_action.status == FindingActionStatus.CANCELLED

    with pytest.raises(ValidationError, match="imutáveis"):
        cancel_finding_action(cancelled_action, new_owner, reason="Tentativa dupla de cancelamento.")

    # A cancelled action no longer counts as open anywhere: not in the finding's open-action
    # check, and not in the owner's open-responsibilities list.
    assert (
        not finding.actions.exclude(status__in=CLOSED_ACTION_STATUSES).filter(pk=cancelled_action.pk).exists()
    )
    assert not any(
        "Ação cancelada" in str(item["title"])
        for item in collect_open_responsibilities(new_owner, raw_domain="conformidade")["tasks"]
    )

    # Approving a REMEDIATION extension only moves the still-open action whose due date was
    # at or after the previous deadline; the earlier and the cancelled actions are untouched.
    extension = request_deadline_extension(
        finding,
        owner,
        kind=FindingDeadlineKind.REMEDIATION,
        requested_due_date=previous_due_date + timedelta(days=10),
        justification="Providências adicionais necessárias.",
    )
    decide_deadline_extension(extension, second_line, approve=True, notes="Prorrogação concedida.")
    early_action.refresh_from_db()
    qualifying_action.refresh_from_db()
    cancelled_action.refresh_from_db()
    assert early_action.due_date == previous_due_date - timedelta(days=20)
    assert qualifying_action.due_date == previous_due_date + timedelta(days=10)
    assert cancelled_action.due_date == previous_due_date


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
    with pytest.raises(ValidationError, match="Justifique"):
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
    response = client.post(reverse("compliance:external-audit-engagement-close", args=[engagement.pk]))

    assert response.status_code == 302
    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    detail = client.get(reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert "Encerrar auditoria" not in without_analysis_html(detail.content.decode())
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
def test_external_audit_engagement_closes_without_report_given_a_justification(client, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-NOREP", name="Auditoria sem relatório")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-NOREP-2026",
        title="Auditoria encerrada sem relatório",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Controles sem relatório.",
        starts_on=timezone.localdate(),
    )

    with pytest.raises(ValidationError, match="Justifique"):
        close_external_audit_engagement(engagement, second_line)

    client.force_login(second_line)
    detail = client.get(reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]))
    assert b"Encerrar auditoria" in detail.content

    close_external_audit_engagement(
        engagement, second_line, justification="Contrato encerrado sem entrega do relatório final."
    )

    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    assert engagement.closure_justification == "Contrato encerrado sem entrega do relatório final."
    assert AuditEvent.objects.filter(
        action="WORKFLOW_CLOSE",
        object_type="compliance.externalauditengagement",
        object_id=str(engagement.pk),
    ).exists()


@pytest.mark.django_db
def test_expected_report_overdue_alert_fires_once_per_milestone(tmp_path, user_factory, monkeypatch):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-REP-DUE", name="Relatório esperado")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-REP-DUE-2026",
        title="Auditoria com relatório atrasado",
        audit_firm="Auditoria Contratada Ltda.",
        scope="Controles com relatório em atraso.",
        starts_on=today - timedelta(days=20),
        expected_report_on=today - timedelta(days=10),
    )

    prefix = f"external-audit-report-overdue:{engagement.pk}:overdue:"

    def milestones():
        keys = Notification.objects.filter(dedup_key__startswith=prefix).values_list("dedup_key", flat=True)
        return sorted(key.rsplit(":", 2)[1] for key in keys)

    schedule_compliance_work()
    assert milestones() == ["7"]

    # A later run within the same milestone sends nothing new.
    schedule_compliance_work()
    assert milestones() == ["7"]

    # Crossing into the next milestone fires a new, distinct alert.
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=21))
    schedule_compliance_work()
    assert milestones() == ["30", "7"]

    # Once the report is received, no further alerts are due.
    with override_settings(MEDIA_ROOT=tmp_path):
        create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-REP-DUE-2026",
            title="Relatório recebido",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "relatorio-atrasado.pdf", _passive_pdf_bytes(), content_type="application/pdf"
            ),
        )
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=60))
    schedule_compliance_work()
    assert milestones() == ["30", "7"]


@pytest.mark.django_db
def test_second_line_registers_external_report_and_finding_through_web(tmp_path, client, user_factory):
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
    assert without_analysis(response.url) == reverse(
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
        assert without_analysis(response.url) == reverse(
            "compliance:external-report-detail", args=[report.pk]
        )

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
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        finding = ComplianceFinding.objects.get(reference="ACH-WEB-01")
        assert response.status_code == 302
        detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
        assert detail.status_code == 200
        assert "A resposta possui preparação, revisão e registro de envio" in without_analysis_html(
            detail.content.decode()
        )


@pytest.mark.django_db
def test_external_audit_reports_api_is_for_second_line_not_audit_unit(tmp_path, client, user_factory, unit):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_role = AccessRole.objects.create(code="ACTION_OWNER", name="Responsável por providências")
    action_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.findings.read",
                "compliance.findings.create",
            }
        )
    )
    action_owner = user_factory(role=action_role)
    program = ComplianceProgram.objects.create(code="API-EXT", name="Achados externos pela API")

    client.force_login(audit_user)
    management_response = client.get(institutional_url(reverse("management:management-overview")))
    assert management_response.status_code == 200
    # Independent auditors hold the assurance-read capability: read-only access.
    assert "compliance_dashboard" in management_response.context
    assert client.get(institutional_url(reverse("management:management-overview"))).status_code == 200
    assert client.get("/api/v1/management/compliance/audit-reports/").status_code == 200
    engagement_attempt = client.post(
        "/api/v1/management/compliance/external-audits/",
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
            "/api/v1/management/compliance/external-audits/",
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
            "/api/v1/management/compliance/audit-diligences/",
            {
                "engagement": engagement_id,
                "reference": "DIL-API-01",
                "title": "Evidências prévias",
                "request_text": "Apresentar documentos antes da emissão do relatório.",
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
                "owner": str(owner.pk),
            },
        )
        assert diligence_response.status_code == 201
        assert diligence_response.json()["engagement"] == engagement_id
        response = client.post(
            "/api/v1/management/compliance/audit-reports/",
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
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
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
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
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
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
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
            f"/api/v1/management/compliance/findings/{visible_finding.pk}/",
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
        scoped_children = client.get(f"/api/v1/management/compliance/audit-reports/{report_id}/findings/")
        assert scoped_children.status_code == 200
        assert {item["id"] for item in scoped_children.json()} == {
            str(visible_finding.pk),
            sibling_response.json()["id"],
        }
        report_detail = client.get(
            institutional_url(reverse("compliance:external-report-detail", args=[report_id]))
        )
        assert report_detail.status_code == 200
        assert "Achado pela API" in without_analysis_html(report_detail.content.decode())
        assert "Achado reservado a outra equipe" in without_analysis_html(report_detail.content.decode())
        assert (
            client.get(
                institutional_url(reverse("compliance:external-report-download", args=[report_id]))
            ).status_code
            == 403
        )
        assert (
            client.get(f"/api/v1/management/compliance/audit-reports/{report_id}/download/").status_code
            == 403
        )
        engagement_detail = client.get(
            institutional_url(reverse("compliance:external-audit-engagement-detail", args=[engagement_id]))
        )
        assert engagement_detail.status_code == 200
        assert "Evidências prévias" in without_analysis_html(engagement_detail.content.decode())
        report_list = client.get(institutional_url(reverse("compliance:external-report-list")))
        assert report_list.status_code == 200
        listed_report = list(report_list.context["reports"])[0]
        assert listed_report.findings.count() == 2
        engagement_list = client.get(institutional_url(reverse("compliance:external-audit-engagement-list")))
        assert engagement_list.status_code == 200
        listed_engagement = list(engagement_list.context["engagements"])[0]
        assert listed_engagement.diligences.count() == 1
        assert listed_engagement.reports.count() == 1

        client.force_login(second_line)
        response = client.post(f"/api/v1/management/compliance/external-audits/{engagement_id}/close/")
        assert response.status_code == 400


@pytest.mark.django_db
def test_audit_role_cannot_be_combined_with_compliance_roles(user_factory):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)

    with pytest.raises(ValidationError, match="não podem ser atribuídos"):
        RoleAssignment.objects.create(user=audit_user, role=Role.COMPLIANCE_MANAGER)
    with pytest.raises(ValidationError, match="não podem ser atribuídos"):
        RoleAssignment.objects.create(user=second_line, role=Role.AUDITOR)


@pytest.mark.django_db
def test_pre_report_diligence_is_linked_reviewed_sent_and_closed(tmp_path, client, user_factory):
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
        dedup_key__startswith=(f"external-audit-diligence-escalation:{overdue_diligence.pk}:"),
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
    assert reverse(
        "compliance:external-audit-diligence-response-submit", args=[diligence.pk]
    ) not in without_analysis_html(detail.content.decode())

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
    assert "PROTOCOLO-DIL-001" in without_analysis_html(detail.content.decode())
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
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Evidência",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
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
        AccessRole.objects.get(pk=Role.VIEWER).capabilities.add(
            Capability.objects.get(pk="compliance.export")
        )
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
    schedule_baseline_controls(baseline, executor, first_due=timezone.localdate())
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
    schedule_baseline_controls(child_baseline, executor, first_due=timezone.localdate())
    prepare_procedures(program)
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
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Relatório",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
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
            "Linha de base",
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
    response = client.get(reverse("management:management-overview"))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert body.index("Conformidade") < body.index("Riscos")
    assert body.count('class="ui-table-scroll dashboard-summary-table"') == 2
    api_response = client.get("/api/v1/management/compliance/catalogs/")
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

    prepare_procedures(program)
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
    prepare_procedures(program)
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

    AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER).capabilities.add(
        Capability.objects.get(pk="management.tasks.read")
    )
    client.force_login(owner)
    dashboard_response = client.get(institutional_url(reverse("management:management-overview")))
    assert dashboard_response.status_code == 200
    assert dashboard_response.context["compliance_dashboard"]["overdue_count"] == 0
    assert dashboard_response.context["compliance_dashboard"]["pending_findings"] == 2
    assert dashboard_response.context["compliance_dashboard"]["open_diligences"] == 1
    assert dashboard_response.context["compliance_dashboard"]["pending_tracking_count"] == 3
    assert dashboard_response.context["compliance_dashboard"]["late_responses"] == 1
    assert dashboard_response.context["compliance_dashboard"]["late_remediations"] == 1
    assert dashboard_response.context["compliance_dashboard"]["late_diligences"] == 1
    assert "my_followups" not in dashboard_response.context["compliance_dashboard"]
    body = without_analysis_html(dashboard_response.content.decode())
    assert "2 / 1" not in body
    assert '3 <span class="metric-value-unit">pendências</span>' in body
    assert "Minhas tarefas abertas" not in body

    program_control.tests.update(active=False)
    effective_response = client.get(
        reverse("compliance:effective-control-list"),
        {**{"issue": "no-approved-test"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert effective_response.status_code == 200
    assert effective_response.context["total"] == 1
    assert effective_response.context["page"].object_list[0]["program_control"] == program_control
    invalid_response = client.get(
        reverse("compliance:effective-control-list"),
        {**{"issue": "desconhecido"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert invalid_response.context["issue"] == ""
    assert invalid_response.context["total"] == 1

    assert (
        client.get(
            reverse("compliance:assessment-list"),
            {**{"focus": "overdue"}, "scope_content": "institutional", "scope_unit": "all"},
        ).context["total"]
        == 0
    )
    for deadline in ["response-overdue", "remediation-overdue", "diligence-overdue"]:
        response = client.get(
            reverse("compliance:tracking-list"),
            {**{"deadline": deadline}, "scope_content": "institutional", "scope_unit": "all"},
        )
        assert response.status_code == 200
        assert response.context["total"] == 1
    default_tracking = client.get(institutional_url(reverse("compliance:tracking-list")))
    assert default_tracking.context["total"] == 3

    task_response = client.get(
        reverse("management:task-list"),
        {**{"domain": "conformidade"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert task_response.status_code == 200
    assert {item.title.split(" · ", 1)[0] for item in task_response.context["page"].object_list} == {
        "Achado",
        "Avaliação",
        "Diligência",
        "Providência",
    }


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
    listed = client.get("/api/v1/management/compliance/programs/")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["results"]} == {str(local.pk)}
    assert client.get(f"/api/v1/management/compliance/programs/{other.pk}/").status_code == 404
    assert client.delete(f"/api/v1/management/compliance/programs/{local.pk}/").status_code == 403

    client.force_login(unrelated)
    assert client.get("/api/v1/management/compliance/catalogs/").status_code == 403

    baseline, _ = create_next_baseline(local, release, manager, parent_revision=parent)
    item = baseline.controls.get()
    item.execution_mode = ExecutionMode.LOCAL
    AccessRole.objects.get(pk=Role.SERVICE_ARCHITECT).capabilities.add(
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.programs.read",
                "compliance.programs.create",
                "compliance.programs.update",
                "compliance.programs.execute",
            }
        )
    )
    item.owner = unrelated
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(local)
    campaign = start_campaign(
        program=local,
        name="Atribuição",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    client.force_login(unrelated)
    response = client.get("/api/v1/management/compliance/assessments/")
    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()["results"]] == [str(assessment.pk)]


@pytest.mark.django_db
def test_report_exports_preserve_program_scope(client, user_factory, unit, other_unit):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    local = ComplianceProgram.objects.create(code="LOCAL-EXPORT", name="Local", unit=unit)
    other = ComplianceProgram.objects.create(code="OTHER-EXPORT", name="Outra unidade", unit=other_unit)
    local_report = ComplianceReport.objects.create(
        program=local, format=ReportFormat.CSV, requested_by=manager
    )
    other_report = ComplianceReport.objects.create(
        program=other, format=ReportFormat.CSV, requested_by=manager
    )
    client.force_login(manager)

    listing = client.get(reverse("compliance:report-list"))
    assert listing.status_code == 200
    assert list(listing.context["reports"]) == [local_report]
    assert client.get(reverse("compliance:report-request", args=[other.pk])).status_code == 403
    assert client.get(reverse("compliance:report-download", args=[other_report.pk])).status_code == 403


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
        api_response = client.get(f"/api/v1/management/compliance/reports/{report.pk}/download/")
        assert api_response.status_code == 200

    assert set(
        AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(report.pk)).values_list(
            "source", flat=True
        )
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
