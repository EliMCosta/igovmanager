import re
from datetime import timedelta
from io import BytesIO

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from compliance.models import ComplianceProgram, ControlTest
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.workflow import start_campaign
from core.models import Notification, NotificationSeverity, Role, RoleAssignment, UserIdentity
from governance.models import GRCReport, ReferenceValue, RiskManagementProgram
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks
from governance.templatetags.igovmanager import record_code
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.institutional_grc import failed_assessment as failed_assessment
from tests.support.institutional_grc import grc_case as _fixture_grc_case
from tests.support.institutional_grc import pdf_upload as pdf_upload
from tests.support.institutional_grc import report_for as report_for
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.risk_governance import create_risk as create_risk
from tests.support.work import grant_work_management as grant_work_management

grc_case = _fixture_grc_case

catalog_factory = compliance_cases.catalog_factory

pytestmark = pytest.mark.django_db


@pytest.fixture
def second_manager(user_factory):
    """Records external returns: whoever sent a treatment does not record its return."""
    return user_factory(role=Role.GOVERNANCE_MANAGER)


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
    # Linking at approval tells the risk owner, like linking later from the finding page.
    assert Notification.objects.filter(
        recipient=owner, dedup_key=f"compliance-finding-risk:{finding.pk}:{risk.pk}"
    ).exists()


def test_dsr_enters_sectoral_it_matrix_without_automatic_enterprise_escalation(grc_case):
    failed_assessment(grc_case, "DSR")
    risk = grc_case[-1]
    risk.refresh_from_db()
    assert risk.program is not None and risk.program.code == "RISCOS-TI"
    assert risk.enterprise_matrix is False


def test_procedure_review_preserves_execution_and_segregation(grc_case):
    owner, reviewer, baseline, test, risk = grc_case
    revision = draft_revision(test, owner, procedure="New procedure")
    with pytest.raises(ValidationError):
        submit_revision(revision, owner, owner)
    submit_revision(revision, owner, reviewer)
    with pytest.raises(PermissionDenied):
        review_revision(revision, owner, approve=True)
    test.refresh_from_db()
    assert test.approved_revision.procedure == "Inspect sample"
    a = failed_assessment(grc_case)
    review_revision(revision, reviewer, approve=True)
    assert a.test_runs.get().test_snapshot["procedure"] == "Inspect sample"


@pytest.mark.parametrize("returned", [False, True])
def test_partial_procedure_edits_preserve_draft_content(grc_case, client, returned):
    owner, reviewer, _, test, _ = grc_case
    revision = draft_revision(test, owner, procedure="Revised procedure")
    if returned:
        submit_revision(revision, owner, reviewer)
        review_revision(revision, reviewer, approve=False, notes="Adjust the name")
    client.force_login(owner)
    response = client.patch(
        reverse("compliance-test-detail", args=[test.pk]),
        {"name": "Revised name"},
        content_type="application/json",
    )
    assert response.status_code == 200
    revision.refresh_from_db()
    test.refresh_from_db()
    assert revision.name == "Revised name"
    assert revision.procedure == "Revised procedure"
    assert test.procedure == "Inspect sample"


def test_manager_creates_referral_using_the_api(grc_case, client):
    owner, _, _, _, risk = grc_case
    client.force_login(owner)
    response = client.post(
        reverse("risk-referral-list"),
        {
            "risk": str(risk.pk),
            "authority": "Governance committee",
            "reference": "SEI-API",
            "expected_on": timezone.localdate().isoformat(),
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    referral = risk.referrals.get(pk=response.json()["id"])
    assert referral.recorded_by == owner
    assert referral.outcome == "PENDING"


@pytest.mark.parametrize("channel", ["web", "api"])
def test_external_return_requires_date(grc_case, client, channel, second_manager):
    owner, _, _, _, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="SEI-DATA", expected_on=timezone.localdate()
    )
    with pytest.raises(ValidationError, match="valid decision date"):
        risks.return_treatment(
            referral, second_manager, outcome="RETURNED", decided_on=None, notes="Review treatment"
        )
    client.force_login(second_manager)
    payload = {"outcome": "RETURNED", "notes": "Review treatment"}
    if channel == "web":
        response = client.post(
            reverse("management:risk-treatment", args=[risk.pk]),
            {**payload, "action": "return", "referral": str(referral.pk)},
        )
        assert response.status_code == 200
        assert "decided_on" in response.context["return_form"].errors
    else:
        response = client.post(
            reverse("risk-referral-return", args=[referral.pk]),
            payload,
            content_type="application/json",
        )
        assert response.status_code == 400
        assert "decided_on" in response.json()["error"]["detail"]
    referral.refresh_from_db()
    assert referral.outcome == "PENDING"


def test_external_return_outcome_explains_the_return_not_a_continuity_exercise():
    from governance.grc_forms import ReturnForm

    assert "continuity" not in str(ReturnForm().fields["outcome"].description)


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
            decide_disposition(finding, outsider, decision="KEEP", rationale="Without authorization")
    with pytest.raises(PermissionDenied):
        decide_disposition(finding, owner, decision="REPLAN", rationale="Review planning")
    url = reverse("compliance:finding-disposition", args=[finding.pk])
    client.force_login(outsider)  # The auditor reads the finding but is refused before filling the form.
    assert client.get(url).status_code == 403
    client.force_login(owner)
    form = client.get(url).context["form"]
    assert "REPLAN" not in dict(form.fields["decision"].choices)
    payload = {
        "decision": decision,
        "severity": "HIGH",
        "rationale": "Control owner analysis",
        "title": "Apply correction",
        "owner": owner.pk,
        "due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
    }
    if channel == "web":
        response = client.post(url, payload)
        assert response.status_code == 302
    else:
        response = client.post(
            reverse("finding-disposition-decide", args=[finding.pk]),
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


def test_shared_mitigation_uses_the_finding_action_and_its_evidence(grc_case, second_manager, client):
    from compliance.services.evidence import create_action_evidence
    from compliance.services.findings import create_finding_action, transition_finding_action
    from work.models import Task

    owner, _, _, _, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    corrective = create_finding_action(
        finding=finding,
        actor=owner,
        title="Correct the reported gap",
        description="Review the source",
        owner=owner,
        due_date=timezone.localdate(),
    )
    risk.refresh_from_db()
    risk.external_decision_required = True
    risk.save()
    client.force_login(owner)
    treatment = reverse("management:risk-treatment", args=[risk.pk])
    # The finding already identifies the risk: creating its action shares it automatically.
    assert risk.treatment_actions.filter(finding_action=corrective).exists()
    link = risk.treatment_actions.get()
    assert link.finding_action == corrective and link.task_id is None
    assert not Task.objects.filter(source_type="governance.risktreatmentaction").exists()
    assert f"#finding-action-{corrective.pk}" in client.get(treatment).text
    create_action_evidence(
        actor=owner,
        action=corrective,
        title="Correction evidence",
        upload=evidence_file("https://example.org/correction"),
    )
    with pytest.raises(ValidationError, match="awaiting the external decision"):
        transition_finding_action(corrective, owner, "COMPLETED", completion_notes="Corrected")
    referral = risks.send_treatment(
        risk,
        owner,
        authority="Board",
        reference="DEMO-DEC",
        expected_on=timezone.localdate(),
    )
    risks.return_treatment(
        referral,
        second_manager,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        document=pdf_upload(),
        notes="Approved",
    )
    transition_finding_action(corrective, owner, "COMPLETED", completion_notes="Corrected")
    link.refresh_from_db()
    assert link.status == "DONE"
    assert link.finding_action.evidence.count() == 1
    assert not risks.treatment_issues(risk)
    assert "Completed" in client.get(treatment).text


def test_external_decision_is_required_for_current_treatment(grc_case, second_manager):
    owner, reviewer, baseline, test, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    with pytest.raises(ValidationError):
        risks.require_treatment(risk)
    today = timezone.localdate()
    ref = risks.send_treatment(
        risk,
        owner,
        authority="Governance committee",
        reference="SEI-1",
        expected_on=today + timedelta(days=15),
    )
    with pytest.raises(ValidationError):
        risks.return_treatment(ref, second_manager, outcome="APPROVED", decided_on=today, notes="Authorized")
    risks.return_treatment(
        ref, second_manager, outcome="APPROVED", decided_on=today, notes="Authorized", document=pdf_upload()
    )
    risks.require_treatment(risk)
    risk.treatment_plan = "Changed scope"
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
        "severity": "HIGH",
        "rationale": "Review the control",
        "title": "Prepare revision",
        "owner": manager.pk,
        "due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
    }
    if channel == "web":
        url = reverse("compliance:finding-disposition", args=[finding.pk])
        form = client.get(url).context["form"]
        assert "REPLAN" not in dict(form.fields["decision"].choices)
        response = client.post(url, payload)
        assert "This module has been disabled" in response.content.decode()
    else:
        response = client.post(
            reverse("finding-disposition-decide", args=[finding.pk]),
            payload,
            content_type="application/json",
        )
        assert response.json() == {"detail": "This module has been disabled by the administrator."}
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
        rationale="Review the control",
        title="Prepare revision",
        owner=grc_case[0],
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert item.baseline.program_id == finding.program_id
    assert item.baseline.state == "DRAFT"
    assert item.action.finding_id == finding.pk
    assert item.task.status == "DONE"


def test_report_csv_pdf_same_frozen_columns(grc_case, user_factory, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    report = report_for(grc_case, columns=["plan", "id", "owner"])
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer.first_name, reviewer.last_name = "Vera", "Lima"
    reviewer.save()
    report = reports.submit_report(report, grc_case[0], reviewer)
    frozen = report.snapshot
    risk = grc_case[-1]
    risk.refresh_from_db()
    risk.treatment_plan = "Later change"
    risk.save()
    report = reports.review_report(report, reviewer, approve=True)
    report = reports.generate_report(report)
    assert report.snapshot == frozen
    csv = report.csv_file.read().decode("utf-8-sig")
    assert csv.startswith("Mitigation plan;Risk ID;Risk owner")
    assert risk.code in csv and "RTI-" not in csv
    pdf = PdfReader(report.pdf_file.open("rb"))
    text = "".join(page.extract_text() for page in pdf.pages)
    assert "Later change" not in text
    assert "Mitigation plan" in text
    assert report.snapshot["columns"] == ["plan", "id", "owner"] and "headers" not in report.snapshot
    from core.forms import picker_label

    # The PDF is evidence: it names who prepared and validated it with their login.
    compact = "".join(text.split())
    for label in ("Prepared by", picker_label(grc_case[0]), "Validated by", "Vera Lima", reviewer.username):
        assert "".join(label.split()) in compact


def test_report_snapshot_keeps_raw_values_and_renders_in_the_reader_language(grc_case, client, user_factory):
    from django.utils import translation

    from governance.models import RiskStatus

    columns = ["event", "id", "status", "overdue", "next_review", "category"]
    report = report_for(grc_case, columns=columns, layout="TABLE")
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    with translation.override("en"):
        report = reports.submit_report(report, grc_case[0], reviewer)
    risk = grc_case[-1]
    risk.refresh_from_db()
    assert report.snapshot["schema"] == 2 and "headers" not in report.snapshot
    assert report.content_hash == reports.digest(report.snapshot)

    # Prepared by an English reader; reviewed by one who reads Portuguese.
    with translation.override("en"):
        english_category = str(risk.category)
    UserIdentity.objects.filter(user=reviewer).update(preferred_language="pt-br")
    client.force_login(reviewer)
    page = client.get(reverse("management:grc-report-detail", args=[report.pk])).content.decode()
    with translation.override("pt-br"):
        expected = [str(reports.RISK_COLUMNS[column]) for column in columns]
        expected += [str(RiskStatus(risk.status).label), translation.gettext("No")]
        # A built-in category is read in the reader's language too, not the preparer's.
        category = reports.rendered(report.snapshot)["rows"][0][-1]
        assert category == str(risk.category) != english_category
    for text in expected:
        assert f">{text}<" in page
    assert risk.next_review.strftime("%d/%m/%Y") in page
    assert risk.code in page and risk.institutional_id not in page


def test_report_snapshot_without_schema_renders_as_stored(grc_case, client):
    report = report_for(grc_case, columns=["id", "status"], layout="TABLE")
    report.snapshot = {
        "title": "Organizational program",
        "kind": "RISKS",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "as_of": "2026-01-31",
        "recipients": "Committee",
        "version": 1,
        "consolidated_at": "2026-01-31T10:00:00+00:00",
        "columns": ["id", "status"],
        "headers": ["Risk ID", "Status"],
        "rows": [["RTI-0001", "Status: Open"]],
        "layout": "TABLE",
    }
    report.state = "REVIEW"
    report.content_hash = reports.digest(report.snapshot)
    report.reviewer = grc_case[1]
    report.save()

    UserIdentity.objects.filter(user=grc_case[0]).update(preferred_language="pt-br")
    client.force_login(grc_case[0])
    page = client.get(reverse("management:grc-report-detail", args=[report.pk])).content.decode()
    assert ">Risk ID<" in page and ">Status: Open<" in page and ">RTI-0001<" in page
    text = "".join(
        pdf_page.extract_text() for pdf_page in PdfReader(BytesIO(reports.render_pdf(report.snapshot))).pages
    )
    assert "RTI-0001" in text and "Status: Open" in text


def test_report_snapshot_with_a_column_removed_since_still_renders(grc_case):
    snapshot = reports.build_snapshot(report_for(grc_case, columns=["id", "status"], layout="TABLE"))
    snapshot["columns"] = ["id", "retired-column"]
    assert reports.rendered(snapshot)["headers"][1] == "retired-column"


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
    snapshot = reports.rendered(reports.build_snapshot(report))
    assert snapshot["rows"][0][0] == "Not enough history"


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
    assert client.get(f"/api/v1/management/grc-reports/{report.pk}/preview/").status_code == 200


@pytest.mark.parametrize("value", ["abc", "1.5", "[1]"])
def test_report_submit_with_a_malformed_reviewer_is_a_client_error(grc_case, client, value):
    report = report_for(grc_case)
    client.force_login(grc_case[0])
    url = f"/api/v1/management/grc-reports/{report.pk}/submit/"
    assert client.post(url, {"reviewer": value}, content_type="application/json").status_code == 400
    for action in ("submit", "reassign"):
        page = reverse("management:grc-report-action", args=[report.pk, action])
        assert client.post(page, {"reviewer": value, "reason": "Away."}).status_code == 302
    report.refresh_from_db()
    assert report.state == "DRAFT"


def test_empty_risk_report_explains_the_inclusion_criterion(grc_case, client):
    from governance.models import GovernanceRisk

    report = report_for(grc_case)
    GovernanceRisk.objects.filter(pk=grc_case[-1].pk).update(
        institutionalized_at=timezone.now() + timedelta(days=5)
    )
    client.force_login(grc_case[0])
    page = client.get(reverse("management:grc-report-detail", args=[report.pk])).content.decode()
    assert "No risk included in organizational management by the base date." in page
    assert reverse("management:risk-list") + "?management_scope=departmental" in page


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


def test_task_gates_follow_the_submitted_treatment(grc_case, second_manager):
    from work.services import transition_task

    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    risk.external_decision_required = True
    risk.save()
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Mitigate",
        description="Fix configuration",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(ValidationError, match="external decision"):
        transition_task(task=task, actor=owner, action="start")
    ref = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="123", expected_on=timezone.localdate()
    )
    risks.return_treatment(
        ref,
        second_manager,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Authorized",
        document=pdf_upload(),
    )
    plan_execution(task=task)
    transition_task(task=task, actor=owner, action="start")
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS"
    risks.require_treatment(risk)  # Progress does not invalidate the decision.
    task.description = "New scope"
    task.save()
    with pytest.raises(ValidationError, match="external decision"):
        transition_task(task=task, actor=owner, action="done")


def test_treatment_gate_names_the_missing_step_on_the_risk_and_treatment_pages(
    grc_case, client, second_manager
):
    from governance.services.risks import risk_next_action

    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    risk.external_decision_required = True
    risk.save()
    client.force_login(owner)
    treatment = reverse("management:risk-treatment", args=[risk.pk])

    def gate():
        (issue,) = risks.treatment_issues(risk, show_reference=True)
        return issue.anchor, str(issue)

    assert gate() == (
        "treatment-send",
        "This treatment needs an approved external decision. Send it for decision.",
    )
    assert b'id="treatment-send" open' in client.get(treatment).content
    ref = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="P-77", expected_on=timezone.localdate()
    )
    assert gate()[0] == "treatment-referrals" and "protocol P-77" in gate()[1]
    risks.return_treatment(
        ref,
        second_manager,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Ok",
        document=pdf_upload(),
    )
    assert risks.treatment_issues(risk) == []
    risks.add_treatment_task(
        risk,
        owner,
        title="Mitigate",
        description="Fix configuration",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert gate()[0] == "treatment-send" and "changed after it was sent" in gate()[1]
    risk.status = "TREATING"
    action = risk_next_action(risk, can_act=True, show_reference=True)
    assert action["action"] == "Obtain the external decision before carrying out the treatment"
    assert action["pending"][0].url == treatment + "#treatment-send"
    risk.status = "OPEN"
    planning = risk_next_action(risk, {"state": "UNLINKED"}, can_act=True, show_reference=True)["pending"][0]
    assert planning.url.endswith("#risk-planning")


def test_treatment_page_offers_no_send_form_while_the_same_treatment_awaits_its_return(grc_case, client):
    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    risk.external_decision_required = True
    risk.save()
    client.force_login(owner)
    treatment = reverse("management:risk-treatment", args=[risk.pk])
    send_form = 'name="action" value="send"'
    assert send_form in client.get(treatment).text

    risks.send_treatment(
        risk, owner, authority="Governance committee", reference="P-9", expected_on=timezone.localdate()
    )
    page = client.get(treatment).text
    assert send_form not in page
    assert "A referral is already awaiting external return" in page

    # A treatment that changed after sending is not what the pending referral decides: send it again.
    risks.add_treatment_task(
        risk,
        owner,
        title="Mitigate",
        description="Fix configuration",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    page = client.get(treatment).text
    assert send_form in page
    assert "A referral is already awaiting external return" not in page


def test_closed_risk_offers_no_external_decision_and_refuses_it(grc_case, client):
    owner, _, _, _, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    treatment = reverse("management:risk-treatment", args=[risk.pk])
    client.force_login(owner)
    assert 'id="treatment-send"' in client.get(treatment).text

    type(risk).objects.filter(pk=risk.pk).update(status="CLOSED")
    page = client.get(treatment).text
    assert "Send for external decision" not in page and "Send it for decision" not in page
    with pytest.raises(ValidationError, match="closed risk is not sent"):
        risks.send_treatment(
            risk, owner, authority="Committee", reference="P-1", expected_on=timezone.localdate()
        )
    sent = client.post(
        treatment,
        {
            "action": "send",
            "authority": "Committee",
            "reference": "P-1",
            "sent_on": timezone.localdate(),
            "expected_on": timezone.localdate(),
        },
        follow=True,
    )
    assert "A closed risk is not sent for external decision." in sent.text
    assert not risk.referrals.exists()


def test_referral_reads_by_instance_and_protocol_and_is_found_in_the_trail(grc_case, client, user_factory):
    from core.models import AuditEvent

    owner, _, _, _, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    referral = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="P-77", expected_on=timezone.localdate()
    )
    assert str(referral) == "Governance committee · P-77"
    sent = AuditEvent.objects.get(action="WORKFLOW_TREATMENT_SENT", object_id=str(risk.pk))
    client.force_login(user_factory(role=Role.AUDITOR))

    # The protocol finds the referral's own events and the risk's event that sent it.
    found = client.get(reverse("management:audit-list"), {"q": "p-77"}).context["page"]
    assert {event.object_id for event in found} >= {str(referral.pk), str(risk.pk)}
    assert sent in found
    # The risk's event names the referral and leads to the events of the referral.
    detail = client.get(reverse("management:audit-detail", args=[sent.pk])).text
    assert "Governance committee · P-77" in detail
    assert f"object={referral.pk}" in detail.replace("&amp;", "&")
    # The referral is part of the history opened from the risk.
    risk_page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert f"object={referral.pk}" in risk_page.replace("&amp;", "&")


def test_risk_status_change_is_named_by_its_states_in_the_trail(grc_case, client, user_factory):
    from core.models import AuditEvent

    *_, risk = grc_case
    # An accepted risk is not treated, so the planning gate does not hold its status back.
    risk.response = "ACCEPT"
    risk.save()
    risk.status = "MONITORING"
    risk.save()
    event = AuditEvent.objects.filter(
        action="UPDATE", object_type="governance.governancerisk", object_id=str(risk.pk)
    ).latest("occurred_at")
    client.force_login(user_factory(role=Role.AUDITOR))

    label = "Status: Open → In monitoring"
    assert label in client.get(reverse("management:audit-list"), {"object": str(risk.pk)}).text
    assert label in client.get(reverse("management:audit-detail", args=[event.pk])).text


def test_control_assessments_and_their_findings_are_told_apart_by_campaign_in_the_trail(
    grc_case, client, user_factory
):
    from compliance.models import ComplianceFinding

    assessment = failed_assessment(grc_case)
    name = f"{assessment.program_control.control.code} · Confirmation"
    assert str(assessment) == name
    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert str(finding).endswith(" · Confirmation")
    client.force_login(user_factory(role=Role.AUDITOR))

    page = client.get(reverse("management:audit-list"), {"object": str(assessment.pk)}).text
    assert name in page and "ControlAssessment object" not in page
    # Its review moves read as status changes, not as a bare update.
    assert re.search(r"Status: [^<→]+ → [^<]+", page)


def test_referral_trail_reads_the_sent_treatment_as_fields(grc_case, client, user_factory):
    from core.models import AuditEvent

    owner, *_, risk = grc_case
    grant_work_management(owner)
    risks.add_treatment_task(
        risk,
        owner,
        title="Encrypt the backup copies",
        description="Protect the offline copies",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    referral = risks.send_treatment(
        risk, owner, authority="Committee", reference="P-9", expected_on=timezone.localdate()
    )
    created = AuditEvent.objects.get(
        action="CREATE", object_type="governance.risktreatmentreferral", object_id=str(referral.pk)
    )
    client.force_login(user_factory(role=Role.AUDITOR))
    detail = client.get(reverse("management:audit-detail", args=[created.pk])).text
    assert f"Treatment plan: {risk.treatment_plan}<br>" in detail
    assert re.search(r"Action: [^<]*Encrypt the backup copies — ", detail)
    assert '"response":' not in detail and "&quot;response&quot;" not in detail
    # The return document is named as such, apart from the sent one, and keeps its acronym.
    assert "Return document SHA-256" in detail

    # The trail tells what was sent: a later retitle or reassignment does not rewrite it.
    from html import escape

    from core.forms import person_label
    from work.models import Task

    other = user_factory(role=None)
    Task.objects.filter(risk_treatment_action__risk=risk).update(title="Renamed backup task", assignee=other)
    detail = client.get(reverse("management:audit-detail", args=[created.pk])).text
    assert f"Encrypt the backup copies — {escape(person_label(owner))}, due" in detail
    assert "Renamed backup task" not in detail and escape(person_label(other)) not in detail


def test_risk_history_includes_its_mitigation_and_its_completion(grc_case, client, user_factory):
    from work.services import transition_task

    owner, *_, risk = grc_case
    grant_work_management(owner)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Encrypt the backup copies",
        description="Protect the offline copies",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    transition_task(task=task, actor=owner, action="start")
    transition_task(task=task, actor=owner, action="done", justification="Done and checked.")
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text.replace("&amp;", "&")
    history = re.search(r'href="([^"]*/audit/\?[^"]*object=[^"]*)"', page)[1]
    assert f"object={task.pk}" in history and f"object={task.risk_treatment_action.pk}" in history
    assert "Status: In progress → Completed" in client.get(history).text


def test_risk_history_names_its_mitigation_in_the_readers_language(grc_case, client, user_factory):
    owner, *_, risk = grc_case
    grant_work_management(owner)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Encrypt the backup copies",
        description="Protect the offline copies",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert str(task.risk_treatment_action) == task.display_title
    reader = user_factory(role=Role.AUDITOR)
    UserIdentity.objects.filter(user=reader).update(preferred_language="pt-br")
    client.force_login(reader)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text.replace("&amp;", "&")
    history = re.search(r'href="([^"]*/audit/\?[^"]*object=[^"]*)"', page)[1]

    trail = client.get(history).text
    assert "object (" not in trail
    # The task is named as its own screen names it, not by the title stored in the installer's language.
    assert f"Mitigação do risco {risk.code}: Encrypt the backup copies" in trail
    assert f"Risk mitigation {risk.code}" not in trail


def test_mitigation_action_runs_from_its_risk_outside_the_planning_gate(grc_case, client):
    from work.services import transition_task

    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Encrypt the backup copies",
        description="Protect the offline copies",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert task.source_managed and task.source_type == "governance.risktreatmentaction"
    assert task.source_url == reverse("management:risk-treatment", kwargs={"pk": risk.pk})
    # No plan action link: the risk treatment is the context of the action.
    transition_task(task=task, actor=owner, action="start")
    transition_task(task=task, actor=owner, action="done", justification="Done and checked.")
    client.force_login(owner)
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).content.decode()
    assert "Encrypt the backup copies" in page and reverse("management:task-detail", args=[task.pk]) in page


def _mitigation_for_outsider(grc_case, unit, user_factory, **risk_changes):
    owner, *_, risk = grc_case
    grant_work_management(owner)
    for field, value in risk_changes.items():
        setattr(risk, field, value)
    risk.save()
    # Works tasks in the risk unit but has no governance scope to read the risk itself.
    assignee = user_factory(role=None)
    grant_work_management(assignee, unit=unit)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Replicate the database",
        description="Second site",
        assignee=assignee,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    return owner, assignee, risk, task


def test_external_rejection_is_named_and_asks_for_attention(grc_case, second_manager):
    owner, *_, risk = grc_case
    today = timezone.localdate()
    referral = risks.send_treatment(risk, owner, authority="Committee", reference="P-1", expected_on=today)
    risks.return_treatment(referral, second_manager, outcome="REJECTED", decided_on=today, notes="Not now")

    notice = Notification.objects.get(recipient=owner, dedup_key=f"risk-return:{referral.pk}")
    assert notice.display_title == f"External return on {risk.code}: rejected"
    assert notice.severity == NotificationSeverity.WARNING


def test_mitigation_outcome_quotes_the_action_in_the_reader_language(grc_case, unit, user_factory):
    from django.utils import translation

    from work.services import transition_task

    owner, assignee, risk, task = _mitigation_for_outsider(grc_case, unit, user_factory)
    transition_task(task=task, actor=assignee, action="start")
    transition_task(task=task, actor=assignee, action="done", justification="Done and checked.")

    notice = Notification.objects.get(recipient=owner, dedup_key__contains=":DONE:")
    with translation.override("pt-br"):
        # The title quotes the action in the reader's language; the note follows as written.
        assert notice.display_message == (
            f"Mitigação do risco {risk.code}: Replicate the database: Done and checked."
        )


def test_mitigation_assignee_is_told_and_reads_the_treatment_without_its_documents(
    grc_case, unit, user_factory, client
):
    from governance.templatetags.igovmanager import person_label

    owner, *_, risk = grc_case
    grant_work_management(owner)
    risks.send_treatment(
        risk, owner, authority="Committee", reference="P-SECRET", expected_on=timezone.localdate()
    )
    owner, assignee, risk, task = _mitigation_for_outsider(
        grc_case, unit, user_factory, external_decision_required=True
    )
    assert risk.code in task.title and "Replicate the database" in task.title
    action = task.risk_treatment_action
    notice = Notification.objects.get(
        recipient=assignee, dedup_key=f"governance:risk:{risk.pk}:action:{action.pk}:assigned"
    )
    assert notice.link == reverse("management:task-detail", args=[task.pk])

    client.force_login(assignee)
    url = reverse("management:risk-treatment", args=[risk.pk])
    page = client.get(url)
    assert page.status_code == 200
    content = page.content.decode()
    assert "Replicate the database" in content
    assert "P-SECRET" not in content and 'name="action"' not in content
    # The owner's next step is not theirs: they read what the work waits for.
    assert f"awaiting the external decision (risk owner: {person_label(owner)})" in content
    assert "Send the current treatment" not in content
    assert client.post(url, {"action": "cancel-task", "item": action.pk, "reason": "No."}).status_code == 403


def test_risk_owner_hears_when_a_mitigation_action_is_completed(grc_case, unit, user_factory):
    from work.services import transition_task

    owner, assignee, risk, task = _mitigation_for_outsider(grc_case, unit, user_factory)
    transition_task(task=task, actor=assignee, action="start")
    transition_task(task=task, actor=assignee, action="done", justification="Done and checked.")
    assert Notification.objects.filter(
        recipient=owner,
        dedup_key__startswith=f"governance:risk:{risk.pk}:action:{task.risk_treatment_action.pk}:DONE:",
        link=reverse("management:risk-treatment", args=[risk.pk]),
    ).exists()


def test_mitigation_completion_needs_a_note_that_reaches_the_risk_owner(grc_case, unit, user_factory, client):
    from django.contrib.messages import get_messages

    from work.services import transition_task

    def refused(response):
        return any(
            "Describe what was done to finish this action." in str(message)
            for message in get_messages(response.wsgi_request)
        )

    owner, assignee, risk, task = _mitigation_for_outsider(grc_case, unit, user_factory)
    transition_task(task=task, actor=assignee, action="start")
    client.force_login(assignee)
    finish = reverse("management:task-transition", args=[task.pk, "done"])
    detail = client.get(reverse("management:task-detail", args=[task.pk])).text
    assert f'action="{finish}?' in detail and "Completion note" in detail

    # Every way to finish the task meets the same rule: the page, the bulk action, the board, the API.
    assert refused(client.post(finish))
    assert refused(
        client.post(reverse("management:task-bulk"), {"action": "complete", "ids": [str(task.pk)]})
    )
    board = client.post(
        reverse("management:task-board-move", args=[task.pk]),
        {"action": "done", "version": task.updated_at.isoformat()},
    )
    assert refused(board)
    assert client.post(f"/api/v1/tasks/{task.pk}/done/").status_code == 400
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS"

    note = "Replicated to the second site; failover tested."
    response = client.post(
        f"/api/v1/tasks/{task.pk}/done/", {"justification": note}, content_type="application/json"
    )
    assert response.status_code == 200
    task.refresh_from_db()
    assert task.status == "DONE" and task.status_note == note
    notice = Notification.objects.get(
        recipient=owner,
        dedup_key__startswith=f"governance:risk:{risk.pk}:action:{task.risk_treatment_action.pk}:DONE:",
    )
    assert note in notice.message


def test_mitigation_finish_is_a_primary_action_with_a_required_note_and_optional_evidence(
    grc_case, unit, user_factory, client
):
    import re

    from work.models import TaskAttachment
    from work.services import transition_task

    _owner, assignee, _risk, task = _mitigation_for_outsider(grc_case, unit, user_factory)
    transition_task(task=task, actor=assignee, action="start")
    client.force_login(assignee)
    finish = reverse("management:task-transition", args=[task.pk, "done"])
    detail = client.get(reverse("management:task-detail", args=[task.pk])).text
    panel = detail.split('id="task-next-action"', 1)[1].split("</section>", 1)[0]
    assert finish in panel and "Finish" in panel
    assert re.search(r'<textarea[^>]*name="justification"[^>]*required', panel)
    assert 'name="evidence"' in panel and 'enctype="multipart/form-data"' in panel

    response = client.post(finish, {"justification": "Failover tested.", "evidence": pdf_upload()})
    assert response.status_code == 302
    task.refresh_from_db()
    assert task.status == "DONE"
    assert TaskAttachment.objects.filter(task=task, original_name="decision.pdf").exists()


def test_a_refused_finish_leaves_neither_the_evidence_row_nor_its_file(
    grc_case, unit, user_factory, client, settings, tmp_path, monkeypatch
):
    from django.core.exceptions import PermissionDenied

    from work.models import TaskAttachment
    from work.services import transition_task

    settings.MEDIA_ROOT = tmp_path
    _owner, assignee, _risk, task = _mitigation_for_outsider(grc_case, unit, user_factory)
    transition_task(task=task, actor=assignee, action="start")
    client.force_login(assignee)
    finish = reverse("management:task-transition", args=[task.pk, "done"])

    def stored_files():
        return [path for path in tmp_path.rglob("*") if path.is_file()]

    # Refused for the missing note after the evidence was stored.
    client.post(finish, {"justification": "", "evidence": pdf_upload()})
    task.refresh_from_db()
    assert task.status != "DONE"
    assert not TaskAttachment.objects.filter(task=task).exists() and not stored_files()

    # Any other refusal after the evidence is stored cleans up the same way.
    def refuse(**_):
        raise PermissionDenied

    monkeypatch.setattr("work.views.transition_task", refuse)
    assert client.post(finish, {"justification": "Done.", "evidence": pdf_upload()}).status_code == 403
    assert not TaskAttachment.objects.filter(task=task).exists() and not stored_files()


def test_mitigation_start_waiting_for_the_external_decision_names_the_risk_owner(
    grc_case, unit, user_factory
):
    from governance.templatetags.igovmanager import person_label
    from work.services import transition_task

    owner, assignee, risk, task = _mitigation_for_outsider(
        grc_case, unit, user_factory, external_decision_required=True
    )
    with pytest.raises(ValidationError) as refusal:
        transition_task(task=task, actor=assignee, action="start")
    assert refusal.value.messages == [
        f"The treatment of risk {risk.code} is awaiting the external decision (risk owner: {person_label(owner)})."
    ]


def test_mitigation_assignee_picker_offers_only_who_can_work_tasks_in_the_risk_unit(grc_case, user_factory):
    from governance.grc_forms import TreatmentTaskForm

    owner, *_, risk = grc_case
    grant_work_management(owner)
    owner.first_name, owner.last_name = "Rita", "Souza"
    owner.save()
    admin, outsider = user_factory(role=Role.ADMIN), user_factory(role=None)
    # A reader opens tasks but could never start the mitigation: neither offered nor accepted.
    reader = user_factory(role=Role.VIEWER)
    field = TreatmentTaskForm(risk=risk).fields["assignee"]
    assert owner in field.queryset
    assert not {admin, outsider, reader} & set(field.queryset)
    assert field.label_from_instance(owner) == f"Rita Souza ({owner.username})"
    with pytest.raises(ValidationError, match="work on tasks"):
        risks.add_treatment_task(
            risk,
            owner,
            title="Read only",
            description="",
            assignee=reader,
            due_date=timezone.localdate() + timedelta(days=5),
        )


def test_risk_detail_links_only_the_mitigation_tasks_the_reader_may_open(grc_case, client, user_factory):
    owner, *_, risk = grc_case
    grant_work_management(owner)
    task = risks.add_treatment_task(
        risk,
        owner,
        title="Encrypt the backup copies",
        description="Protect the offline copies",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:risk-detail", args=[risk.pk])).content.decode()
    assert "Encrypt the backup copies" in page
    assert reverse("management:task-detail", args=[task.pk]) not in page


def test_risk_closure_ignores_cancelled_treatment_tasks(grc_case):
    from governance.models import RiskAssessmentDecision
    from governance.services.risks import record_risk_snapshot
    from work.services import transition_task

    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    pending_task = risks.add_treatment_task(
        risk,
        owner,
        title="Adjust configuration",
        description="Fix configuration",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    cancelled_task = risks.add_treatment_task(
        risk,
        owner,
        title="Discontinued action",
        description="Stop following this path",
        assignee=owner,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    # The risk owns its mitigation actions: they are cancelled on the treatment page.
    with pytest.raises(ValidationError, match="source module"):
        transition_task(task=cancelled_task, actor=owner, action="cancel", justification="Action replaced.")
    risks.cancel_treatment_task(
        risk, owner, action=cancelled_task.risk_treatment_action, reason="Action replaced."
    )

    risk.status = "CLOSED"
    with pytest.raises(ValidationError, match="mitigation"):
        record_risk_snapshot(risk, owner, rationale="Risk mitigated.")

    plan_execution(task=pending_task)
    transition_task(task=pending_task, actor=owner, action="done", justification="Done and checked.")
    risk.status = "CLOSED"
    closure = record_risk_snapshot(
        risk,
        owner,
        rationale="Risk mitigated; a cancelled action does not block closure.",
    )
    assert closure.decision == RiskAssessmentDecision.CLOSURE
    # Finished actions are not cancelled again, and a closed risk takes no new ones.
    with pytest.raises(ValidationError, match="already finished"):
        risks.cancel_treatment_task(
            risk, owner, action=pending_task.risk_treatment_action, reason="Too late."
        )
    risk.save()
    with pytest.raises(ValidationError, match="closed risk"):
        risks.add_treatment_task(
            risk,
            owner,
            title="After closure",
            description="",
            assignee=owner,
            due_date=timezone.localdate() + timedelta(days=5),
        )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_mitigation_actions_lock_the_task_graph_first(grc_case, second_manager):
    from governance.services.risks import (
        approve_risk_acceptance,
        assess_risk,
        return_risk_acceptance,
        start_monitoring,
    )
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    # transition_task locks the graph, then the task, then its risk: any other order deadlocks.
    owner, _, _, _, risk = grc_case
    grant_work_management(owner)
    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK):
        task = risks.add_treatment_task(
            risk,
            owner,
            title="Adjust configuration",
            description="Fix configuration",
            assignee=owner,
            due_date=timezone.localdate() + timedelta(days=5),
        )
    with advisory_lock_before_rows("work_task", GRAPH_LOCK):
        risks.cancel_treatment_task(risk, owner, action=task.risk_treatment_action, reason="Replaced.")
    # Referrals close their follow-up tasks: sending, replacing and returning lock the graph first too.
    today = timezone.localdate()
    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK):
        risks.send_treatment(risk, owner, authority="Committee", reference="P-1", expected_on=today)
    risk.treatment_plan = "Broader scope"
    risk.save()
    with advisory_lock_before_rows("governance_risktreatmentreferral", GRAPH_LOCK):
        second = risks.send_treatment(risk, owner, authority="Committee", reference="P-2", expected_on=today)
        risks.return_treatment(second, second_manager, outcome="RETURNED", decided_on=today, notes="Adjust")
    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK):
        assess_risk(risk, owner, rationale="Lower impact after the actions.", residual_impact=2)
    # Accepting above appetite opens the second-line task; returning or approving it locks the graph
    # first, as the decision on the same row does.
    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK):
        assess_risk(
            risk,
            owner,
            rationale="Treating costs more.",
            response="ACCEPT",
            residual_probability=3,
            residual_impact=3,
            accepted_until=today + timedelta(days=30),
        )
        with graph_before_audit():
            return_risk_acceptance(risk, second_manager, reason="Treat it instead.")
        # The owner answers the return; only then is the acceptance the second line's again.
        assess_risk(
            risk,
            owner,
            rationale="Longer validity.",
            accepted_until=today + timedelta(days=45),
        )
        approve_risk_acceptance(risk, second_manager)
    # Including risks by hand ("Include selected" loops over several) takes the graph first too.
    from django.db import transaction

    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK), transaction.atomic():
        risks.institutionalize(risk, owner)
    # The approved acceptance moves to monitoring on the same order: graph, then the risk row and the trail.
    risk.refresh_from_db()
    with advisory_lock_before_rows("governance_governancerisk", GRAPH_LOCK), graph_before_audit():
        start_monitoring(risk, owner)


def test_shared_origin_grants_risk_visibility_without_foreign_documents(
    grc_case, other_unit, user_factory, client, second_manager
):
    from compliance.models import ComplianceFinding
    from compliance.services.findings import set_finding_risks

    owner, _, _, _, risk = grc_case
    a = failed_assessment(grc_case)
    risk.refresh_from_db()
    local_program = ComplianceProgram.objects.create(
        code="LOCAL-GRC", name="Local compliance", unit=other_unit
    )
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    from compliance.models import ExternalAuditEngagement, ExternalAuditReport

    engagement = ExternalAuditEngagement.objects.create(
        program=local_program,
        reference="LOCAL",
        title="Local audit",
        audit_firm="Audit firm",
        scope="Local",
        starts_on=timezone.localdate(),
        registered_by=owner,
    )
    external = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=local_program,
        reference="REL",
        title="Report",
        issuer="Audit firm",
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
        title="Local origin",
        description="Failure",
        owner=viewer,
    )
    admissions = Notification.objects.filter(dedup_key__startswith=f"risk-institutional:{risk.pk}:").count()
    set_finding_risks(local, owner, [risk])
    assert (
        Notification.objects.filter(dedup_key__startswith=f"risk-institutional:{risk.pk}:").count()
        == admissions
    )
    assert risks.visible_risks(viewer).filter(pk=risk.pk).exists()
    risk.external_decision_required = True
    risk.save()
    ref = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="RESTRITO", expected_on=timezone.localdate()
    )
    # A pending decision is announced to the reader as what the treatment waits for, without its protocol.
    client.force_login(viewer)
    for name in ("management:risk-detail", "management:risk-treatment"):
        page = client.get(reverse(name, args=[risk.pk])).text
        assert f"The treatment of risk {risk.code} is awaiting the external decision" in page
        assert "RESTRITO" not in page
    client.force_login(owner)
    assert "protocol RESTRITO" in client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    risks.return_treatment(
        ref,
        second_manager,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Restricted guidance",
        document=pdf_upload(),
    )
    client.force_login(viewer)
    assert client.get(reverse("management:risk-detail", args=[risk.pk])).status_code == 200
    page = client.get(reverse("management:risk-treatment", args=[risk.pk]))
    assert "Restricted guidance" not in page.text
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
        "\n".join(f"Step {i:03d}: check permissions and record complete evidence." for i in range(160))
        + "\n" * 160
        + " END-OF-PLAN"
    )
    risk.observations = "Full final observation."
    risk.save()
    snapshot = reports.build_snapshot(report)
    pdf = PdfReader(BytesIO(reports.render_pdf(snapshot)))
    text = "".join(page.extract_text() for page in pdf.pages)
    assert len(pdf.pages) > 1
    compact = "".join(text.split())
    assert "END-OF-PLAN" in compact
    assert all(f"Step{i:03d}:" in compact for i in range(160))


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
        rationale="Fix execution",
        owner=grc_case[0],
        title="Apply correction",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    assert item.action.finding_id == finding.pk
    with pytest.raises(ValidationError):
        decide_disposition(finding, grc_case[0], decision="KEEP", rationale="Do not duplicate")
    rta = create_rta(a, grc_case[0])
    generate_report(rta)
    rta.refresh_from_db()
    assert rta.status == "READY"
    text = "".join(p.extract_text() for p in PdfReader(rta.file.open("rb")).pages)
    assert "Expected result" in text and "Confirmed failure" in text


def test_report_api_rejects_unknown_and_invalid_parameters(grc_case, client):
    report = report_for(grc_case)
    client.force_login(grc_case[0])
    endpoint = f"/api/v1/management/grc-reports/{report.pk}/"
    for payload in [
        {"columns": []},
        {"columns": ["private"]},
        {"filters": {"unit": "invalid"}},
        {"secret": "invalid"},
    ]:
        assert client.patch(endpoint, payload, content_type="application/json").status_code == 400
    profile = client.post(
        "/api/v1/management/report-profiles/",
        {
            "program": str(report.program_id),
            "name": "Committee quarterly",
            "recipients": "Governance committee",
            "columns": reports.DEFAULT_COLUMNS,
        },
        content_type="application/json",
    )
    assert profile.status_code == 201, profile.content


def test_external_planning_decision_is_recorded_by_a_manager_other_than_its_author(
    user_factory, unit, tmp_path, settings
):
    from governance.models import PlanningFoundationRevision, PlanningMode, PlanningPrinciple
    from governance.services.planning import decide_work_plan, submit_work_plan
    from governance.services.planning_workspace import recorders
    from tests.support.planning import _cycle, _institutional_context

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
        ict_mission="Enable the institutional objectives with IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Workshops",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=owner,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="VALOR",
        title="Public value",
        description="Prioritize results",
        source="Strategy",
    )
    _institutional_context(foundation, owner, reviewer)
    eligible = recorders(owner, cycle, cycle.preparation_body)
    assert reviewer in eligible and owner not in eligible
    with pytest.raises(ValidationError, match="differ from the submitter"):
        submit_work_plan(foundation, owner, owner)
    submit_work_plan(foundation, owner, reviewer)
    kwargs = {
        "outcome": "APPROVED",
        "reference": "COMMITTEE-1",
        "decided_on": today,
        "opinion": "Deliberation received externally",
    }
    with pytest.raises(ValidationError, match="PDF"):
        decide_work_plan(foundation, reviewer, evidence_url="https://example.org/decision", **kwargs)
    decide_work_plan(foundation, reviewer, upload=pdf_upload(), **kwargs)
    decision = foundation.decisions.get()
    assert decision.external and decision.submitted_by_id == owner.pk
    assert decision.recorded_by_id == reviewer.pk
    assert decision.evidence_sha256


def test_manual_and_recurring_assessments_exclude_unapproved_procedures(grc_case):
    from compliance.services.workflow import schedule_compliance_work

    owner, reviewer, baseline, test, _ = grc_case
    ControlTest.objects.filter(pk=test.pk).update(approved_revision=None)
    from compliance.services.workflow import cancel_campaign

    campaign = start_campaign(
        program=baseline.program,
        name="Manual",
        actor=owner,
        reviewer=reviewer,
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=2),
    )
    assert not campaign.assessments.get().test_runs.exists()
    cancel_campaign(campaign, owner, reason="Exercise the recurring path")
    # Activation leaves scheduling to the baseline's schedule step; make the control due now.
    type(test.program_control).objects.filter(pk=test.program_control_id).update(
        next_due=timezone.localdate()
    )
    assert schedule_compliance_work()["created"] == 1
    recurrence = baseline.program.campaigns.exclude(pk=campaign.pk).get()
    assert not recurrence.assessments.get().test_runs.exists()


def test_legacy_flag_does_not_authorize_new_measurement_and_report_keeps_result(unit, user_factory):
    from governance.models import IndicatorMeasurement, PerformanceIndicator, Service
    from governance.services.oversight import approve_measurement, submit_measurement

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(name="Portal", service_type="BUSINESS", description="Portal", unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="DISP-GRC",
        name="Availability",
        description="Monthly availability",
        owner=owner,
        unit=unit,
        service=service,
        unit_of_measure=ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        management_level="OPERATIONAL",
        nature="OUTPUT",
        direction="AT_LEAST",
        target_value=99,
        periodicity="MONTHLY",
        calculation_method="Available hours / total",
    )
    today = timezone.localdate()
    # A historical marker must not authorize new execution.
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today.replace(day=1),
        period_end=today,
        actual_value=98,
        measured_by=owner,
        legacy_unplanned=True,
    )
    from tests.support.planning_helpers import plan_execution

    with pytest.raises(ValidationError):
        submit_measurement(measurement, owner, reviewer)
    plan_execution(indicator=indicator)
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
    snapshot = reports.rendered(reports.build_snapshot(report))
    assert snapshot["rows"][0][0] == "Indicator"
    assert snapshot["rows"][0][-1] == "98"
    report = reports.submit_report(report, owner, reviewer)
    request = Notification.objects.get(
        recipient=reviewer, dedup_key__startswith=f"grc-report-review:{report.pk}:"
    )
    assert reports.review_report(report, reviewer, approve=True).state == "VALIDATED"
    request.refresh_from_db()
    assert request.read_at


def test_performance_report_leaves_out_planning_measurements_restricted_from_the_preparer(unit, user_factory):
    """G07: the snapshot applies the same measurement visibility as the indicator pages."""
    from decimal import Decimal

    from governance.models import (
        Contract,
        ICTPlanKind,
        IndicatorMeasurement,
        PerformanceIndicator,
        PlanningIndicatorCommitment,
        PlanningMode,
        PlanningVisibility,
        Supplier,
    )
    from governance.services.planning import set_planning_indicator_measurement, submit_plan_revision
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _decision,
        _revision,
        _strategic_content,
    )

    manager = user_factory(superuser=True, username="plan.manager")
    approver = user_factory(superuser=True, username="plan.approver")
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, unit=unit, suffix="GRC")
    RoleAssignment.objects.create(user=manager, role_id=Role.CONTRACT_INSPECTOR, unit=unit)
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, commitment = _strategic_content(revision, manager)
    contract = Contract.objects.create(
        number="77",
        year=2026,
        object="Measured service",
        supplier=Supplier.objects.create(legal_name="S"),
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="IND-RESTRICTED-GRC",
        name="Restricted contract indicator",
        description="d",
        unit=unit,
        owner=manager,
        contract=contract,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level="STRATEGIC",
        nature="INPUT",
        direction="AT_LEAST",
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="c",
    )
    restricted = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=objective,
        indicator=indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95"),
        target_date=revision.end_date,
        visibility=PlanningVisibility.RESTRICTED,
    )
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-GRC"))
    period = revision.monitoring_periods.order_by("period_start").first()
    link = set_planning_indicator_measurement(
        period, manager, commitment=restricted, actual_value=Decimal("12.3456"), narrative="Restricted."
    )
    IndicatorMeasurement.objects.filter(pk=link.measurement_id).update(
        state="APPROVED", approved_by=approver, approved_at=timezone.now()
    )

    def rows_for(preparer):
        report = GRCReport(
            unit=unit,
            kind="PERFORMANCE",
            cadence="QUARTERLY",
            period_start=period.period_start,
            period_end=period.period_end,
            as_of=timezone.localdate(),
            columns=list(reports.PERFORMANCE_COLUMNS),
            filters={},
            layout="AUTO",
            created_by=preparer,
        )
        return [
            row for row in reports.build_snapshot(report)["rows"] if "IND-RESTRICTED-GRC" in map(str, row)
        ]

    # A unit governance + compliance manager outside the planning team.
    preparer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=preparer, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    assert reports.can_report(preparer, kind="PERFORMANCE", unit_id=unit.pk)
    assert not rows_for(preparer)
    # The planning team still reports it.
    assert rows_for(manager)
    # A measurement outside the planning stays in the report of a preparer without indicator access.
    from core.models import AccessRole, Capability

    IndicatorMeasurement.objects.filter(pk=link.measurement_id).update(source_monitoring_period=None)
    exporter = AccessRole.objects.create(code="GRC_EXPORT_ONLY", name="GRC export only")
    exporter.capabilities.add(
        *Capability.objects.filter(pk__in=["governance.strategy.read", "governance.strategy.export"])
    )
    plain = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=plain, role=exporter, unit=unit)
    assert reports.can_report(plain, kind="PERFORMANCE", unit_id=unit.pk)
    assert rows_for(plain)


def test_report_profile_can_be_configured_and_paused(grc_case, client):
    from governance.models import GRCReportProfile

    owner = grc_case[0]
    profile = GRCReportProfile.objects.create(
        program=RiskManagementProgram.objects.get(code="RISCOS-TI"),
        name="Committee",
        owner=owner,
        columns=reports.DEFAULT_COLUMNS,
    )
    client.force_login(owner)
    url = reverse("management:grc-profile-edit", args=[profile.pk])
    assert client.get(url).status_code == 200
    response = client.post(
        url,
        {
            "name": "Committee annual",
            "kind": "RISKS",
            "cadence": "ANNUAL",
            "recipients": "Governance committee",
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
    assert client.get(f"/api/v1/management/grc-reports/{report.pk}/file/?format=PDF").status_code == 404
    successor = reports.revise_report(report, grc_case[0])
    assert successor.predecessor_id == report.pk and successor.version == 2
    assert successor.state == "DRAFT" and not successor.pdf_file
    report.columns = ["id"]
    with pytest.raises(ValidationError):
        report.save()


def test_report_in_review_is_reassigned_when_the_reviewer_leaves(grc_case, user_factory, client):
    from work.models import Task

    drafter = grc_case[0]
    report = report_for(grc_case)
    gone, replacement = user_factory(role=Role.GOVERNANCE_MANAGER), user_factory(role=Role.GOVERNANCE_MANAGER)
    report = reports.submit_report(report, drafter, gone)
    RoleAssignment.objects.filter(user=gone).delete()  # The reviewer lost the central scope.
    with pytest.raises(PermissionDenied):
        reports.review_report(report, gone, approve=True)

    client.force_login(drafter)
    page = client.get(reverse("management:grc-report-detail", args=[report.pk])).content.decode()
    assert "'reassign'" in page or "/reassign/" in page
    client.post(
        reverse("management:grc-report-action", args=[report.pk, "reassign"]),
        {"reviewer": replacement.pk, "reason": "The reviewer left the organization."},
    )
    report.refresh_from_db()
    assert report.reviewer_id == replacement.pk
    assert Task.objects.get(source_object_id=str(report.pk), status="TODO").assignee_id == replacement.pk
    assert reports.review_report(report, replacement, approve=True).state == "VALIDATED"


def test_auditor_downloads_evidence_and_the_reader_is_told_why_not(
    grc_case, user_factory, client, tmp_path, settings
):
    from django.core.files.base import ContentFile

    from compliance.models import EvidenceArtifact, EvidenceKind
    from tests.support.client import institutional_url

    settings.MEDIA_ROOT = tmp_path
    assessment = failed_assessment(grc_case)
    # bulk_create skips the attach guard: the evidence was attached before the approval.
    [evidence] = EvidenceArtifact.objects.bulk_create(
        [
            EvidenceArtifact(
                program=assessment.campaign.program,
                assessment=assessment,
                kind=EvidenceKind.FILE,
                title="Proof",
                file=ContentFile(b"%PDF-1.4 proof", name="proof.pdf"),
                original_name="proof.pdf",
                mime_type="application/pdf",
                uploaded_by=grc_case[0],
            )
        ]
    )
    download = reverse("compliance:evidence-download", args=[evidence.pk])
    pages = [
        institutional_url(reverse("compliance:evidence-list")),
        reverse("compliance:assessment-detail", args=[assessment.pk]),
    ]
    client.force_login(user_factory(role=Role.AUDITOR))
    assert client.get(download).status_code == 200
    assert all(download in client.get(page).text for page in pages)
    client.force_login(user_factory(role=Role.VIEWER))
    refused = client.get(download)
    assert refused.status_code == 403
    assert "downloading its files requires permission to export compliance records" in refused.text
    assert not any(download in client.get(page).text for page in pages)


def test_rta_export_is_offered_only_to_who_can_export(grc_case, user_factory, client):
    assessment = failed_assessment(grc_case)
    rta = reverse("compliance:assessment-rta", args=[assessment.pk])
    page = reverse("compliance:assessment-detail", args=[assessment.pk])
    client.force_login(user_factory(role=Role.AUDITOR))
    assert rta in client.get(page).text
    client.force_login(user_factory(role=Role.VIEWER))
    assert rta not in client.get(page).text


def test_validated_report_reaches_the_third_line_but_its_draft_does_not(
    grc_case, user_factory, client, tmp_path, settings
):
    settings.MEDIA_ROOT = tmp_path
    report = report_for(grc_case)
    detail = reverse("management:grc-report-detail", args=[report.pk])
    auditor = user_factory(role=Role.AUDITOR)
    client.force_login(auditor)
    listing = client.get(reverse("management:grc-report-list")).text
    assert detail not in listing
    assert "Governance managers prepare these reports." in listing
    assert client.get(detail).status_code == 403
    api = f"/api/v1/management/grc-reports/{report.pk}/"
    assert client.get(api).status_code == 404
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    report = reports.submit_report(report, grc_case[0], reviewer)
    reports.generate_report(reports.review_report(report, reviewer, approve=True))
    assert client.get(api).status_code == 200
    assert client.get(api + "preview/").status_code == 200
    assert str(report.pk) in str(client.get("/api/v1/management/grc-reports/").json())
    assert (
        client.patch(api, {"recipients": "Not permitted"}, content_type="application/json").status_code == 404
    )
    for action in ("review", "new-version", "communication"):
        assert client.post(api + action + "/", {}, content_type="application/json").status_code in {400, 404}
    assert detail in client.get(reverse("management:grc-report-list")).text
    page = client.get(detail).text
    assert reverse("management:grc-report-action", args=[report.pk, "revise"]) not in page
    assert reverse("management:grc-report-action", args=[report.pk, "correspondence"]) not in page
    for file_format in ("PDF", "CSV"):
        url = reverse("management:grc-report-download", args=[report.pk, file_format])
        assert url in page and client.get(url).status_code == 200
        assert client.get(api + f"file/?format={file_format}").status_code == 200
    from tests.support.access_tokens import mcp_key, rpc

    _, raw = mcp_key(auditor)
    result = rpc(
        client,
        raw,
        "tools/call",
        {
            "name": "get",
            "arguments": {"path": f"management/grc-reports/{report.pk}/file", "query": {"format": "CSV"}},
        },
    ).json()["result"]
    assert not result["isError"]
    assert result["content"][1]["resource"]["mimeType"] == "text/csv"


@pytest.mark.parametrize("role", [Role.AUDITOR, Role.GOVERNANCE_MANAGER])
def test_risk_program_api_reads_like_the_page_for_scoped_readers(client, unit, user_factory, role):
    reader = user_factory(role=role, unit=unit)
    client.force_login(reader)
    assert client.get(reverse("management:risk-program")).status_code == 200
    response = client.get("/api/v1/management/risks/program/")
    assert response.status_code == 200, response.content
    assert response.json()["count"] >= 1


@pytest.mark.parametrize("route", ["management:risk-program", "management:grc-report-list"])
def test_risk_workspaces_require_their_navigation_read_permission(client, unit, user_factory, route):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    assert client.get(reverse(route)).status_code == 403


def test_restricted_referrals_are_listed_without_protocol_or_documents(
    grc_case, user_factory, client, tmp_path, settings, second_manager
):
    settings.MEDIA_ROOT = tmp_path
    owner, *_, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    referral = risks.send_treatment(
        risk,
        owner,
        authority="Governance committee",
        reference="PROT-RESTRICTED",
        expected_on=timezone.localdate(),
    )
    risks.return_treatment(
        referral,
        second_manager,
        outcome="APPROVED",
        decided_on=timezone.localdate(),
        notes="Restricted guidance",
        document=pdf_upload(),
    )
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    assert "Governance committee" in page and "Approved" in page and "· decided on" in page
    assert "No registered referrals." not in page
    for restricted in (
        "PROT-RESTRICTED",
        "Restricted guidance",
        reverse("management:risk-referral-download", args=[referral.pk]),
    ):
        assert restricted not in page


def test_validated_report_with_decision_references_stays_with_who_prepares_it(grc_case, user_factory, client):
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)

    def validated(columns):
        report = reports.submit_report(report_for(grc_case, columns=columns), grc_case[0], reviewer)
        return reports.review_report(report, reviewer, approve=True)

    restricted, readable = validated(["id", "decision"]), validated(["id", "status"])
    # Referral protocols stay with the risk managers, also inside a frozen report.
    for reader in (user_factory(role=Role.AUDITOR), user_factory(role=Role.VIEWER)):
        client.force_login(reader)
        listing = client.get(reverse("management:grc-report-list")).text
        refused = client.get(reverse("management:grc-report-detail", args=[restricted.pk]))
        assert refused.status_code == 403 and "restricted decision references" in refused.text
        assert "Ask whoever prepared it for a version without the decision reference column." in refused.text
        assert (
            client.get(reverse("management:grc-report-download", args=[restricted.pk, "CSV"])).status_code
            == 403
        )
        assert reverse("management:grc-report-detail", args=[restricted.pk]) not in listing
        assert reverse("management:grc-report-detail", args=[readable.pk]) in listing
        assert client.get(reverse("management:grc-report-detail", args=[readable.pk])).status_code == 200
        for suffix in ("", "preview/", "file/"):
            assert client.get(f"/api/v1/management/grc-reports/{restricted.pk}/{suffix}").status_code == 404
        assert client.get(f"/api/v1/management/grc-reports/{readable.pk}/").status_code == 200
    client.force_login(reviewer)
    assert client.get(reverse("management:grc-report-detail", args=[restricted.pk])).status_code == 200


def test_approval_without_its_pdf_is_flagged_on_the_document_of_the_reopened_referral(
    grc_case, client, second_manager
):
    owner, *_, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="Governance committee", reference="P-14", expected_on=timezone.localdate()
    )
    client.force_login(second_manager)
    response = client.post(
        reverse("management:risk-treatment", args=[risk.pk]),
        {
            "action": "return",
            "referral": str(referral.pk),
            "outcome": "APPROVED",
            "decided_on": timezone.localdate().isoformat(),
            "notes": "Approved as sent",
        },
    )
    assert response.status_code == 200
    assert "document" in response.context["return_form"].errors
    assert f'id="referral-return-{referral.pk}" open' in response.text
    assert "required if Approved" in response.text


def test_resending_or_closing_replaces_pending_referrals_of_an_earlier_treatment(grc_case):
    from core.models import AuditEvent
    from governance.services.risks import record_risk_snapshot
    from work.models import Task, TaskStatus

    owner, *_, risk = grc_case
    today = timezone.localdate()
    first = risks.send_treatment(risk, owner, authority="Committee", reference="P-1", expected_on=today)
    risks.schedule_referral_followups()
    followup = Task.objects.get(source_key=f"governance.risktreatmentreferral:{first.pk}:grc-pending")
    risk.treatment_plan = "Broader scope"
    risk.save()
    second = risks.send_treatment(risk, owner, authority="Committee", reference="P-2", expected_on=today)
    first.refresh_from_db()
    followup.refresh_from_db()
    assert first.outcome == "SUPERSEDED" and followup.status == TaskStatus.CANCELLED
    assert AuditEvent.objects.filter(
        action="WORKFLOW_TREATMENT_SUPERSEDED", object_id=str(risk.pk), metadata__referral=str(first.pk)
    ).exists()

    risk.treatment_plan = "Narrower scope"
    risk.save()
    risk.status = "CLOSED"
    record_risk_snapshot(risk, owner, rationale="Risk mitigated.")
    second.refresh_from_db()
    assert second.outcome == "SUPERSEDED"


def test_closing_a_risk_stops_chasing_its_pending_referral(grc_case, client, second_manager):
    from governance.models import GovernanceRisk
    from governance.services.risks import record_risk_snapshot
    from work.models import Task, TaskStatus

    owner, *_, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="Committee", reference="P-5", expected_on=timezone.localdate()
    )
    risks.schedule_referral_followups()
    followup = Task.objects.get(source_key=f"governance.risktreatmentreferral:{referral.pk}:grc-pending")
    GovernanceRisk.objects.filter(pk=risk.pk).update(status="CLOSED")
    risk.status = "CLOSED"
    record_risk_snapshot(risk, owner, rationale="Risk mitigated.")
    followup.refresh_from_db()
    referral.refresh_from_db()
    assert followup.status == TaskStatus.CANCELLED and referral.outcome == "PENDING"
    client.force_login(second_manager)
    assert "Register return" in client.get(reverse("management:risk-treatment", args=[risk.pk])).text


def test_referral_followups_skip_closed_risks(grc_case):
    from governance.models import GovernanceRisk

    owner, *_, risk = grc_case
    risks.send_treatment(
        risk, owner, authority="Committee", reference="P-9", expected_on=timezone.localdate()
    )
    GovernanceRisk.objects.filter(pk=risk.pk).update(status="CLOSED")
    assert risks.schedule_referral_followups() == 0


def test_overdue_external_return_goes_to_the_risk_managers_who_can_record_it(
    grc_case, client, second_manager
):
    from core.forms import person_label
    from work.models import Task

    owner, *_, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="Committee", reference="P-7", expected_on=timezone.localdate()
    )
    risks.schedule_referral_followups()
    task = Task.objects.get(source_key=f"governance.risktreatmentreferral:{referral.pk}:grc-pending")
    assert (task.assignee_id, task.kind, task.required_capability_id) == (
        None,
        "REVIEW",
        "governance.strategy.update",
    )
    recorder = person_label(second_manager)
    assert recorder in str(task.description) and person_label(owner) not in str(task.description)
    notified = Notification.objects.filter(dedup_key__startswith=f"risk-return-due:{referral.pk}:")
    recipients = [item.recipient for item in notified]
    assert second_manager in recipients and owner not in recipients
    risks.schedule_referral_followups()
    assert notified.count() == len(recipients)
    # The sender reads who records the return; the recorders find it on the risk list.
    client.force_login(owner)
    assert recorder in client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    focus = reverse("management:risk-list") + "?focus=return_pending"
    assert not client.get(focus).context["page"]
    client.force_login(second_manager)
    assert {item.pk for item in client.get(focus).context["page"]} == {risk.pk}


def test_referral_followup_task_names_the_risk_not_the_restricted_protocol(unit, user_factory):
    """G19: risk readers see the follow-up task; the protocol stays with the risk managers."""
    from work.models import Task
    from work.permissions import can_view_task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    risks.send_treatment(
        risk, owner, authority="Board", reference="PROTO-SECRET-4711", expected_on=timezone.localdate()
    )
    risks.schedule_referral_followups()
    reader = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=reader, role_id=Role.PROJECT_MANAGER, unit=unit)
    task = Task.objects.get(source_type="governance.risktreatmentreferral")
    assert can_view_task(reader, task)
    assert "PROTO-SECRET-4711" not in str(task.title) and risk.code in str(task.title)


def test_treatment_page_warns_that_new_actions_need_a_new_referral_and_shows_replaced_ones(grc_case, client):
    owner, *_, risk = grc_case
    risk.external_decision_required = True
    risk.save()
    client.force_login(owner)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    # Explain renewal before the first referral as well as while one is pending.
    assert "Before executing the treatment" in page
    assert "If it has already been sent, submit it again" in page
    assert page.index("treatment-change-warning") < page.index('name="action" value="task"')
    today = timezone.localdate()
    risks.send_treatment(risk, owner, authority="Committee", reference="P-1", expected_on=today)
    client.force_login(owner)
    url = reverse("management:risk-treatment", args=[risk.pk])
    assert "If it has already been sent, submit it again" in client.get(url).text
    risk.treatment_plan = "Broader scope"
    risk.save()
    risks.send_treatment(risk, owner, authority="Committee", reference="P-2", expected_on=today)
    replaced = client.get(url).text.split(f"Committee · {record_code('P-1')}")[1].split("</article>")[0]
    assert "Replaced" in replaced and "Register return" not in replaced


@pytest.mark.parametrize("route", ["risk-edit", "risk-treatment"])
@pytest.mark.parametrize("requirement", ["none", "explicit", "escalation", "approved"])
def test_treatment_change_warning_follows_external_decision_requirement(
    grc_case, client, second_manager, route, requirement
):
    from governance.models import RiskPolicy

    owner, *_, risk = grc_case
    risk.external_decision_required = requirement in {"explicit", "approved"}
    if requirement == "escalation":
        risk.residual_probability = 5
        risk.residual_impact = 5
    risk.save()
    assert RiskPolicy.current() is not None
    if requirement == "approved":
        referral = risks.send_treatment(
            risk, owner, authority="Committee", reference="APPROVED", expected_on=timezone.localdate()
        )
        risks.return_treatment(
            referral,
            second_manager,
            outcome="APPROVED",
            decided_on=timezone.localdate(),
            notes="Approved treatment",
            document=pdf_upload(),
        )
    client.force_login(owner)
    response = client.get(reverse(f"management:{route}", args=[risk.pk]))
    assert response.status_code == 200
    warning = "Changes to the treatment or its actions require an external decision"
    assert (warning in response.text) == (requirement != "none")
    if route == "risk-treatment":
        assert ('aria-describedby="treatment-change-warning"' in response.text) == (requirement != "none")


def test_closed_risk_offers_no_mitigation_or_demand_but_can_be_reopened(grc_case, client):
    from governance.models import GovernanceRisk

    owner, *_, risk = grc_case
    client.force_login(owner)
    detail = reverse("management:risk-detail", args=[risk.pk])
    treatment = reverse("management:risk-treatment", args=[risk.pk])
    edit = reverse("management:risk-edit", args=[risk.pk])
    page = client.get(detail).text
    assert edit in page and "Register as a demand" in page
    assert 'id="treatment-add-action"' in client.get(treatment).text
    GovernanceRisk.objects.filter(pk=risk.pk).update(status="CLOSED")
    page = client.get(detail).text
    # Editing reopens a risk that re-emerges.
    assert edit in page and "Register as a demand" not in page
    assert 'id="treatment-add-action"' not in client.get(treatment).text


def test_external_return_is_recorded_by_someone_other_than_the_sender(grc_case, user_factory, client):
    owner, *_, risk = grc_case
    today = timezone.localdate()
    referral = risks.send_treatment(risk, owner, authority="Committee", reference="P-SOD", expected_on=today)

    with pytest.raises(ValidationError, match="other than the person who sent"):
        risks.return_treatment(referral, owner, outcome="RETURNED", decided_on=today, notes="Adjust")
    treatment = reverse("management:risk-treatment", args=[risk.pk])
    client.force_login(owner)
    page = client.get(treatment).text
    assert f'id="referral-return-{referral.pk}"' not in page
    assert "You sent this treatment. Who records the return when it arrives:" in page
    assert "The sender does not record the return, so a second person checks" in page
    other = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(other)
    assert f'id="referral-return-{referral.pk}"' in client.get(treatment).text
    assert (
        risks.return_treatment(
            referral, other, outcome="RETURNED", decided_on=today, notes="Adjust"
        ).returned_by
        == other
    )


def _external_finding(program, actor):
    from compliance.models import ComplianceFinding, ExternalAuditEngagement, ExternalAuditReport

    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="EXT",
        title="External audit",
        audit_firm="Audit firm",
        scope="Controls",
        starts_on=today,
        registered_by=actor,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-EXT",
        title="Audit report",
        issuer="Audit firm",
        issued_on=today,
        received_on=today,
        response_due_date=today,
        file="external.pdf",
        original_name="external.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=actor,
    )
    return ComplianceFinding.objects.create(
        program=program, external_report=report, title="External finding", description="Failure"
    )


def test_report_preview_suggests_risks_named_by_external_audit_findings(grc_case, client, unit):
    owner, _, baseline, _, _ = grc_case
    report = report_for(grc_case)
    named = create_risk(unit, owner, code="R-EXT")
    create_risk(unit, owner, code="R-PLAIN")
    _external_finding(baseline.program, owner).risks.add(named)
    detail = reverse("management:grc-report-detail", args=[report.pk])

    client.force_login(owner)
    page = client.get(detail)
    assert [risk.code for risk in page.context["suggested_risks"]] == ["R-EXT"]
    assert "Suggested for inclusion" in page.text and "Include selected" in page.text
    response = client.post(
        reverse("management:grc-report-action", args=[report.pk, "include"]), {"risks": [str(named.pk)]}
    )
    assert response.status_code == 302
    named.refresh_from_db()
    assert named.program_id and any("R-EXT" in row for row in client.get(detail).context["preview"]["rows"])
    assert not client.get(detail).context["suggested_risks"]


def test_report_include_takes_only_suggested_risks_of_a_draft_from_central_managers(
    grc_case, client, unit, user_factory
):
    from governance.models import GovernanceRisk

    owner, _, baseline, _, _ = grc_case
    report = report_for(grc_case)
    named = create_risk(unit, owner, code="R-EXT")
    plain = create_risk(unit, owner, code="R-PLAIN")
    _external_finding(baseline.program, owner).risks.add(named)
    include = reverse("management:grc-report-action", args=[report.pk, "include"])

    # Who cannot include is refused (the explained 403 comes back as a message).
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    page = client.post(include, {"risks": [str(named.pk)]}, follow=True)
    assert "Full access to the scope of this report is required." in page.text
    client.force_login(owner)
    # A crafted id outside the suggestions is ignored, and an empty selection is an error.
    page = client.post(include, {"risks": [str(plain.pk)]}, follow=True)
    assert "Select at least one suggested risk." in page.text
    reports.submit_report(report, owner, user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.post(include, {"risks": [str(named.pk)]}, follow=True)
    assert "Only a risk report being prepared takes new risks." in page.text
    assert not GovernanceRisk.objects.filter(pk__in=[named.pk, plain.pk], program__isnull=False).exists()


def test_report_include_refuses_a_preparer_who_is_no_central_manager(grc_case, client, unit, user_factory):
    owner, _, baseline, _, _ = grc_case
    named = create_risk(unit, owner, code="R-EXT")
    _external_finding(baseline.program, owner).risks.add(named)
    preparer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    report = GRCReport.objects.create(
        kind="PERFORMANCE",
        unit=unit,
        period_start=today,
        period_end=today,
        due_date=today,
        created_by=preparer,
        columns=list(reports.PERFORMANCE_COLUMNS),
    )
    # The unit's preparer passes the report check; including risks stays with central managers.
    assert reports.can_report(preparer, kind=report.kind, unit_id=unit.pk)

    client.force_login(preparer)
    response = client.post(
        reverse("management:grc-report-action", args=[report.pk, "include"]), {"risks": [str(named.pk)]}
    )
    assert response.status_code == 403
    named.refresh_from_db()
    assert named.program_id is None


def test_report_suggestions_show_the_highest_residuals_first_and_say_when_cut(grc_case, client, unit):
    owner, _, baseline, _, _ = grc_case
    report = report_for(grc_case)
    finding = _external_finding(baseline.program, owner)
    finding.risks.add(*(create_risk(unit, owner, code=f"S-{index:02}") for index in range(50)))
    finding.risks.add(create_risk(unit, owner, code="R-TOP", residual_probability=4, residual_impact=4))

    client.force_login(owner)
    page = client.get(reverse("management:grc-report-detail", args=[report.pk]))
    suggested = page.context["suggested_risks"]
    assert len(suggested) == 50 and suggested[0].code == "R-TOP"
    assert "Showing the 50 suggestions with the highest residual risk." in page.text


def test_report_suggestions_flag_what_cannot_enter_and_include_the_rest(grc_case, client, unit, user_factory):
    from governance.templatetags.igovmanager import person_label

    owner, _, baseline, _, _ = grc_case
    report = report_for(grc_case)
    gone = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    blocked = create_risk(unit, gone, code="R-BLOCK")
    ready = create_risk(unit, owner, code="R-READY")
    _external_finding(baseline.program, owner).risks.add(blocked, ready)
    gone.is_active = False
    gone.save()
    reason = (
        f"R-BLOCK: its owner {person_label(gone)} is inactive or cannot update risks in its unit; "
        "change the risk owner first."
    )

    client.force_login(owner)
    page = client.get(reverse("management:grc-report-detail", args=[report.pk])).text
    assert reason in page and f'value="{blocked.pk}" disabled' in page
    assert reverse("management:risk-edit", args=[blocked.pk]) in page
    # The valid risk enters; the refused one is named with its fix instead of undoing both.
    page = client.post(
        reverse("management:grc-report-action", args=[report.pk, "include"]),
        {"risks": [str(blocked.pk), str(ready.pk)]},
        follow=True,
    ).text
    assert "1 risk included in the organizational program." in page and reason in page
    blocked.refresh_from_db()
    ready.refresh_from_db()
    assert ready.program_id and blocked.program_id is None


def test_report_form_warns_that_the_decision_reference_restricts_its_readers(grc_case, client):
    warning = (
        "The decision reference column restricts the report to those who prepare or review it: "
        "auditors and readers will not open it."
    )
    client.force_login(grc_case[0])
    assert warning in client.get(reverse("management:grc-report-create")).text
    # The report page says it too, without relying on the form script.
    for columns, shown in ((["id", "decision"], True), (["id", "status"], False)):
        report = report_for(grc_case, columns=columns)
        page = client.get(reverse("management:grc-report-detail", args=[report.pk])).text
        assert (warning in page) is shown


def test_mitigation_assignee_meets_no_dead_links_or_refused_buttons(grc_case, unit, user_factory, client):
    from governance.templatetags.igovmanager import person_label

    owner, assignee, risk, task = _mitigation_for_outsider(
        grc_case, unit, user_factory, external_decision_required=True
    )
    client.force_login(assignee)
    page = client.get(reverse("management:risk-treatment", args=[risk.pk])).text
    trail = page.split('class="management-breadcrumbs"')[1].split("</nav>")[0]
    assert "Risks" in trail and reverse("management:risk-list") not in trail
    page = client.get(reverse("management:task-detail", args=[task.pk])).text
    # Starting or finishing waits for the external decision: the reason replaces the buttons.
    for action in ("start", "done"):
        assert reverse("management:task-transition", args=[task.pk, action]) not in page
    assert (
        f"The treatment of risk {risk.code} is awaiting the external decision (risk owner: {person_label(owner)})."
        in page
    )


def test_grc_report_reads_as_its_kind_and_period(grc_case):
    from core.localization import format_date

    report = report_for(grc_case)
    assert str(report).startswith(str(report.get_kind_display()))
    assert str(report).endswith(f"{format_date(report.period_start)}–{format_date(report.period_end)}")


def test_report_reviewer_picker_shows_name_and_login(grc_case, client):
    owner = grc_case[0]
    report = report_for(grc_case, kind="RISKS", recipients="Board")
    url = reverse("management:grc-report-detail", args=[report.pk])
    client.force_login(owner)
    reviewer = list(client.get(url).context["reviewers"])[0]
    reviewer.first_name, reviewer.last_name = "Rita", "Souza"
    reviewer.save()
    assert f">Rita Souza ({reviewer.username})</option>" in client.get(url).content.decode()


def test_sending_a_treatment_tells_the_other_risk_managers_without_the_protocol(grc_case, second_manager):
    owner, *_, risk = grc_case
    referral = risks.send_treatment(
        risk, owner, authority="Committee", reference="P-SECRET", expected_on=timezone.localdate()
    )
    notices = Notification.objects.filter(dedup_key__startswith=f"risk-return-sent:{referral.pk}:")
    assert {item.recipient for item in notices} >= {second_manager} and owner not in {
        item.recipient for item in notices
    }
    notice = notices.get(recipient=second_manager)
    assert "P-SECRET" not in f"{notice.title} {notice.message}"
    assert notice.link == reverse("management:risk-treatment", args=[risk.pk])


def test_who_records_the_return_names_managers_with_update_but_no_review_grant(grc_case, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.forms import person_label
    from core.models import AccessRole, Capability, CapabilityCode

    owner, *_, risk = grc_case
    role = AccessRole.objects.create(code="UPDATE_ONLY_RISKS", name="Update only")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                c
                for c in granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE)
                if c.endswith((".read", ".update"))
            ]
        )
    )
    updater = user_factory(role=role, unit=risk.unit)
    assert person_label(updater) in str(risks.who_records_return(risk, owner.pk))


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_schedule_reports_takes_the_task_graph_lock_first(grc_case, monkeypatch):
    from datetime import date

    from governance.models import GRCReportProfile
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    program = RiskManagementProgram.objects.get(code="RISCOS-TI")
    profile = GRCReportProfile.objects.create(
        program=program, cadence="MONTHLY", name="M", owner=grc_case[0], columns=reports.DEFAULT_COLUMNS
    )
    GRCReportProfile.objects.filter(pk=profile.pk).update(
        created_at=timezone.now().replace(year=2025, month=1, day=1)
    )
    monkeypatch.setattr(
        reports.timezone, "localdate", lambda value=None: value.date() if value else date(2026, 1, 1)
    )
    with advisory_lock_before_rows("governance_grcreportprofile", GRAPH_LOCK), graph_before_audit():
        assert reports.schedule_reports()["created"] == 1


def test_bulk_include_sends_one_summary_notice_per_manager_and_keeps_the_success_message(
    grc_case, client, unit, user_factory
):
    owner, _, baseline, _, _ = grc_case
    report = report_for(grc_case)
    gone = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    ready = [create_risk(unit, owner, code=f"R-OK{n}") for n in range(2)]
    blocked = create_risk(unit, gone, code="R-BLOCK")
    _external_finding(baseline.program, owner).risks.add(blocked, *ready)
    gone.is_active = False
    gone.save()

    client.force_login(owner)
    page = client.post(
        reverse("management:grc-report-action", args=[report.pk, "include"]),
        {"risks": [str(r.pk) for r in (*ready, blocked)]},
        follow=True,
    ).text
    assert "2 risks included in the organizational program." in page and "R-BLOCK" in page
    batch = Notification.objects.filter(dedup_key__startswith="risk-institutional-batch:")
    managers = {n.recipient_id for n in batch}
    assert managers and batch.count() == len(managers)
    assert not Notification.objects.filter(
        dedup_key__in=[f"risk-institutional:{r.pk}:{m}" for r in ready for m in managers]
    ).exists()
    # The owner is the actor here; a risk's owner who is not still hears of it on its own.
    for r in ready:
        r.refresh_from_db()
        assert r.program_id


def test_report_snapshot_renders_assessment_finding_titles_in_the_readers_language(grc_case):
    from django.utils import translation

    owner, reviewer, *_, risk = grc_case
    finding = failed_assessment(grc_case).findings.get()
    risks.institutionalize(risk, reviewer, finding=finding)
    snapshot = reports.build_snapshot(report_for(grc_case, columns=["id", "findings"]))
    code = finding.assessment.program_control.control.code
    with translation.override("pt-br"):
        cell = reports.rendered(snapshot)["rows"][0][1]
    assert cell == f"{code} — Não conforme · Confirmation"


def test_performance_report_rows_name_people_not_logins(grc_case, unit):
    from governance.models import GovernanceRisk

    owner, _, baseline, _, risk = grc_case
    owner.first_name, owner.last_name = "Carla", "Compliance"
    owner.save()
    baseline.program.unit = unit
    baseline.program.save()
    finding = _external_finding(baseline.program, owner)
    finding.owner = owner
    finding.save()
    risks.institutionalize(risk, owner)
    GovernanceRisk.objects.filter(pk=risk.pk).update(institutionalized_at=timezone.now() - timedelta(days=1))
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
    people = {str(row["type"]): row["owner"] for row in reports.performance_rows(report)}
    assert people["Finding"] == people["Organizational risk"] == "Carla Compliance"


def test_new_risk_from_finding_or_assessment_enters_sectoral_it_matrix_immediately(grc_case, client, unit):
    from governance.models import GovernanceRisk, ReferenceValue, ReferenceValueKind

    owner, reviewer, baseline, _test, _risk = grc_case
    finding = _external_finding(baseline.program, owner)
    open_campaign = start_campaign(
        program=baseline.program,
        name="Inline Risk Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=7),
        actor=owner,
        reviewer=reviewer,
    )
    open_assessment = open_campaign.assessments.get()
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY).first()

    client.force_login(owner)
    for idx, query in enumerate((f"?finding={finding.pk}", f"?assessment={open_assessment.pk}"), start=1):
        code = f"MAT-{idx}"
        resp = client.post(
            reverse("management:risk-create") + query,
            {
                "code": code,
                "title": f"Matrix Risk {idx}",
                "description": "Created from finding/assessment",
                "category": str(category.pk),
                "unit": str(unit.pk),
                "owner": str(owner.pk),
                "probability": 4,
                "impact": 4,
                "residual_probability": 4,
                "residual_impact": 4,
                "response": "MITIGATE",
                "treatment_plan": "Plan",
                "status": "OPEN",
                "next_review": (timezone.localdate() + timedelta(days=30)).isoformat(),
                "rationale": "Initial evaluation",
            },
        )
        assert resp.status_code == 302, getattr(resp.context.get("form"), "errors", None)
        created = GovernanceRisk.objects.get(code=code)
        assert created.program is not None and created.program.code == "RISCOS-TI"
        assert created.institutional_id == f"RTI-{created.pk.hex}"
        assert created.enterprise_matrix is False


def test_enterprise_matrix_escalation_and_filtering_via_web_and_api(grc_case, client, user_factory, unit):
    from core.models import AuditEvent, Notification

    owner, _reviewer, _baseline, _test, risk = grc_case
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    failed_assessment(grc_case)
    risk.refresh_from_db()
    assert risk.program.code == "RISCOS-TI"
    assert risk.enterprise_matrix is False

    # Unit-scoped manager cannot escalate to enterprise matrix.
    with pytest.raises(PermissionDenied):
        risks.set_enterprise_matrix(risk, unit_manager, include=True)
    client.force_login(unit_manager)
    assert (
        client.post(
            f"/api/v1/management/risks/{risk.pk}/enterprise-matrix/",
            {"include": True},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Central governance manager marks for Enterprise Risk Matrix (COSO ERM) via API & web.
    client.force_login(owner)
    api_resp = client.post(
        f"/api/v1/management/risks/{risk.pk}/enterprise-matrix/",
        {"include": True, "reason": "Strategic impact"},
        content_type="application/json",
    )
    assert api_resp.status_code == 200
    assert api_resp.json()["enterprise_matrix"] is True
    risk.refresh_from_db()
    assert risk.enterprise_matrix is True
    assert risk.enterprise_marked_by == owner
    assert risk.enterprise_marked_at is not None
    assert AuditEvent.objects.filter(
        object_id=str(risk.pk), action="WORKFLOW_RISK_ENTERPRISE_MATRIX_INCLUDED"
    ).exists()
    assert Notification.objects.filter(dedup_key__startswith=f"risk-enterprise:{risk.pk}:").exists()

    # Enterprise filter works across list & program matrix page.
    filtered = risks.filter_risks(risks.visible_risks(owner), {"management_scope": "enterprise"}, owner)[0]
    assert list(filtered) == [risk]
    program_resp = client.get(reverse("management:risk-program") + "?tier=enterprise")
    assert program_resp.status_code == 200
    assert risk.code in program_resp.content.decode()

    # Central governance manager unmarks via web view.
    web_resp = client.post(
        reverse("management:risk-enterprise-matrix", args=[risk.pk]),
        {"action": "remove", "reason": "Contained locally"},
        follow=True,
    )
    assert web_resp.status_code == 200
    risk.refresh_from_db()
    assert risk.enterprise_matrix is False
    assert risk.enterprise_marked_at is None
    assert AuditEvent.objects.filter(
        object_id=str(risk.pk), action="WORKFLOW_RISK_ENTERPRISE_MATRIX_REMOVED"
    ).exists()


@pytest.mark.parametrize("payload", [{}, {"include": "flase"}, {"include": None}, {"include": []}])
def test_enterprise_matrix_api_rejects_invalid_decisions(grc_case, client, payload):
    owner, _reviewer, _baseline, _test, risk = grc_case
    client.force_login(owner)
    response = client.post(
        f"/api/v1/management/risks/{risk.pk}/enterprise-matrix/",
        payload,
        content_type="application/json",
    )
    assert response.status_code == 400
    risk.refresh_from_db()
    assert risk.program_id is None
    assert not risk.enterprise_matrix


def test_enterprise_matrix_web_rejects_invalid_action(grc_case, client):
    owner, _reviewer, _baseline, _test, risk = grc_case
    client.force_login(owner)
    response = client.post(
        reverse("management:risk-enterprise-matrix", args=[risk.pk]),
        {"action": "include-typo"},
        follow=True,
    )
    assert "Select whether to include or remove the risk." in [
        str(message) for message in response.context["messages"]
    ]
    risk.refresh_from_db()
    assert risk.program_id is None
    assert not risk.enterprise_matrix
