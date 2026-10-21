from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import CapabilityCode, Notification, NotificationSeverity, Role
from core.permissions import action_capability_candidates
from core.review import notify
from governance.models import Application, ChangeAssessment, ChangeStatus, ReferenceValueKind
from governance.services.grc_work import finish_task, pending_task
from governance.services.oversight import (
    assess_change,
    close_change,
    decide_change,
    reassign_change,
    return_change,
)
from governance.services.releases import create_version
from tests.support import compliance as compliance_cases
from tests.support import releases as release_fixtures
from tests.support.governance_oversight import join_change_board, reference
from tests.support.institutional_grc import grc_case as _fixture_grc_case

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup
grc_case = _fixture_grc_case
catalog_factory = compliance_cases.catalog_factory

pytestmark = pytest.mark.django_db


def _change(unit, owner, code):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference=code,
        title=f"Change {code}",
        description="Certificate rotation.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
    )
    change.target_nodes.add(
        Application.objects.create(name=f"Bus {code}", description="Bus", unit=unit).topology_node
    )
    return change


def _request(recipient, about):
    """The notice a recipient got to act on ``about``."""
    return Notification.objects.get(recipient=recipient, about=_label(about))


def _label(record):
    return f"{record._meta.label_lower}:{record.pk}"


def test_request_settles_when_its_task_closes(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change, other = _change(unit, owner, "CHG-A"), _change(unit, owner, "CHG-B")
    join_change_board(unit, decider)
    assess_change(change, owner, decider)
    assess_change(other, owner, decider)

    asked = _request(decider, change)
    # A request to act, not an item of information.
    assert asked.severity == NotificationSeverity.ACTION
    assert asked.read_at is None and _request(decider, other).read_at is None

    decide_change(change, decider, approve=True, notes="Risk accepted by the committee.")

    asked.refresh_from_db()
    assert asked.read_at is not None
    # The decision on one change leaves the request about the other one waiting.
    assert _request(decider, other).read_at is None


def test_everyone_who_shared_the_task_is_answered_when_it_closes(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-S")
    join_change_board(unit, decider)
    assess_change(change, owner, decider)
    # The owner follows the decision, with a request of their own about the same change.
    notify(owner, key=f"shared:{change.pk}", title="Prepare", message="Prepare", link="/", about=change)
    assert _request(decider, change).read_at is None and _request(owner, change).read_at is None

    # Nobody has anything left to do on a cancelled change.
    close_change(change, owner, outcome=ChangeStatus.CANCELLED, notes="Scope cancelled before approval.")

    assert _request(decider, change).read_at is not None
    assert _request(owner, change).read_at is not None


def test_a_return_stays_a_warning_and_settles_once_the_correction_is_resent(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-R")
    join_change_board(unit, decider)
    assess_change(change, owner, decider)
    return_change(change, decider, reason="Add the rollback plan.")

    returned = _request(owner, change)
    assert returned.severity == NotificationSeverity.WARNING and returned.read_at is None

    change.refresh_from_db()
    assess_change(change, owner, decider)

    returned.refresh_from_db()
    assert returned.read_at is not None


def test_reassignment_settles_only_the_previous_assignees_request(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    administrator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-M")
    join_change_board(unit, first, second)
    assess_change(change, owner, first)
    assert _request(first, change).read_at is None

    reassign_change(change, administrator, second, reason="The first reviewer is away.")

    assert _request(first, change).read_at is not None
    # The new reviewer's own request is still waiting for them.
    assert _request(second, change).read_at is None
    assert _request(second, change).severity == NotificationSeverity.ACTION


def test_a_pool_task_settles_the_request_of_every_recipient(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, "CHG-P")
    pending_task(
        change,
        required_capability=action_capability_candidates(CapabilityCode.CHANGES_REVIEW, "approve")[0],
        title="Decide the change",
        url="/manage/tasks/",
        unit_id=unit.pk,
    )
    for person in (first, second):
        notify(
            person,
            key=f"pool:{change.pk}:{person.pk}",
            title="Decide",
            message="Decide",
            link="/",
            about=change,
        )

    finish_task(change)

    assert _request(first, change).read_at is not None and _request(second, change).read_at is not None


def test_syncing_one_approver_keeps_the_requests_of_the_approver_who_still_holds_the_work(
    release_setup, user_factory, unit, django_capture_on_commit_callbacks
):
    from core.models import AccessRole, RoleAssignment
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    s = release_setup
    second = user_factory(role=None)
    RoleAssignment.objects.create(user=second, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    approvers = {s["reviewer"], second}
    with django_capture_on_commit_callbacks(execute=True):
        versions = [
            create_version(actor=s["actor"], target=s["service"].service, label=label)
            for label in ("3.0.0", "3.0.1")
        ]
    tasks = Task.objects.filter(source_object_id__in=[str(v.pk) for v in versions])
    assert tasks.count() == 2 and {t.assignee_id for t in tasks} <= {u.pk for u in approvers}
    holder = next(user for user in approvers if tasks.filter(assignee=user).exists())
    other = (approvers - {holder}).pop()
    asked = Notification.objects.filter(recipient=holder, about__in=[_label(v) for v in versions])
    assert asked.count() == 2 and not asked.exclude(read_at=None).exists()

    # Syncing only the other approver leaves each task with its holder, who is still an approver.
    reconcile_responsibilities({other.pk})

    assert tasks.filter(assignee=holder).count() == 2
    assert not asked.exclude(read_at=None).exists()


def test_resending_a_returned_revision_answers_the_return_notice(unit, user_factory):
    from governance.models import GuidingDocument
    from governance.services.guiding_documents import return_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "3")
    document = GuidingDocument.objects.create(code="POL-RESEND", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    return_revision(revision, reviewer, reason="Cite the legal basis.")
    returned = _request(author, revision)
    assert returned.severity == NotificationSeverity.WARNING and returned.read_at is None

    revision.refresh_from_db()
    submit_revision(revision, author, reviewer)

    returned.refresh_from_db()
    assert returned.read_at is not None


def _accepted_above_appetite(unit, owner, *, until=None):
    from governance.models import RiskResponse
    from governance.services.risks import record_risk_snapshot
    from tests.support.risk_governance import create_risk

    # Residual 9: above the appetite (6), within tolerance and below the escalation threshold (12).
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT, residual_probability=3, residual_impact=3)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Treating costs more.",
        accepted_until=until or timezone.localdate() + timedelta(days=90),
    )
    return risk


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "returned"])
def test_a_risk_acceptance_asks_the_second_line_to_act_until_it_decides(unit, user_factory, approve):
    from governance.services.risks import approve_risk_acceptance, return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = _accepted_above_appetite(unit, owner)
    asked = _request(manager, risk)
    assert asked.severity == NotificationSeverity.ACTION and asked.read_at is None

    if approve:
        approve_risk_acceptance(risk, manager)
    else:
        return_risk_acceptance(risk, manager, reason="Treat it instead.")

    asked.refresh_from_db()
    assert asked.read_at is not None


def test_a_returned_acceptance_settles_when_the_owner_resubmits_and_dates_follow_the_reader(
    unit, user_factory
):
    from django.utils import translation

    from core.models import UserIdentity
    from governance.services.risks import record_risk_snapshot, return_risk_acceptance

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    UserIdentity.objects.filter(user=owner).update(preferred_language="en")
    UserIdentity.objects.filter(user=manager).update(preferred_language="pt-br")
    risk = _accepted_above_appetite(unit, owner)
    return_risk_acceptance(risk, manager, reason="Treat it instead.")
    returned = _request(owner, risk)
    assert returned.severity == NotificationSeverity.WARNING and returned.read_at is None

    # A day after the 12th, so the English month/day order cannot pass for day/month.
    until = next(day for n in range(60, 75) if (day := timezone.localdate() + timedelta(days=n)).day > 12)
    # The owner resubmits from an English session.
    with translation.override("en"):
        record_risk_snapshot(risk, owner, rationale="Kept.", accepted_until=until)

    returned.refresh_from_db()
    assert returned.read_at is not None
    resubmitted = Notification.objects.get(recipient=manager, about=_label(risk), read_at=None)
    assert resubmitted.severity == NotificationSeverity.ACTION
    # The Brazilian reader sees the date as dd/mm/yyyy, whatever language the owner wrote in.
    assert until.strftime("%d/%m/%Y") in resubmitted.message
    with translation.override("pt-br"):
        assert until.strftime("%d/%m/%Y") in resubmitted.display_message


def test_an_assessment_asks_its_executor_then_its_reviewer_and_settles_through_the_review(
    grc_case, user_factory
):
    from compliance.services.workflow import (
        approve_assessment,
        return_assessment,
        start_campaign,
        submit_assessment,
    )

    owner, reviewer, baseline, _test, risk = grc_case
    today = timezone.localdate()
    campaign = start_campaign(
        program=baseline.program,
        name="Review",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=owner,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    assessment.result, assessment.actual_maturity, assessment.justification = "NONCONFORMING", 0, "Failed"
    assessment.save()
    assessment.test_runs.update(result="FAIL")
    assessment.risks.add(risk)
    assigned = _request(owner, assessment)
    assert assigned.severity == NotificationSeverity.ACTION

    submit_assessment(assessment, owner)
    assigned.refresh_from_db()
    submitted = _request(reviewer, assessment)
    assert assigned.read_at is not None
    assert submitted.severity == NotificationSeverity.ACTION and submitted.read_at is None

    return_assessment(assessment, reviewer, "Attach the sample.")
    submitted.refresh_from_db()
    returned = Notification.objects.get(recipient=owner, about=_label(assessment), read_at=None)
    assert submitted.read_at is not None and returned.severity == NotificationSeverity.WARNING

    submit_assessment(assessment, owner)
    returned.refresh_from_db()
    assert returned.read_at is not None
    approve_assessment(assessment, reviewer)
    assert not Notification.objects.filter(about=_label(assessment), read_at=None).exists()
    # The finding the failure opened asks its owner to act.
    finding = assessment.findings.get()
    assert Notification.objects.get(about=_label(finding)).severity == NotificationSeverity.ACTION


def test_finding_and_audit_request_assignments_settle_once_answered(tmp_path, user_factory):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import override_settings

    from compliance.models import ComplianceProgram
    from compliance.services.diligences import (
        create_external_audit_diligence,
        create_external_audit_engagement,
        submit_diligence_response,
    )
    from compliance.services.findings import (
        create_external_audit_report,
        create_external_finding,
        review_finding_response,
        send_finding_response,
        submit_finding_response,
    )
    from tests.support.compliance import _passive_pdf_bytes

    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-REQ", name="External requests")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-REQ",
        title="Annual audit",
        audit_firm="Contracted Audit Ltd.",
        scope="IT governance.",
        starts_on=today - timedelta(days=3),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=second_line,
        reference="REQ-01",
        title="Access list",
        request_text="Send the access review.",
        received_on=today,
        response_due_date=today + timedelta(days=10),
        owner=owner,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="RAI-REQ",
            title="Annual report",
            issued_on=today - timedelta(days=2),
            received_on=today - timedelta(days=2),
            response_due_date=today + timedelta(days=10),
            upload=SimpleUploadedFile("report.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
        )
    finding = create_external_finding(
        report=report,
        actor=second_line,
        reference="ACH-REQ",
        title="Missing review",
        description="The review was not evidenced.",
        severity="HIGH",
        owner=owner,
    )
    for record in (finding, diligence):
        assert _request(owner, record).severity == NotificationSeverity.ACTION

    submit_diligence_response(diligence, owner, response_text="Access review attached.")
    response = submit_finding_response(finding, owner, response_text="The review is now scheduled.")

    # Answered: the owner's requests to prepare them are done.
    for record in (finding, diligence):
        assert _request(owner, record).read_at is not None
    to_review = _request(second_line, response)
    assert to_review.severity == NotificationSeverity.ACTION and to_review.read_at is None

    review_finding_response(response, second_line, approve=False, notes="Name the reviewer.")
    to_review.refresh_from_db()
    rejected = Notification.objects.get(recipient=owner, about=_label(finding), read_at=None)
    assert to_review.read_at is not None and rejected.severity == NotificationSeverity.WARNING

    response = submit_finding_response(finding, owner, response_text="The CISO reviews it quarterly.")
    rejected.refresh_from_db()
    assert rejected.read_at is not None
    review_finding_response(response, second_line, approve=True)
    send_finding_response(response, second_line, delivery_reference="OF-12")
    # Outcomes inform; they ask nothing.
    outcomes = Notification.objects.filter(recipient=owner, dedup_key__contains=str(response.pk))
    assert {notice.severity for notice in outcomes} == {NotificationSeverity.INFO}
    assert outcomes.count() == 2
