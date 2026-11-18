from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlException,
    EvidenceArtifact,
    ExceptionStatus,
    FindingAction,
    FindingDisposition,
)
from compliance.permissions import can_download_evidence
from compliance.services.evidence import create_evidence, delete_evidence, inspect_evidence_file
from compliance.services.findings import create_finding_action, reassign_finding
from compliance.services.programs import (
    activate_baseline,
    archive_program,
    create_next_baseline,
    schedule_baseline_controls,
)
from compliance.services.workflow import (
    RECURRENCE_DUE_DAYS,
    approve_assessment,
    decide_exception,
    reassign_assessment_reviewer,
    request_exception,
    revoke_exception,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AccessRole, Capability, Notification, OrganizationUnit, Role, RoleAssignment
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.compliance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import complete_control_test as complete_control_test
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.compliance_assessment_tests import assessment_setup as _fixture_assessment_setup
from tests.support.compliance_streamlined import execution as _fixture_execution
from tests.support.compliance_streamlined import submit_deficiency as submit_deficiency
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk


def _attach_risk(assessment, owner, code="COMP-RISK"):
    unit = (
        assessment.campaign.program.unit
        or OrganizationUnit.objects.get_or_create(code="COMP-U", defaults={"name": "Compliance Unit"})[0]
    )
    assessment.risks.add(create_risk(unit, owner, code=code))


catalog_factory = _fixture_catalog_factory
assessment_setup = _fixture_assessment_setup
execution = _fixture_execution


@pytest.mark.django_db
def test_exception_requires_another_global_manager_and_expiration_notifies(
    client, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institutional")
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
        justification="Temporary impossibility",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=1),
        requested_by=unit_manager,
    )
    exception.full_clean()
    exception.save()
    with pytest.raises(ValidationError, match="may not decide his own exception"):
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
        justification="Awaiting supplier replacement",
        compensating_controls="Manual monitoring",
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
    # The warning opens the exception, where its renewal is requested.
    assert requester.notifications.get(dedup_key__startswith="compliance-exception-expiring").link == (
        reverse("compliance:program-detail", args=[item.baseline.program_id]) + "#program-exceptions"
    )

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
    institutional = ComplianceProgram.objects.create(code="INST-C3", name="Institutional C3")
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
        justification="Temporary impossibility",
        compensating_controls="Manual review",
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
    task = return_task_to_pool(actor=decider, task=task, justification="Not available.")
    assert task.assignee_id is None

    with pytest.raises(ValidationError, match="Only the requester"):
        revoke_exception(exception, decider, reason="I cannot withdraw on behalf of someone else.")

    revoke_exception(exception, unit_manager, reason="Control no longer applies.")

    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REVOKED
    task.refresh_from_db()
    assert task.status in TERMINAL_TASK_STATUSES
    assert decider.notifications.filter(
        dedup_key=f"compliance-exception:{exception.pk}:REVOKED:{decider.pk}"
    ).exists()


@pytest.mark.django_db
def test_exception_rejection_states_its_reason_to_the_requester(catalog_factory, user_factory, unit, client):
    from django.utils.formats import date_format

    from core.forms import person_label

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(unit_manager)
    sent = client.post(
        reverse("compliance:exception-create", args=[item.pk]),
        {
            "justification": "Supplier delay",
            "compensating_controls": "Manual review",
            "valid_until": (timezone.localdate() + timedelta(days=10)).isoformat(),
        },
        follow=True,
    )
    assert "Exception sent for second-line decision." in sent.text
    exception = item.exceptions.get()

    client.force_login(decider)
    program = reverse("compliance:program-detail", args=[item.baseline.program_id])
    page = client.get(program).text
    requested_on = date_format(timezone.localtime(exception.requested_at), "SHORT_DATE_FORMAT")
    assert person_label(unit_manager) in page and requested_on in page and 'name="notes"' in page
    decide = reverse("compliance:exception-decide", args=[exception.pk, "reject"])
    client.post(decide, {"notes": ""})
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REQUESTED
    client.post(decide, {"notes": "Compensation is not enough"})
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.REJECTED
    note = unit_manager.notifications.get(dedup_key=f"compliance-exception:{exception.pk}:REJECTED")
    assert item.control.code in note.title and note.message == "Compensation is not enough"


@pytest.mark.django_db
def test_exception_renewal_opens_near_the_end_and_extends_the_current_validity(
    catalog_factory, user_factory, unit, client
):
    from compliance.services.workflow import EXCEPTION_RENEWAL_WINDOW_DAYS as WINDOW

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    fields = {"justification": "Supplier delay", "compensating_controls": "Manual review"}
    current = request_exception(item, unit_manager, valid_until=today + timedelta(days=WINDOW + 10), **fields)
    decide_exception(current, decider, approve=True)
    client.force_login(unit_manager)
    page = client.get(reverse("compliance:baseline-detail", args=[item.baseline_id])).text
    assert reverse("compliance:exception-create", args=[item.pk]) not in page
    assert "its renewal can be requested from" in page
    with pytest.raises(ValidationError, match="its renewal can be requested from"):
        request_exception(item, unit_manager, valid_until=today + timedelta(days=90), **fields)

    ControlException.objects.filter(pk=current.pk).update(valid_until=today + timedelta(days=WINDOW))
    refused = client.post(
        reverse("compliance:exception-create", args=[item.pk]),
        {**fields, "valid_until": (today + timedelta(days=WINDOW)).isoformat()},
    )
    assert "must end after" in str(refused.context["form"].errors["valid_until"])
    renewal = request_exception(item, unit_manager, valid_until=today + timedelta(days=90), **fields)
    with pytest.raises(ValidationError, match="pending or approved"):
        request_exception(item, unit_manager, valid_until=today + timedelta(days=120), **fields)

    # Once renewed, the old validity ends without telling anyone the control is back in scope.
    decide_exception(renewal, decider, approve=True)
    ControlException.objects.filter(pk=current.pk).update(valid_until=today - timedelta(days=1))
    schedule_compliance_work()
    current.refresh_from_db()
    assert current.status == ExceptionStatus.EXPIRED
    assert not unit_manager.notifications.filter(
        dedup_key__startswith="compliance-exception-expired"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("renewal_approved", [True, False])
def test_revoking_an_exception_revokes_its_renewal(catalog_factory, user_factory, unit, renewal_approved):
    from compliance.services.workflow import EXCEPTION_RENEWAL_WINDOW_DAYS as WINDOW
    from work.models import TERMINAL_TASK_STATUSES, Task

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    fields = {"justification": "Supplier delay", "compensating_controls": "Manual review"}
    current = request_exception(item, unit_manager, valid_until=today + timedelta(days=WINDOW), **fields)
    decide_exception(current, decider, approve=True)
    renewal = request_exception(item, unit_manager, valid_until=today + timedelta(days=90), **fields)
    if renewal_approved:
        decide_exception(renewal, decider, approve=True)

    revoke_exception(current, user_factory(role=Role.COMPLIANCE_MANAGER), reason="Risk changed level.")
    renewal.refresh_from_db()
    assert renewal.status == ExceptionStatus.REVOKED and renewal.decision_notes == "Risk changed level."
    task = Task.objects.get(source_key=f"compliance.controlexception:{renewal.pk}:grc-pending")
    assert task.status in TERMINAL_TASK_STATUSES


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_exception_decisions_lock_the_task_graph_before_the_audit_trail(catalog_factory, user_factory, unit):
    from compliance.services.workflow import EXCEPTION_RENEWAL_WINDOW_DAYS as WINDOW
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider, revoker = (user_factory(role=Role.COMPLIANCE_MANAGER) for _ in range(2))
    today = timezone.localdate()
    fields = {"justification": "Supplier delay", "compensating_controls": "Manual review"}
    # Revoking cascades to the pending renewal: its row is locked after the graph, before any save.
    with graph_before_audit(), advisory_lock_before_rows("compliance_controlexception", GRAPH_LOCK):
        current = request_exception(item, unit_manager, valid_until=today + timedelta(days=WINDOW), **fields)
        decide_exception(current, decider, approve=True)
        renewal = request_exception(item, unit_manager, valid_until=today + timedelta(days=90), **fields)
        revoke_exception(current, revoker, reason="Risk changed level.")
    renewal.refresh_from_db()
    assert renewal.status == ExceptionStatus.REVOKED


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
        justification="Temporary impossibility",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=1),
    )
    decide_exception(exception, decider, approve=True)
    exception.refresh_from_db()
    assert exception.status == ExceptionStatus.APPROVED

    with pytest.raises(ValidationError):
        revoke_exception(exception, unit_manager, reason="I am not a decider.")

    revoke_exception(exception, other_decider, reason="Risk changed level.")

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
        justification="Temporary impossibility",
        compensating_controls="Manual review",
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
    program = ComplianceProgram.objects.create(code="C4-RECUR", name="Recurrence C4")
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
    program = ComplianceProgram.objects.create(code="C7-MILE", name="Overdue milestone")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Missing control"
    assessment.save()
    _attach_risk(assessment, executor, code="ALRT-RISK")
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    action = create_finding_action(
        finding=finding,
        actor=second_line,
        title="Fix control",
        description="Redeploy the missing control.",
        owner=finding.owner,
        due_date=timezone.localdate() - timedelta(days=10),
    )

    prefix = f"compliance-finding-action:{action.pk}:overdue:"

    def milestones():
        keys = Notification.objects.filter(dedup_key__startswith=prefix).values_list("dedup_key", flat=True)
        return sorted(key.rsplit(":", 2)[1] for key in keys)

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
    program = ComplianceProgram.objects.create(code="C7-ARCH", name="Archived program with findings")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Missing control"
    assessment.save()
    _attach_risk(assessment, executor, code="ALRT-RISK")
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = ComplianceFinding.objects.get(assessment=assessment)
    action = create_finding_action(
        finding=finding,
        actor=second_line,
        title="Fix control",
        description="Redeploy the missing control.",
        owner=finding.owner,
        due_date=timezone.localdate() - timedelta(days=10),
    )
    archive_program(program, executor, reason="Program replaced.")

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
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Test",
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
    assessment.justification = "Incomplete evidence"
    assessment.save()
    _attach_risk(assessment, executor, code="EVID-RISK")
    with pytest.raises(ValidationError, match="at least one piece of evidence"):
        submit_assessment(assessment, executor)
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Record",
        upload=evidence_file("https://example.org/evidence"),
    )
    submit_assessment(assessment, executor)
    with pytest.raises(ValidationError, match="may not approve their own assessment"):
        approve_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.assessment_id == assessment.pk
    assert ComplianceFinding.objects.filter(assessment=assessment).count() == 1
    with pytest.raises(ValidationError, match="immutable"):
        assessment.save()


@pytest.mark.django_db
def test_approved_finding_pending_task_reflects_applied_remediation_due_date(catalog_factory, user_factory):
    from work.models import Task

    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST2", name="Institutional 2")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Test",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.PARTIAL
    assessment.actual_maturity = 2
    assessment.justification = "Incomplete evidence"
    assessment.save()
    _attach_risk(assessment, executor, code="REM-RISK")
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Record",
        upload=evidence_file("https://example.org/evidence"),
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
    program = ComplianceProgram.objects.create(code=code, name=f"Program {code}")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Missing control"
    assessment.save()
    _attach_risk(assessment, executor, code="ALRT-RISK")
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
    program = ComplianceProgram.objects.create(code="C5-EXEC", name="Executor and reviewer task")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    schedule_baseline_controls(baseline, executor, first_due=timezone.localdate())
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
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
    assessment.justification = "Missing control"
    assessment.save()
    _attach_risk(assessment, executor, code="ALRT-RISK")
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
    reassign_assessment_reviewer(assessment, executor, reviewer, reason="Reviewer designated")
    assert has_task(reviewer)
    assert not has_task(other_reviewer)


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["approve", "return"])
def test_review_pool_task_opens_on_submission_and_closes_with_the_decision(
    catalog_factory, user_factory, decision
):
    from compliance.services.workflow import return_assessment
    from work.models import TERMINAL_TASK_STATUSES, Task

    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="C7-POOL", name="Review pool task")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Missing control"
    assessment.save()

    def pool_task_open():
        return (
            Task.objects.filter(
                source_type="compliance",
                source_object_id=str(assessment.pk),
                assignee__isnull=True,
                required_capability_id="compliance.programs.review",
            )
            .exclude(status__in=TERMINAL_TASK_STATUSES)
            .exists()
        )

    # Neither waits for the daily reconciliation.
    _attach_risk(assessment, executor, code="POOL-RISK")
    submit_assessment(assessment, executor)
    assert pool_task_open()
    if decision == "approve":
        approve_assessment(assessment, reviewer)
    else:
        return_assessment(assessment, reviewer, "Attach the evidence.")
    assert not pool_task_open()


@pytest.mark.django_db
def test_approved_assessment_keeps_its_review_history(catalog_factory, user_factory, client):
    from compliance.services.workflow import return_assessment

    assessment, executor, reviewer = _submitted_assessment(catalog_factory, user_factory, "C7-HIST")
    return_assessment(assessment, reviewer, "Attach the signed log.")
    submit_assessment(assessment, executor)
    approve_assessment(assessment, reviewer, "The signed log is enough.")

    client.force_login(executor)
    page = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    assert [event.action for event in page.context["review_history"]] == [
        "WORKFLOW_SUBMIT",
        "WORKFLOW_RETURN",
        "WORKFLOW_SUBMIT",
        "WORKFLOW_APPROVE",
    ]
    html = page.content.decode()
    assert "Attach the signed log." in html
    assert "The signed log is enough." in html


@pytest.mark.django_db
def test_reassigning_submitted_assessment_reviewer_enforces_separation(catalog_factory, user_factory):
    from work.models import TERMINAL_TASK_STATUSES, Task

    assessment, executor, reviewer = _submitted_assessment(catalog_factory, user_factory, "REATRIB-AV")
    replacement = user_factory(role=Role.COMPLIANCE_MANAGER)
    # Review-eligible now, so only the campaign-wide separation of duties can refuse the executor.
    executor.role_assignments.create(role_id=Role.COMPLIANCE_MANAGER)

    with pytest.raises(ValidationError, match="cannot reassign"):
        reassign_assessment_reviewer(
            assessment, user_factory(role=Role.VIEWER), replacement, reason="Vacation"
        )
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control"):
        reassign_assessment_reviewer(assessment, reviewer, executor, reason="Vacation")
    reassign_assessment_reviewer(assessment, reviewer, replacement, reason="Vacation")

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

    reassign_finding(finding, reviewer, replacement, reason="Owner change")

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
    _attach_risk(assessment, executor, code="CONCURRENT-RISK")
    create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Record",
        upload=evidence_file("https://example.org/evidence"),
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
def test_assessment_approval_advances_due_date_after_owner_role_is_removed(
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="OWNER-ROLE", name="Role change")
    baseline, item = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Test after role change",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NOT_APPLICABLE
    assessment.actual_maturity = 0
    assessment.justification = "The control does not apply in this cycle."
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
def test_evidence_signature_hash_private_sharing_and_approved_immutability(
    tmp_path, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Evidence",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    outsider = user_factory(role=Role.VIEWER)
    with pytest.raises(ValidationError, match="assigned assessor"):
        create_evidence(
            actor=outsider,
            program=program,
            assessment=assessment,
            title="Unauthorized",
            upload=evidence_file("https://example.org/unauthorized"),
        )
    invalid = SimpleUploadedFile("malware.pdf", b"MZ executable", content_type="application/pdf")
    with pytest.raises(ValidationError, match="Executable files"):
        inspect_evidence_file(invalid)
    upload = SimpleUploadedFile("proof.pdf", _passive_pdf_bytes(), content_type="application/pdf")
    with override_settings(MEDIA_ROOT=tmp_path):
        evidence = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Proof",
            upload=upload,
            erl_code="ERL-01",
        )
        assert evidence.file.name != "proof.pdf"
        assert len(evidence.sha256) == 64
        assert evidence.erl_code == "ERL-01"
        with pytest.raises(ValidationError, match="ERL"):
            create_evidence(
                actor=executor,
                program=program,
                assessment=assessment,
                title="Invalid ERL",
                upload=evidence_file("https://example.org/invalid-erl"),
                erl_code="ERL-999",
            )
        prior = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Previous version",
            upload=evidence_file("https://example.org/previous"),
        )
        successor = create_evidence(
            actor=executor,
            program=program,
            assessment=assessment,
            title="Successor version",
            upload=evidence_file("https://example.org/successor"),
            supersedes=prior,
        )
        evidence_ids = [prior.pk, successor.pk]
        with pytest.raises(ValidationError, match="successor"):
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
        assessment.justification = "Out of scope"
        assessment.save()
        submit_assessment(assessment, executor)
        reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
        approve_assessment(assessment, reviewer)
        evidence.title = "Attempt"
        with pytest.raises(ValidationError, match="cannot be changed"):
            evidence.save()
        with pytest.raises(ValidationError, match="cannot be deleted"):
            evidence.delete()


def _renewed_exception(catalog_factory, user_factory, unit, *, approve_renewal=True):
    from compliance.services.workflow import EXCEPTION_RENEWAL_WINDOW_DAYS as WINDOW

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    fields = {"justification": "Supplier delay", "compensating_controls": "Manual review"}
    current = request_exception(item, unit_manager, valid_until=today + timedelta(days=WINDOW), **fields)
    decide_exception(current, decider, approve=True)
    renewal = request_exception(item, unit_manager, valid_until=today + timedelta(days=90), **fields)
    if approve_renewal:
        decide_exception(renewal, decider, approve=True)
    return item, unit_manager, decider, current, renewal


@pytest.mark.django_db
def test_renewed_exception_leaves_the_expiring_focus_and_both_show_the_renewal(
    catalog_factory, user_factory, unit, client
):
    from django.utils.formats import date_format

    item, _, decider, current, renewal = _renewed_exception(
        catalog_factory, user_factory, unit, approve_renewal=False
    )
    client.force_login(decider)
    listing = reverse("compliance:exception-list")
    # A pending renewal still leaves the exception to act on; an approved one takes over.
    assert list(client.get(listing, {"focus": "expiring"}).context["page"]) == [current]
    assert f"Renewal requested until {date_format(renewal.valid_until, 'SHORT_DATE_FORMAT')}" in (
        client.get(listing).text
    )
    decide_exception(renewal, decider, approve=True)
    assert not list(client.get(listing, {"focus": "expiring"}).context["page"])
    program = reverse("compliance:program-detail", args=[item.baseline.program_id])
    for page in (client.get(listing).text, client.get(program).text):
        assert f"Renewed until {date_format(renewal.valid_until, 'SHORT_DATE_FORMAT')}" in page
        assert (
            f"Renews the exception valid until {date_format(current.valid_until, 'SHORT_DATE_FORMAT')}"
            in page
        )


@pytest.mark.django_db
def test_revoking_a_renewed_exception_warns_first_and_tells_the_requester_once(
    catalog_factory, user_factory, unit, client
):
    from django.utils.formats import date_format

    item, unit_manager, decider, current, renewal = _renewed_exception(catalog_factory, user_factory, unit)
    renewed_until = date_format(renewal.valid_until, "SHORT_DATE_FORMAT")
    client.force_login(decider)
    page = client.get(reverse("compliance:program-detail", args=[item.baseline.program_id])).text
    assert f"Its renewal until {renewed_until} will also be revoked." in page

    revoke_exception(current, user_factory(role=Role.COMPLIANCE_MANAGER), reason="Risk changed level.")
    revoked = list(unit_manager.notifications.filter(dedup_key__endswith=":REVOKED"))
    assert len(revoked) == 1
    assert revoked[0].title == f"Exception repealed: {item.control.code}"
    assert revoked[0].message == f"Risk changed level. Its renewal until {renewed_until} was revoked with it."


@pytest.mark.django_db
def test_rejected_and_revoked_exceptions_show_no_validity(catalog_factory, user_factory, unit, client):
    from django.utils.formats import date_format

    item, unit_manager = _institutional_and_child_exception_setup(catalog_factory, user_factory, unit)
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    exception = request_exception(
        item,
        unit_manager,
        justification="Supplier delay",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=10),
    )
    decide_exception(exception, decider, approve=False, notes="Not enough")
    exception.refresh_from_db()
    client.force_login(decider)
    program = client.get(reverse("compliance:program-detail", args=[item.baseline.program_id])).text
    decided_on = date_format(timezone.localtime(exception.decided_at), "SHORT_DATE_FORMAT")
    assert f"Rejected on {decided_on}" in program and "Rejected up to" not in program
    listing = client.get(reverse("compliance:exception-list")).text
    assert date_format(exception.valid_until, "SHORT_DATE_FORMAT") not in listing


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_deleting_assessment_evidence_takes_graph_before_dependent_rows(
    tmp_path, catalog_factory, user_factory
):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # The program lifecycle guard takes the graph before dependent rows so
    # evidence deletion serializes with archiving and task reconciliation.
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Evidence",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    evidence = create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="Proof",
        upload=evidence_file("https://example.org/p"),
    )
    with advisory_lock_before_rows("compliance_controlassessment", GRAPH_LOCK):
        delete_evidence(actor=executor, evidence=evidence)
    assert not EvidenceArtifact.objects.filter(pk=evidence.pk).exists()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_filled_action_reports_all_missing_fields_at_once(client, execution, unit):
    assessment, _, _, reviewer = execution
    submit_deficiency(client, execution, unit)
    client.force_login(reviewer)
    url = reverse("compliance:assessment-review", args=[assessment.pk, "approve"])

    # A filled action field is the intent: no checkbox error, and every other missing field is named.
    response = client.post(url, {"action_title": "Filled correction"})

    assert response.status_code == 200
    errors = response.context["review_form"].errors
    assert set(errors) == {"action_description", "action_owner", "action_due_date"}
    assert response.context["review_form"]["action_title"].value() == "Filled correction"
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert not assessment.findings.exists()

    # The action fields carry their rule before the submit, and the two deadlines tell apart.
    page = response.content.decode()
    assert (
        page.count('data-required-when="create_action action_title action_description action_due_date"') == 4
    )
    assert "Finding deadline" in page and "Deadline of this action" in page


@pytest.mark.django_db
def test_filled_action_fields_alone_create_the_finding_and_its_action(client, execution, unit, user_factory):
    assessment, _, owner, reviewer = execution
    submit_deficiency(client, execution, unit)
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(reviewer)
    url = reverse("compliance:assessment-review", args=[assessment.pk, "approve"])

    # No "register the first action" box: filling the action is the intent.
    response = client.post(
        url,
        {
            "notes": "Sufficient sample",
            "severity": "HIGH",
            "remediation_due_date": timezone.localdate() + timedelta(days=10),
            "action_title": "Review access",
            "action_description": "Remove undue permissions",
            "action_owner": executor.pk,
            "action_due_date": timezone.localdate() + timedelta(days=5),
        },
    )

    assert response.status_code == 302
    finding = assessment.findings.get()
    action = finding.actions.get()
    assert (action.title, action.owner) == ("Review access", executor)
    assert finding.severity == "HIGH"
