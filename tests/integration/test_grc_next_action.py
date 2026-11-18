"""The "Next action" block follows the GRC work and tells readers who it waits for."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentCampaign,
    ComplianceFinding,
    FindingAction,
    FindingDeadlineExtension,
    FindingResponse,
)
from core.forms import person_label
from core.localization import format_date
from core.models import Role
from governance.models import GRCReport, GuidingDocument
from governance.services import institutional_risks as risks
from governance.services.risks import record_risk_snapshot, risk_next_action
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign
from tests.support.grc_governance import _catalog, _draft_revision
from tests.support.institutional_grc import grc_case as _fixture_grc_case
from tests.support.institutional_grc import report_for
from tests.support.risk_governance import create_risk
from tests.support.work import grant_work_management

catalog_factory = compliance_cases.catalog_factory
grc_case = _fixture_grc_case
pytestmark = pytest.mark.django_db


def _manager(user_factory, unit):
    return user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)


def _treating(unit, owner, **values):
    """Treatment starts behind the planning gate, which these cases do not exercise."""
    risk = create_risk(unit, owner, **values)
    type(risk).objects.filter(pk=risk.pk).update(status="TREATING")
    risk.refresh_from_db()
    return risk


def test_open_risk_with_nothing_pending_says_to_start_the_treatment(unit, user_factory):
    risk = create_risk(unit, _manager(user_factory, unit))
    action = risk_next_action(risk, {"state": "AUTHORIZED"}, can_act=True)
    assert action["action"] == "Start the treatment: change the status to Under treatment"
    assert action["pending"][0].url == reverse("management:risk-edit", args=[risk.pk]) + "#id_status"


def test_escalation_level_is_named_as_the_reason_for_the_external_decision(unit, user_factory):
    from governance.models import RiskPolicy

    risk = create_risk(unit, _manager(user_factory, unit), residual_probability=5, residual_impact=5)
    escalation = RiskPolicy.current().get_escalation_level_display()
    action = risk_next_action(risk, {"state": "AUTHORIZED"}, can_act=True, show_reference=True)
    assert (
        f"Residual level Critical ≥ escalation level {escalation}"
        in [str(item) for item in action["pending"]][-1]
    )
    # A risk flagged by hand, below the threshold, is not explained by it.
    flagged = create_risk(unit, risk.owner, code="R-02", external_decision_required=True)
    assert not any(
        "escalation level" in str(item)
        for item in risk_next_action(flagged, {"state": "AUTHORIZED"}, can_act=True)["pending"]
    )


def test_treating_risk_lists_open_mitigation_actions_then_asks_to_reassess(unit, user_factory):
    owner = _manager(user_factory, unit)
    grant_work_management(owner)
    risk = _treating(unit, owner, due_date=timezone.localdate() + timedelta(days=30))
    due = timezone.localdate() + timedelta(days=5)
    task = risks.add_treatment_task(
        risk, owner, title="Encrypt backups", description="", assignee=owner, due_date=due
    )
    (item,) = risk_next_action(risk, can_act=True)["pending"]
    assert "Encrypt backups" in item and person_label(owner) in item and format_date(due) in item
    assert item.url == reverse("management:risk-treatment", args=[risk.pk])
    type(task).objects.filter(pk=task.pk).update(status="DONE")
    action = risk_next_action(risk, can_act=True)
    assert action["action"] == "Reassess the residual risk and move it to monitoring"
    # Like the earlier steps, the owner lands on the field to change: the residual assessment.
    (edit,) = action["pending"]
    assert edit.url == reverse("management:risk-edit", args=[risk.pk]) + "#id_residual_probability"
    assert not risk_next_action(risk, can_act=False)["pending"]


def test_accepted_risk_states_until_when_and_its_review(unit, user_factory):
    owner = _manager(user_factory, unit)
    risk = create_risk(unit, owner, response="ACCEPT", status="MONITORING", residual_impact=2)
    until = timezone.localdate() + timedelta(days=40)
    record_risk_snapshot(risk, owner, rationale="Within tolerance", accepted_until=until)
    action = risk_next_action(risk, can_act=True)
    assert action["action"] == (
        f"Accepted until {format_date(until)}; review by {format_date(risk.next_review)}"
    )
    assert action["responsible"] == person_label(owner)


def test_closed_risk_names_nobody(unit, user_factory):
    risk = create_risk(unit, _manager(user_factory, unit), status="CLOSED")
    action = risk_next_action(risk, can_act=True)
    assert (action["action"], action["responsible"]) == ("Risk closed", "")


def test_overdue_treatment_is_flagged_and_filterable(client, unit, user_factory):
    owner = _manager(user_factory, unit)
    today = timezone.localdate()
    late = _treating(unit, owner, code="R-LATE", due_date=today - timedelta(days=1))
    _treating(unit, owner, code="R-ONTIME", due_date=today + timedelta(days=1))
    create_risk(unit, owner, code="R-OPEN", due_date=today - timedelta(days=1))
    client.force_login(owner)
    listing = client.get(reverse("management:risk-list"), {"focus": "treatment_overdue"})
    assert [item.code for item in listing.context["page"]] == ["R-LATE"]
    assert b"Overdue treatment" in listing.content
    assert b"Overdue treatment" in client.get(reverse("management:risk-detail", args=[late.pk])).content


def test_reader_is_told_who_the_risk_waits_for_without_owner_links(client, unit, user_factory):
    owner = _manager(user_factory, unit)
    risk = create_risk(unit, owner, external_decision_required=True)
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert page.context["next_action"]["can_act"] is False
    content = page.content.decode()
    assert f"Waiting for {person_label(owner)}" in content
    assert "Send it for decision" not in content and "#treatment-send" not in content
    waiting = f"The treatment of risk {risk.code} is awaiting the external decision"
    assert waiting in content
    treatment = client.get(reverse("management:risk-treatment", args=[risk.pk])).content.decode()
    assert "Send it for decision" not in treatment and waiting in treatment


def test_non_owner_manager_waits_for_the_owner_but_reads_the_protocol(client, unit, user_factory):
    owner, manager = _manager(user_factory, unit), _manager(user_factory, unit)
    risk = create_risk(unit, owner, external_decision_required=True)
    risks.send_treatment(
        risk, owner, authority="Committee", reference="P-9", expected_on=timezone.localdate()
    )
    client.force_login(manager)
    page = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert page.context["next_action"]["can_act"] is False
    content = page.content.decode()
    assert f"Waiting for {person_label(owner)}" in content and "protocol P-9" in content
    assert "#treatment-referrals" not in content  # the gate is told, not linked
    # Only the owner starts the treatment, so nobody else is pointed at the risk form.
    ready = create_risk(unit, owner, code="R-READY")
    assert not risk_next_action(ready, {"state": "AUTHORIZED"}, show_reference=True)["pending"]


def test_finding_with_open_actions_names_their_owners_and_what_awaits_a_decision(
    client, catalog_factory, user_factory, unit
):
    manager, _campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    other = _manager(user_factory, unit)
    today = timezone.localdate()
    finding = ComplianceFinding.objects.create(
        program=assessment.campaign.program,
        assessment=assessment,
        title="Weak passwords",
        description="D",
        owner=manager,
        risk_disposition="NOT_APPLICABLE",
        remediation_due_date=today + timedelta(days=9),
    )
    from compliance.models import FindingDisposition
    from tests.support.risk_governance import create_risk

    finding.risks.add(create_risk(unit, manager))
    FindingDisposition.objects.create(
        finding=finding, decision="KEEP", rationale="Existing actions cover the gap"
    )
    for owner, title in ((manager, "Enforce MFA"), (other, "Rotate keys")):
        FindingAction.objects.create(
            finding=finding, title=title, description="D", owner=owner, due_date=today + timedelta(days=3)
        )
    FindingResponse.objects.create(
        finding=finding, revision=1, response_text="R", status="SUBMITTED", prepared_by=manager
    )
    FindingDeadlineExtension.objects.create(
        finding=finding,
        kind="REMEDIATION",
        previous_due_date=today + timedelta(days=9),
        requested_due_date=today + timedelta(days=20),
        justification="More time",
        requested_by=manager,
    )
    client.force_login(manager)
    action = client.get(reverse("compliance:finding-detail", args=[finding.pk])).context["next_action"]
    # The reader is pointed at their own open action; the pending list still names every owner.
    assert (action["action_label"], action["action"]) == ("Conclude action", "Enforce MFA")
    assert action["responsible"] == person_label(manager)
    pending = [str(item) for item in action["pending"]]
    assert any(f"Enforce MFA — {person_label(manager)}" in item for item in pending)
    assert any(f"Rotate keys — {person_label(other)}" in item for item in pending)
    assert "A response awaits review" in pending
    assert any(item.startswith("Deadline extension requested") for item in pending)
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER))
    read = client.get(f"/api/v1/management/compliance/findings/{finding.pk}/")
    assert read.status_code == 200
    review = next(
        issue
        for issue in read.json()["next_action"]["pending"]
        if issue["message"] == "A response awaits review"
    )
    assert review["url"].endswith("#finding-response")
    client.force_login(user_factory(role=Role.AUDITOR))
    read = client.get(f"/api/v1/management/compliance/findings/{finding.pk}/")
    assert all(not issue["url"] for issue in read.json()["next_action"]["pending"])


def test_grc_report_block_names_preparer_then_reviewer(grc_case, client):
    owner, reviewer, *_ = grc_case
    report = report_for(grc_case, kind="RISKS", recipients="Board")
    url = reverse("management:grc-report-detail", args=[report.pk])
    client.force_login(owner)
    page = client.get(url)
    assert page.context["next_action"]["responsible"] == person_label(owner)
    assert b"prepares this report and submits it for review" not in page.content
    GRCReport.objects.filter(pk=report.pk).update(state="REVIEW", reviewer=reviewer)
    content = client.get(url).content.decode()
    assert f"Waiting for {person_label(reviewer)}" in content and "Awaiting review of" not in content


def test_campaign_names_who_acts_now_and_flags_the_overdue_deadline(
    client, catalog_factory, user_factory, unit
):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(manager)
    url = reverse("compliance:campaign-detail", args=[campaign.pk])
    page = client.get(url)
    assert page.context["next_action"]["responsible"] == person_label(assessment.executor)
    assert page.context["next_action"]["can_act"] is True
    assert b"Next in charge</th>" in page.content
    client.force_login(user_factory(role=Role.AUDITOR))
    reader = client.get(url)
    assert reader.context["next_action"]["can_act"] is False
    assert f"Waiting for {person_label(assessment.executor)}" in reader.content.decode()
    client.force_login(manager)
    badge = b'<span class="ui-badge ui-tone-danger">Overdue</span>'
    assert badge not in page.content
    yesterday = timezone.localdate() - timedelta(days=1)
    AssessmentCampaign.objects.filter(pk=campaign.pk).update(
        starts_on=yesterday - timedelta(days=5), due_date=yesterday
    )
    assert badge in client.get(url).content
    assert badge in client.get(reverse("compliance:campaign-list")).content


def test_assessment_and_program_tell_readers_whom_they_wait_for(client, catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(user_factory(role=Role.AUDITOR))
    page = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    assert page.context["next_action"]["can_act"] is False
    assert f"Waiting for {person_label(assessment.executor)}" in page.content.decode()
    # The submission checklist is the executor's.
    assert not page.context["next_action"]["pending"]

    url = reverse("compliance:program-detail", args=[campaign.program_id])
    reader = client.get(url)
    assert reader.context["journey"]["operation"]["campaign_count"] == 1
    assert not reader.context["journey"]["actions"]
    assert "Waiting for Program managers" in reader.content.decode()
    client.force_login(manager)
    assert client.get(url).context["journey"]["actions"]


def test_closed_diligence_names_nobody_next(grc_case, client):
    from compliance.models import ExternalAuditDiligence, ExternalAuditEngagement

    owner, reviewer, baseline = grc_case[:3]
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=baseline.program,
        reference="EXT",
        title="External audit",
        audit_firm="Audit firm",
        scope="Controls",
        starts_on=today,
        registered_by=owner,
    )
    diligence = ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-1",
        title="Present evidence",
        request_text="Present evidence.",
        received_on=today,
        response_due_date=today + timedelta(days=3),
        owner=owner,
        status="CLOSED",
        closed_by=reviewer,
        closed_at=timezone.now(),
    )
    client.force_login(reviewer)
    page = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert page.context["next_action"]["action"] == f"Audit request closed on {format_date(today)}"
    assert page.context["next_action"]["responsible"] == ""
    assert "Next in charge:" not in page.content.decode()


def test_program_summary_links_its_figures_to_the_lists(client, catalog_factory, user_factory, unit):
    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(manager)
    page = client.get(reverse("compliance:program-detail", args=[campaign.program_id]))
    figures = {str(item["label"]): item["value"] for item in page.context["summary"]}
    assert figures["Running campaigns"] == 1 and figures["Overdue assessments"] == 0
    assert figures["Exceptions awaiting decision"] == 0
    assert f"{reverse('compliance:campaign-list')}?status=ACTIVE&amp;q=CAMP".encode() in page.content


def test_guiding_document_block_follows_the_open_revision(client, unit, user_factory):
    from governance.services.guiding_documents import submit_revision

    author, approver = _manager(user_factory, unit), _manager(user_factory, unit)
    release, control = _catalog(author)
    document = GuidingDocument.objects.create(code="POL-NA", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    url = reverse("management:guiding-document-detail", args=[document.pk])
    client.force_login(author)
    assert client.get(url).context["next_action"]["responsible"] == person_label(author)
    submit_revision(revision, author, approver)
    action = client.get(url).context["next_action"]
    assert (action["responsible"], action["step"], action["can_act"]) == (person_label(approver), 2, False)


def test_decision_block_names_its_owner(client, unit, user_factory):
    from governance.models import GovernanceBody, GovernanceDecision

    manager = _manager(user_factory, unit)
    body = GovernanceBody.objects.create(
        code="CG", name="Committee", unit=unit, mandate="Oversee.", chair=manager
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-1",
        title="Adopt policy",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Adopt.",
        rationale="Audit.",
        owner=manager,
    )
    client.force_login(manager)
    action = client.get(reverse("management:decision-detail", args=[decision.pk])).context["next_action"]
    assert action["responsible"] == person_label(manager) and action["can_act"] is True


def test_indicator_block_follows_the_open_measurement(client, unit, user_factory):
    from decimal import Decimal

    from governance.models import (
        IndicatorMeasurement,
        PerformanceIndicator,
        ReferenceValueKind,
        Service,
        ServiceType,
    )
    from tests.support.governance_oversight import reference
    from tests.support.planning_helpers import plan_execution

    measurer = _manager(user_factory, unit)
    service = Service.objects.create(
        name="Portal", service_type=ServiceType.BUSINESS, description="Service", unit=unit
    )
    indicator = PerformanceIndicator.objects.create(
        code="DISP",
        name="Availability",
        description="D",
        unit=unit,
        owner=measurer,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction="AT_LEAST",
        target_value=Decimal("99.5"),
        warning_value=Decimal("99"),
        periodicity="MONTHLY",
        calculation_method="Hours.",
    )
    plan_execution(indicator=indicator)
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.2"),
        measured_by=measurer,
    )
    client.force_login(measurer)
    action = client.get(reverse("management:indicator-detail", args=[indicator.pk])).context["next_action"]
    assert action["responsible"] == person_label(measurer) and action["step"] == 1


def test_mitigation_assignee_is_in_charge_and_may_act_while_the_owner_waits(unit, user_factory):
    owner, assignee = _manager(user_factory, unit), _manager(user_factory, unit)
    grant_work_management(owner)
    risk = _treating(unit, owner, due_date=timezone.localdate() + timedelta(days=30))
    risks.add_treatment_task(
        risk, owner, title="Encrypt", description="", assignee=assignee, due_date=timezone.localdate()
    )
    risk.refresh_from_db()
    action = risk_next_action(risk, can_act=False, viewer=assignee)
    assert action["responsible"] == person_label(assignee) and action["can_act"] is True
    assert risk_next_action(risk, can_act=True, viewer=owner)["can_act"] is True
    assert risk_next_action(risk, can_act=False, viewer=_manager(user_factory, unit))["can_act"] is False


def test_recompleted_mitigation_action_notifies_the_owner_again(unit, user_factory):
    from core.models import Notification
    from governance.services.institutional_risks import announce_action_outcome

    owner = _manager(user_factory, unit)
    grant_work_management(owner)
    risk = _treating(unit, owner, due_date=timezone.localdate() + timedelta(days=30))
    task = risks.add_treatment_task(
        risk, owner, title="Encrypt", description="", assignee=owner, due_date=timezone.localdate()
    )
    prefix = f"governance:risk:{risk.pk}:action:"
    for _ in range(2):
        type(task).objects.filter(pk=task.pk).update(status="DONE", updated_at=timezone.now())
        task.refresh_from_db()
        announce_action_outcome(task)
    keys = Notification.objects.filter(dedup_key__startswith=prefix).values_list("dedup_key", flat=True)
    assert len([key for key in keys if not key.endswith(":assigned")]) == 2


def test_mitigation_assignment_is_settled_when_the_assignee_completes_the_action(unit, user_factory):
    from core.models import Notification
    from work.services import transition_task

    owner, assignee = _manager(user_factory, unit), _manager(user_factory, unit)
    grant_work_management(owner)
    grant_work_management(assignee)
    risk = _treating(unit, owner, due_date=timezone.localdate() + timedelta(days=30))
    task = risks.add_treatment_task(
        risk, owner, title="Encrypt", description="", assignee=assignee, due_date=timezone.localdate()
    )
    item = risk.treatment_actions.get()
    assigned = Notification.objects.get(recipient=assignee, about=f"governance.risktreatmentaction:{item.pk}")
    assert assigned.title == f"Mitigation action assigned: {risk.code}" and assigned.read_at is None

    transition_task(actor=assignee, task=task, action="start")
    assigned.refresh_from_db()
    assert assigned.read_at is None
    transition_task(actor=assignee, task=task, action="done", justification="Disks encrypted.")

    assigned.refresh_from_db()
    assert assigned.read_at is not None


def test_open_risk_waiting_for_planning_or_the_external_decision_says_what_to_obtain(unit, user_factory):
    owner = _manager(user_factory, unit)
    risk = create_risk(unit, owner)
    external = create_risk(unit, owner, code="R-EXTERNAL", external_decision_required=True)
    titles = [
        risk_next_action(item, {"state": state}, can_act=True)["action"]
        for item, state in ((risk, "UNLINKED"), (external, "AUTHORIZED"), (external, "UNLINKED"))
    ]
    assert titles == [
        "Obtain planning coverage to start the treatment",
        "Obtain the external decision to start the treatment",
        "Obtain planning coverage and the external decision to start the treatment",
    ]


def test_acceptance_above_appetite_names_its_deciders_then_asks_to_move_to_monitoring(unit, user_factory):
    from governance.services.risks import approve_risk_acceptance

    owner = _manager(user_factory, unit)
    deciders = [_manager(user_factory, unit) for _ in range(4)]
    # Residual 9: above the appetite, within tolerance and below the escalation threshold.
    risk = create_risk(unit, owner, response="ACCEPT", residual_probability=3, residual_impact=3)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Treating costs more.",
        accepted_until=timezone.localdate() + timedelta(days=90),
    )
    waiting = risk_next_action(risk, can_act=True)["responsible"]
    assert sum(person_label(user) in waiting for user in deciders) == 3 and waiting.endswith("…")
    assert person_label(owner) not in waiting
    approve_risk_acceptance(risk, deciders[0])
    risk.refresh_from_db()
    action = risk_next_action(risk, can_act=True)
    assert action["action"] == "Acceptance approved: move the risk to monitoring"
    assert (
        action["pending"][0].url
        == reverse("management:risk-detail", args=[risk.pk]) + "#risk-start-monitoring"
    )


def _accepted_for_approval(unit, owner, **values):
    # Residual 9: above the appetite (6) and below the escalation threshold (12).
    risk = create_risk(unit, owner, response="ACCEPT", residual_probability=3, residual_impact=3, **values)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Treating costs more.",
        accepted_until=timezone.localdate() + timedelta(days=90),
    )
    return risk


def test_returned_acceptance_leaves_the_decider_queue_and_names_the_owner(client, unit, user_factory):
    from governance.services.risks import (
        can_approve_acceptance,
        return_risk_acceptance,
        schedule_risk_reviews,
    )
    from work.models import Task

    owner, decider = _manager(user_factory, unit), _manager(user_factory, unit)
    risk = _accepted_for_approval(unit, owner)
    tasks = reverse("management:task-list")
    detail = reverse("management:risk-detail", args=[risk.pk])
    client.force_login(decider)
    assert "Risk acceptances to approve (1)" in client.get(tasks).text
    assert 'id="risk-acceptance-decision"' in client.get(detail).text

    return_risk_acceptance(risk, decider, reason="Shorten the validity.")

    assert "Risk acceptances to approve" not in client.get(tasks).text
    assert not client.get(reverse("management:risk-list"), {"focus": "acceptance_pending"}).context["page"]
    assert 'id="risk-acceptance-decision"' not in client.get(detail).text
    assert not can_approve_acceptance(decider, risk)
    task = Task.objects.get(source_key=f"governance.governancerisk:{risk.pk}:grc-pending")
    assert task.is_terminal
    # The daily review must not reopen what the owner has yet to answer.
    schedule_risk_reviews()
    task.refresh_from_db()
    assert task.is_terminal

    client.force_login(owner)
    page = client.get(detail).text
    assert 'id="risk-start-monitoring"' not in page
    action = risk_next_action(risk, can_act=True, viewer=owner)
    returned_on = format_date(timezone.localdate())
    assert action["responsible"] == person_label(owner)
    assert action["action"] == (
        f"Review the returned acceptance (returned on {returned_on} by {person_label(decider)})"
    )
    assert "Review the returned acceptance" in page and "Shorten the validity." in page
    assert "Approve the acceptance above the risk appetite" not in page

    # The owner answers with a new acceptance: it is back in the second line's queue.
    record_risk_snapshot(
        risk, owner, rationale="Shorter.", accepted_until=timezone.localdate() + timedelta(days=30)
    )
    client.force_login(decider)
    assert "Risk acceptances to approve (1)" in client.get(tasks).text
    task.refresh_from_db()
    assert not task.is_terminal


def test_decision_panel_shows_what_is_being_accepted(client, unit, user_factory):
    owner, decider = _manager(user_factory, unit), _manager(user_factory, unit)
    risk = _accepted_for_approval(unit, owner)
    until = format_date(timezone.localdate() + timedelta(days=90))
    client.force_login(decider)

    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    panel = page[page.index('id="risk-acceptance-decision"') :]
    panel = panel[: panel.index("</section>")]
    assert until in panel and "Treating costs more." in panel and person_label(owner) in panel
    # The history keeps the validity beside each assessment.
    assert page.count(until) >= 2


def test_closed_risk_hides_next_review(client, unit, user_factory):
    owner = _manager(user_factory, unit)
    risk = create_risk(unit, owner)
    risk.status = "CLOSED"
    risk.save()
    record_risk_snapshot(risk, owner, rationale="Redundancy delivered.")
    client.force_login(owner)

    page = client.get(reverse("management:risk-detail", args=[risk.pk])).text
    assert "Next revision" not in page
    assert f"Closed on {format_date(timezone.localdate())} by {person_label(owner)}" in page
    assert "Redundancy delivered." in page
    assert "Follow treatment" not in page and "Include in organizational management" not in page


def test_sent_diligence_names_the_second_line_reviewers_not_their_role(grc_case, client):
    from compliance.models import ExternalAuditDiligence, ExternalAuditEngagement

    owner, reviewer, baseline = grc_case[:3]
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=baseline.program,
        reference="EXT",
        title="External audit",
        audit_firm="Audit firm",
        scope="Controls",
        starts_on=today,
        registered_by=owner,
    )
    diligence = ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-2",
        title="Present evidence",
        request_text="Present evidence.",
        received_on=today,
        response_due_date=today + timedelta(days=3),
        owner=owner,
        status="RESPONDED",
    )
    client.force_login(owner)
    action = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])).context[
        "next_action"
    ]
    assert action["action"] == "Confirm receipt and close the audit request"
    assert action["responsible"] == person_label(reviewer)
