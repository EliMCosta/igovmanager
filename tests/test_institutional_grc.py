from datetime import timedelta
from io import BytesIO

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader, PdfWriter

from compliance.models import ComplianceProgram, ControlTest
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.programs import activate_baseline
from compliance.services.workflow import approve_assessment, start_campaign, submit_assessment
from core.models import Notification, Role, RoleAssignment
from governance.models import GRCReport, ReferenceValue, ReferenceValueKind, RiskManagementProgram
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks
from tests import test_compliance as compliance_cases
from tests.planning_helpers import plan_execution
from tests.test_compliance import configured_baseline
from tests.test_risk_governance import create_risk
from tests.test_work import grant_work_management

catalog_factory = compliance_cases.catalog_factory

pytestmark = pytest.mark.django_db


def pdf_upload():
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    data = BytesIO()
    writer.write(data)
    return SimpleUploadedFile("decisao.pdf", data.getvalue(), content_type="application/pdf")


@pytest.fixture
def grc_case(catalog_factory, user_factory, unit):
    ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="CONTINUITY",
        defaults={"label": "Continuidade"},
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="GRC-INST", name="Conformidade")
    baseline, item = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    test = ControlTest.objects.create(
        program_control=item,
        name="Verificar",
        objective="Examinar controle",
        procedure="Inspecionar amostra",
        expected_result="Controle eficaz",
    )
    revision = draft_revision(test, owner)
    submit_revision(revision, owner, reviewer)
    review_revision(revision, reviewer, approve=True)
    test.refresh_from_db()
    risk = create_risk(unit, owner)
    return owner, reviewer, baseline, test, risk


def failed_assessment(case, classification="MCR"):
    owner, reviewer, baseline, test, risk = case
    today = timezone.localdate()
    campaign = start_campaign(
        program=baseline.program,
        name="Confirmação",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=owner,
        reviewer=reviewer,
    )
    a = campaign.assessments.get()
    a.snapshot["classification"] = classification
    a.result, a.actual_maturity, a.justification = "NAO_CONFORME", 0, "Falha comprovada"
    a.save()
    a.risks.add(risk)
    run = a.test_runs.get()
    run.result = "FAIL"
    run.save()
    submit_assessment(a, owner)
    approve_assessment(a, reviewer)
    a.refresh_from_db()
    return a


def test_mcr_admission_is_atomic_and_idempotent(grc_case):
    a = failed_assessment(grc_case)
    owner, reviewer, baseline, test, risk = grc_case
    risk.refresh_from_db()
    assert risk.program.code == "RISCOS-TI"
    assert risk.owner_id == owner.pk
    finding = a.findings.get()
    original_id = risk.institutional_id
    risks.institutionalize(risk, reviewer, finding=finding)
    risk.refresh_from_db()
    assert risk.institutional_id == original_id
    assert risk.institutional_origins.count() == 1
    assert finding.disposition.decision == "PENDING"
    assert Notification.objects.filter(dedup_key__startswith=f"risk-institutional:{risk.pk}:").exists()


def test_dsr_does_not_enter_institutional_program(grc_case):
    failed_assessment(grc_case, "DSR")
    risk = grc_case[-1]
    risk.refresh_from_db()
    assert risk.program_id is None


def test_procedure_review_preserves_execution_and_segregation(grc_case):
    owner, reviewer, baseline, test, risk = grc_case
    revision = draft_revision(test, owner, procedure="Novo procedimento")
    with pytest.raises(ValidationError):
        submit_revision(revision, owner, owner)
    submit_revision(revision, owner, reviewer)
    with pytest.raises(PermissionDenied):
        review_revision(revision, owner, approve=True)
    test.refresh_from_db()
    assert test.approved_revision.procedure == "Inspecionar amostra"
    a = failed_assessment(grc_case)
    review_revision(revision, reviewer, approve=True)
    assert a.test_runs.get().test_snapshot["procedure"] == "Inspecionar amostra"


@pytest.mark.parametrize("returned", [False, True])
def test_partial_procedure_edits_preserve_draft_content(grc_case, client, returned):
    owner, reviewer, _, test, _ = grc_case
    revision = draft_revision(test, owner, procedure="Procedimento revisado")
    if returned:
        submit_revision(revision, owner, reviewer)
        review_revision(revision, reviewer, approve=False, notes="Ajustar o nome")
    client.force_login(owner)
    response = client.patch(
        reverse("compliance-test-detail", args=[test.pk]),
        {"name": "Nome revisado"},
        content_type="application/json",
    )
    assert response.status_code == 200
    revision.refresh_from_db()
    test.refresh_from_db()
    assert revision.name == "Nome revisado"
    assert revision.procedure == "Procedimento revisado"
    assert test.procedure == "Inspecionar amostra"


@pytest.mark.parametrize("channel", ["web", "api"])
def test_external_return_requires_date(grc_case, client, channel):
    owner, _, _, _, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="DIGER", reference="SEI-DATA", expected_on=timezone.localdate()
    )
    with pytest.raises(ValidationError, match="data válida"):
        risks.return_treatment(
            referral, owner, outcome="RETURNED", decided_on=None, notes="Revisar tratamento"
        )
    client.force_login(owner)
    payload = {"outcome": "RETURNED", "notes": "Revisar tratamento"}
    if channel == "web":
        response = client.post(
            reverse("management:risk-treatment", args=[risk.pk]),
            {**payload, "action": "return", "referral": str(referral.pk)},
        )
        assert response.status_code == 200
        assert "decided_on" in response.context["return_form"].errors
    else:
        response = client.post(
            reverse("risk-referral-retorno", args=[referral.pk]),
            payload,
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "decided_on" in response.json()["error"]["detail"]
    referral.refresh_from_db()
    assert referral.outcome == "PENDING"


@pytest.mark.parametrize("decision", ["KEEP", "CORRECT"])
@pytest.mark.parametrize("channel", ["web", "api"])
def test_finding_owner_can_decide_disposition(grc_case, user_factory, client, decision, channel):
    from compliance.permissions import can_edit_finding
    from compliance.services.dispositions import decide_disposition

    finding = failed_assessment(grc_case).findings.get()
    owner = user_factory(role=Role.EDITOR)
    RoleAssignment.objects.create(user=owner, role=Role.COMPLIANCE_MANAGER, unit=None)
    finding.owner = owner
    finding.save()
    assert can_edit_finding(owner, finding)
    for role in (Role.EDITOR, Role.AUDITOR):
        outsider = user_factory(role=role)
        with pytest.raises(PermissionDenied):
            decide_disposition(finding, outsider, decision="KEEP", rationale="Sem autorização")
    with pytest.raises(PermissionDenied):
        decide_disposition(finding, owner, decision="REPLAN", rationale="Revisar planejamento")
    client.force_login(owner)
    url = reverse("compliance:finding-disposition", args=[finding.pk])
    form = client.get(url).context["form"]
    assert "REPLAN" not in dict(form.fields["decision"].choices)
    payload = {
        "decision": decision,
        "rationale": "Análise do dono do controle",
        "title": "Aplicar correção",
        "owner": owner.pk,
        "due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
    }
    if channel == "web":
        response = client.post(url, payload)
        assert response.status_code == 302
    else:
        response = client.post(
            reverse("finding-disposition-decidir", args=[finding.pk]),
            payload,
            content_type="application/json",
        )
        assert response.status_code == 200
    item = finding.disposition
    item.refresh_from_db()
    assert item.decision == decision
    assert item.decided_by == owner
    assert item.task.status == "DONE"
    if decision == "CORRECT":
        assert item.action.owner == owner


def test_external_decision_is_required_for_current_treatment(grc_case):
    owner, reviewer, baseline, test, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    with pytest.raises(ValidationError):
        risks.require_treatment(risk)
    today = timezone.localdate()
    ref = risks.send_treatment(
        risk, owner, authority="DIGER", reference="SEI-1", expected_on=today + timedelta(days=15)
    )
    with pytest.raises(ValidationError):
        risks.return_treatment(ref, owner, outcome="APPROVED", decided_on=today, notes="Autorizado")
    risks.return_treatment(
        ref, owner, outcome="APPROVED", decided_on=today, notes="Autorizado", document=pdf_upload()
    )
    risks.require_treatment(risk)
    risk.treatment_plan = "Escopo alterado"
    risk.save()
    with pytest.raises(ValidationError):
        risks.require_treatment(risk)


@pytest.mark.parametrize("channel", ["web", "api"])
def test_disabled_programs_block_replanning_without_changing_finding(grc_case, client, channel):
    from core.models import ModuleConfiguration

    finding = failed_assessment(grc_case).findings.get()
    manager = grc_case[0]
    baseline_count = finding.program.baselines.count()
    ModuleConfiguration.objects.create(disabled_keys=["compliance-programs"])
    client.force_login(manager)
    payload = {
        "decision": "REPLAN",
        "rationale": "Revisar o controle",
        "title": "Preparar revisão",
        "owner": manager.pk,
        "due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
    }
    if channel == "web":
        url = reverse("compliance:finding-disposition", args=[finding.pk])
        form = client.get(url).context["form"]
        assert "REPLAN" not in dict(form.fields["decision"].choices)
        response = client.post(url, payload)
        assert "Este módulo foi desabilitado" in response.content.decode()
    else:
        response = client.post(
            reverse("finding-disposition-decidir", args=[finding.pk]),
            payload,
            content_type="application/json",
        )
        assert response.json() == {"detail": "Este módulo foi desabilitado pelo Administrador."}
    assert response.status_code == 403
    finding.disposition.refresh_from_db()
    assert finding.disposition.decision == "PENDING"
    assert finding.program.baselines.count() == baseline_count


def test_program_manager_can_replan_disposition(grc_case):
    from compliance.services.dispositions import decide_disposition

    finding = failed_assessment(grc_case).findings.get()
    item = decide_disposition(
        finding,
        grc_case[0],
        decision="REPLAN",
        rationale="Revisar o controle",
        title="Preparar revisão",
        owner=grc_case[0],
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert item.baseline.program_id == finding.program_id
    assert item.baseline.state == "DRAFT"
    assert item.action.finding_id == finding.pk
    assert item.task.status == "DONE"


def report_for(case, **kwargs):
    owner, reviewer, baseline, test, risk = case
    risks.institutionalize(risk, owner)
    today = timezone.localdate()
    return GRCReport.objects.create(
        program=RiskManagementProgram.objects.get(code="RISCOS-TI"),
        period_start=today.replace(day=1),
        period_end=today,
        as_of=today,
        due_date=today + timedelta(days=15),
        created_by=owner,
        columns=kwargs.pop("columns", reports.DEFAULT_COLUMNS),
        **kwargs,
    )


def test_report_csv_pdf_same_frozen_columns(grc_case, user_factory, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    report = report_for(grc_case, columns=["plan", "id", "owner"])
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    report = reports.submit_report(report, grc_case[0], reviewer)
    frozen = report.snapshot
    risk = grc_case[-1]
    risk.refresh_from_db()
    risk.treatment_plan = "Mudança posterior"
    risk.save()
    report = reports.review_report(report, reviewer, approve=True)
    report = reports.generate_report(report)
    assert report.snapshot == frozen
    assert report.csv_file.read().startswith(b"\xef\xbb\xbfPlano de mitiga")
    pdf = PdfReader(report.pdf_file.open("rb"))
    text = "".join(page.extract_text() for page in pdf.pages)
    assert "Mudança posterior" not in text
    assert "Plano de mitigação" in text
    assert report.snapshot["headers"] == ["Plano de mitigação", "ID do risco", "Dono do risco"]


def test_report_requires_distinct_reviewer_and_known_columns(grc_case):
    report = report_for(grc_case)
    with pytest.raises(ValidationError):
        reports.submit_report(report, grc_case[0], grc_case[0])
    report.columns = ["unknown"]
    with pytest.raises(ValidationError):
        reports.build_snapshot(report)


def test_historical_report_does_not_invent_fields(grc_case):
    report = report_for(grc_case)
    yesterday = timezone.localdate() - timedelta(days=1)
    from governance.models import GovernanceRisk

    GovernanceRisk.objects.filter(pk=grc_case[-1].pk).update(
        institutionalized_at=timezone.now() - timedelta(days=5)
    )
    report.as_of = yesterday
    snapshot = reports.build_snapshot(report)
    assert snapshot["rows"][0][0] == "Sem histórico suficiente"


@pytest.mark.parametrize(
    "cadence,month,expected", [("MONTHLY", 4, (3, 3)), ("QUARTERLY", 4, (1, 3)), ("ANNUAL", 4, (1, 12))]
)
def test_period_bounds(cadence, month, expected):
    from datetime import date

    start, end = reports.previous_period(date(2026, month, 8), cadence)
    assert (start.month, end.month) == expected


def test_report_ui_and_api(grc_case, client):
    report = report_for(grc_case)
    client.force_login(grc_case[0])
    for url in [
        reverse("management:risk-program"),
        reverse("management:grc-report-list"),
        reverse("management:grc-report-create"),
        reverse("management:grc-report-detail", args=[report.pk]),
        reverse("management:risk-treatment", args=[grc_case[-1].pk]),
        reverse("compliance:test-revisions", args=[grc_case[3].pk]),
    ]:
        assert client.get(url).status_code == 200, url
    assert client.get(f"/api/v1/governanca/relatorios-grc/{report.pk}/previa/").status_code == 200


def test_performance_report_without_planning(grc_case, unit):
    owner = grc_case[0]
    today = timezone.localdate()
    report = GRCReport.objects.create(
        kind="PERFORMANCE",
        unit=unit,
        period_start=today,
        period_end=today,
        due_date=today,
        created_by=owner,
        columns=list(reports.PERFORMANCE_COLUMNS),
    )
    assert reports.build_snapshot(report)["rows"] == []


def test_task_gates_follow_the_submitted_treatment(grc_case):
    from work.services import transition_task

    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    risk.external_decision_required = True
    risk.save()
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Mitigar",
        description="Corrigir configuração",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(ValidationError, match="decisão externa"):
        transition_task(task=task, actor=owner, action="start")
    ref = risks.send_treatment(
        risk, owner, authority="DIGER", reference="123", expected_on=timezone.localdate()
    )
    risks.return_treatment(
        ref,
        owner,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Autorizado",
        document=pdf_upload(),
    )
    transition_task(task=task, actor=owner, action="start")
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS"
    risks.require_treatment(risk)  # Progress does not invalidate the decision.
    task.description = "Novo escopo"
    task.save()
    with pytest.raises(ValidationError, match="decisão externa"):
        transition_task(task=task, actor=owner, action="done")


def test_shared_origin_grants_risk_visibility_without_foreign_documents(
    grc_case, other_unit, user_factory, client
):
    from compliance.models import ComplianceFinding
    from compliance.services.findings import set_finding_risks

    owner, _, _, _, risk = grc_case
    a = failed_assessment(grc_case)
    risk.refresh_from_db()
    local_program = ComplianceProgram.objects.create(
        code="LOCAL-GRC", name="Conformidade local", unit=other_unit
    )
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    from compliance.models import ExternalAuditEngagement, ExternalAuditReport

    engagement = ExternalAuditEngagement.objects.create(
        program=local_program,
        reference="LOCAL",
        title="Auditoria local",
        audit_firm="Auditoria",
        scope="Local",
        starts_on=timezone.localdate(),
        registered_by=owner,
    )
    external = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=local_program,
        reference="REL",
        title="Relatório",
        issuer="Auditoria",
        issued_on=timezone.localdate(),
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate(),
        file="local.pdf",
        original_name="local.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=owner,
    )
    local = ComplianceFinding.objects.create(
        program=local_program,
        external_report=external,
        title="Origem local",
        description="Falha",
        owner=viewer,
    )
    admissions = Notification.objects.filter(dedup_key__startswith=f"risk-institutional:{risk.pk}:").count()
    set_finding_risks(local, owner, [risk])
    assert (
        Notification.objects.filter(dedup_key__startswith=f"risk-institutional:{risk.pk}:").count()
        == admissions
    )
    assert risks.visible_risks(viewer).filter(pk=risk.pk).exists()
    ref = risks.send_treatment(
        risk, owner, authority="DIGER", reference="RESTRITO", expected_on=timezone.localdate()
    )
    risks.return_treatment(
        ref,
        owner,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Orientação restrita",
        document=pdf_upload(),
    )
    client.force_login(viewer)
    assert client.get(reverse("management:risk-detail", args=[risk.pk])).status_code == 200
    page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert "Orientação restrita" not in page.text
    assert client.get(reverse("management:risk-referral-download", args=[ref.pk])).status_code == 403
    assert client.get(reverse("compliance:assessment-detail", args=[a.pk])).status_code == 404
    assert client.get(reverse("compliance:finding-detail", args=[a.findings.get().pk])).status_code == 404
    assert risk.institutional_origins.count() == 2


def test_profiles_schedule_all_cadences_once(grc_case, monkeypatch):
    from datetime import date

    from governance.models import GRCReportProfile

    owner = grc_case[0]
    program = RiskManagementProgram.objects.get(code="RISCOS-TI")
    for cadence in ["MONTHLY", "QUARTERLY", "ANNUAL"]:
        p = GRCReportProfile.objects.create(
            program=program, cadence=cadence, name=cadence, owner=owner, columns=reports.DEFAULT_COLUMNS
        )
        GRCReportProfile.objects.filter(pk=p.pk).update(
            created_at=timezone.now().replace(year=2025, month=1, day=1)
        )
    monkeypatch.setattr(
        reports.timezone, "localdate", lambda value=None: value.date() if value else date(2026, 1, 1)
    )
    assert reports.schedule_reports()["created"] == 3
    assert reports.schedule_reports()["created"] == 0
    assert GRCReport.objects.count() == 3
    assert set(GRCReport.objects.values_list("due_date", flat=True)) == {date(2026, 1, 15)}


@pytest.mark.parametrize("layout", ["TABLE", "CARDS"])
def test_pdf_preserves_long_narratives(grc_case, layout):
    report = report_for(grc_case, columns=["id", "plan", "observations"], layout=layout)
    risk = grc_case[-1]
    risk.refresh_from_db()
    risk.treatment_plan = (
        "\n".join(
            f"Providência {i:03d}: conferir permissões e registrar evidências completas." for i in range(160)
        )
        + "\n" * 160
        + " FIM-DO-PLANO"
    )
    risk.observations = "Observação integral final."
    risk.save()
    snapshot = reports.build_snapshot(report)
    pdf = PdfReader(BytesIO(reports.render_pdf(snapshot)))
    text = "".join(page.extract_text() for page in pdf.pages)
    assert len(pdf.pages) > 1
    compact = "".join(text.split())
    assert "FIM-DO-PLANO" in compact
    assert all(f"Providência{i:03d}:" in compact for i in range(160))


def test_rta_and_disposition_end_to_end(grc_case, client, settings, tmp_path):
    from compliance.services.dispositions import decide_disposition
    from compliance.services.reports import create_rta, generate_report

    settings.MEDIA_ROOT = tmp_path
    a = failed_assessment(grc_case)
    finding = a.findings.get()
    item = decide_disposition(
        finding,
        grc_case[0],
        decision="CORRECT",
        rationale="Corrigir execução",
        owner=grc_case[0],
        title="Aplicar correção",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert item.action.finding_id == finding.pk
    with pytest.raises(ValidationError):
        decide_disposition(finding, grc_case[0], decision="KEEP", rationale="Não duplicar")
    rta = create_rta(a, grc_case[0])
    generate_report(rta)
    rta.refresh_from_db()
    assert rta.status == "READY"
    text = "".join(p.extract_text() for p in PdfReader(rta.file.open("rb")).pages)
    assert "Resultado esperado" in text and "Falha comprovada" in text


def test_report_api_rejects_unknown_and_invalid_parameters(grc_case, client):
    report = report_for(grc_case)
    client.force_login(grc_case[0])
    endpoint = f"/api/v1/governanca/relatorios-grc/{report.pk}/"
    for payload in [
        {"columns": []},
        {"columns": ["private"]},
        {"filters": {"unit": "invalid"}},
        {"secret": "invalid"},
    ]:
        assert client.patch(endpoint, payload, content_type="application/json").status_code == 400
    profile = client.post(
        "/api/v1/governanca/modelos-relatorios-grc/",
        {"program": str(report.program_id), "name": "DIGER trimestral", "columns": reports.DEFAULT_COLUMNS},
        content_type="application/json",
    )
    assert profile.status_code == 201, profile.content


@pytest.mark.django_db(transaction=True)
def test_grc_browser_journey(request, settings, tmp_path):
    import base64
    import json
    import os
    import subprocess

    from django.test import Client

    if os.environ.get("GOVTIC_GRC_BROWSER") != "1":
        pytest.skip("Ative GOVTIC_GRC_BROWSER=1 para executar Chromium local.")
    settings.MEDIA_ROOT = tmp_path
    case = request.getfixturevalue("grc_case")
    a = failed_assessment(case)
    owner, reviewer, _, test, risk = case
    draft_revision(test, owner, procedure="Procedimento aprimorado")
    report_reviewer = request.getfixturevalue("user_factory")(role=Role.GOVERNANCE_MANAGER)
    sessions = []
    for user in [owner, reviewer, report_reviewer]:
        c = Client()
        c.force_login(user)
        sessions.append(c.session.session_key)
    live = request.getfixturevalue("live_server")
    payload = {
        "base": live.url,
        "ownerSession": sessions[0],
        "reviewerSession": sessions[1],
        "reportReviewerSession": sessions[2],
        "reviewer": str(reviewer.pk),
        "reportReviewer": str(report_reviewer.pk),
        "unit": str(risk.unit_id),
        "procedureURL": reverse("compliance:test-revisions", args=[test.pk]),
        "dispositionURL": reverse("compliance:finding-disposition", args=[a.findings.get().pk]),
        "treatmentURL": reverse("management:risk-treatment", args=[risk.pk]),
        "today": timezone.localdate().isoformat(),
        "pdf": base64.b64encode(pdf_upload().read()).decode(),
    }
    result = subprocess.run(
        ["node", "acceptance/grc.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = GRCReport.objects.get(kind="RISKS", state="VALIDATED")
    assert report.columns[:2] == ["id", "event"]
    assert GRCReport.objects.filter(kind="PERFORMANCE").exists()
    reports.generate_report(report)
    payload["downloadURL"] = reverse("management:grc-report-detail", args=[report.pk])
    result = subprocess.run(
        ["node", "acceptance/grc.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=50,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_external_planning_decision_can_be_recorded_by_its_author(user_factory, unit, tmp_path, settings):
    from governance.models import PlanningFoundationRevision, PlanningMode, PlanningPrinciple
    from governance.services.planning import decide_work_plan, submit_work_plan
    from tests.test_planning import _cycle, _institutional_context

    settings.MEDIA_ROOT = tmp_path
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=owner, approver=reviewer, unit=unit)
    cycle.external_decisions = True
    cycle.save()
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Oficinas",
        organizational_strategies="Estratégia",
        work_plan="Plano de trabalho",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=owner,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="VALOR",
        title="Valor público",
        description="Priorizar resultados",
        source="Estratégia",
    )
    _institutional_context(foundation, owner, reviewer)
    submit_work_plan(foundation, owner, owner)
    kwargs = {
        "outcome": "APPROVED",
        "reference": "DIGER-1",
        "decided_on": today,
        "opinion": "Deliberação recebida externamente",
    }
    with pytest.raises(ValidationError, match="PDF"):
        decide_work_plan(foundation, owner, evidence_url="https://example.org/decisao", **kwargs)
    decide_work_plan(foundation, owner, upload=pdf_upload(), **kwargs)
    decision = foundation.decisions.get()
    assert decision.external and decision.submitted_by_id == decision.recorded_by_id == owner.pk
    assert decision.evidence_sha256


def test_new_assessments_require_approved_procedures_and_recurrence_does_not_create_empty_campaign(grc_case):
    from compliance.services.workflow import schedule_compliance_work

    owner, reviewer, baseline, test, _ = grc_case
    ControlTest.objects.filter(pk=test.pk).update(approved_revision=None)
    with pytest.raises(ValidationError, match="aprovado"):
        start_campaign(
            program=baseline.program,
            name="Bloqueada",
            actor=owner,
            reviewer=reviewer,
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=2),
        )
    assert schedule_compliance_work()["created"] == 0
    assert not baseline.program.campaigns.exists()
    assert Notification.objects.filter(dedup_key__startswith="procedure-required:").exists()


def test_performance_report_consolidates_approved_measurement_without_planning(unit, user_factory):
    from governance.models import IndicatorMeasurement, PerformanceIndicator, ReferenceValue, Service
    from governance.services.oversight import approve_measurement, submit_measurement

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(name="Portal", service_type="BUSINESS", description="Portal", unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="DISP-GRC",
        name="Disponibilidade",
        description="Disponibilidade mensal",
        owner=owner,
        unit=unit,
        service=service,
        unit_of_measure=ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        management_level="OPERATIONAL",
        nature="OUTPUT",
        direction="AT_LEAST",
        target_value=99,
        periodicity="MONTHLY",
        calculation_method="Horas disponíveis / total",
    )
    today = timezone.localdate()
    # A migrated indicator can be measured without a structured PETI/PDTI.
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today.replace(day=1),
        period_end=today,
        actual_value=98,
        measured_by=owner,
        legacy_unplanned=True,
    )
    submit_measurement(measurement, owner, reviewer)
    approve_measurement(measurement, reviewer)
    report = GRCReport.objects.create(
        kind="PERFORMANCE",
        unit=unit,
        period_start=today.replace(day=1),
        period_end=today,
        due_date=today,
        created_by=owner,
        columns=list(reports.PERFORMANCE_COLUMNS),
    )
    snapshot = reports.build_snapshot(report)
    assert snapshot["rows"][0][0] == "Indicador"
    assert snapshot["rows"][0][-1] == "98.0000"
    report = reports.submit_report(report, owner, reviewer)
    assert reports.review_report(report, reviewer, approve=True).state == "VALIDATED"


def test_report_profile_can_be_configured_and_paused(grc_case, client):
    from governance.models import GRCReportProfile

    owner = grc_case[0]
    profile = GRCReportProfile.objects.create(
        program=RiskManagementProgram.objects.get(code="RISCOS-TI"),
        name="DIGER",
        owner=owner,
        columns=reports.DEFAULT_COLUMNS,
    )
    client.force_login(owner)
    url = reverse("management:grc-profile-edit", args=[profile.pk])
    assert client.get(url).status_code == 200
    response = client.post(
        url,
        {
            "name": "DIGER anual",
            "kind": "RISKS",
            "cadence": "ANNUAL",
            "recipients": "DIGER",
            "columns": "id,event,plan",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    profile.refresh_from_db()
    assert profile.columns == ["id", "event", "plan"]
    assert profile.cadence == "ANNUAL" and not profile.active


def test_validated_report_permissions_and_correction_versions(
    grc_case, user_factory, client, tmp_path, settings
):
    settings.MEDIA_ROOT = tmp_path
    report = report_for(grc_case)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    report = reports.submit_report(report, grc_case[0], reviewer)
    report = reports.review_report(report, reviewer, approve=True)
    report = reports.generate_report(report)
    unit_reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=grc_case[-1].unit)
    client.force_login(unit_reader)
    assert client.get(reverse("management:grc-report-download", args=[report.pk, "CSV"])).status_code == 403
    assert client.get(f"/api/v1/governanca/relatorios-grc/{report.pk}/arquivo/?format=PDF").status_code == 404
    successor = reports.revise_report(report, grc_case[0])
    assert successor.predecessor_id == report.pk and successor.version == 2
    assert successor.state == "DRAFT" and not successor.pdf_file
    report.columns = ["id"]
    with pytest.raises(ValidationError):
        report.save()
