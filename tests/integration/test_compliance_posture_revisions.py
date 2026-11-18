from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import AssessmentState, ComplianceProgram, ComplianceReport
from compliance.services.dashboard import compliance_posture, effective_control_rows
from compliance.services.programs import create_next_baseline
from compliance.services.reports import build_report_snapshot
from compliance.services.workflow import start_campaign
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline, evidence_file
from tests.support.grc_integration import activate
from tests.support.procedure_helpers import prepare_procedures

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _approved_under_first_revision(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REV", name="Revisions", unit=unit)
    baseline, _item = configured_baseline(program, release, control, manager)
    activate(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="First cycle",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    type(assessment).objects.filter(pk=assessment.pk).update(
        state=AssessmentState.APPROVED,
        result="CONFORMS",
        actual_maturity=3,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    return manager, program, release, assessment


def _activate_next_revision(program, release, manager):
    program.refresh_from_db()
    next_baseline, _warnings = create_next_baseline(program, release, manager)
    for item in next_baseline.controls.all():
        item.owner = manager
        item.target_maturity = 3
        item.save()
    activate(next_baseline, manager)
    program.refresh_from_db()
    assert program.current_baseline_id == next_baseline.pk
    return next_baseline


def test_posture_keeps_results_approved_under_an_earlier_revision(catalog_factory, user_factory, unit):
    manager, program, release, assessment = _approved_under_first_revision(
        catalog_factory, user_factory, unit
    )
    before = compliance_posture([program])
    assert before["evaluated_count"] == 1
    assert before["maturity"] == {"current": 3.0, "target": 3.0}
    assert before["rows"][0]["assessed_revision"] is None

    _activate_next_revision(program, release, manager)

    [row] = effective_control_rows([program])
    assert row["assessment"].pk == assessment.pk
    assert row["assessed_revision"] == 1
    assert row["result"] == "CONFORMS"
    posture = compliance_posture([program])
    assert posture["evaluated_count"] + posture["retest_due_count"] == 1


def test_report_and_latest_approved_list_survive_a_new_revision(client, catalog_factory, user_factory, unit):
    manager, program, release, assessment = _approved_under_first_revision(
        catalog_factory, user_factory, unit
    )
    _activate_next_revision(program, release, manager)

    report = ComplianceReport(program=program, format="CSV", requested_by=manager)
    snapshot = build_report_snapshot(report)
    assert [row["assessment_id"] for row in snapshot["results"]] == [str(assessment.pk)]

    admin = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(admin)
    url = reverse("compliance:assessment-list")
    response = client.get(url, {"focus": "latest-approved"})
    assert response.status_code == 200
    assert str(assessment.pk) in response.content.decode()

    # A newer result under the new revision replaces the earlier one for the same control.
    prepare_procedures(program)
    retest = start_campaign(
        program=program,
        name="Second cycle",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    ).assessments.get()
    type(retest).objects.filter(pk=retest.pk).update(
        state=AssessmentState.APPROVED,
        result="PARTIAL",
        actual_maturity=2,
        approved_by=manager,
        approved_at=timezone.now() + timedelta(seconds=1),
    )
    content = client.get(url, {"focus": "latest-approved"}).content.decode()
    assert str(retest.pk) in content
    assert str(assessment.pk) not in content
    [row] = effective_control_rows([program])
    assert row["assessment"].pk == retest.pk and row["assessed_revision"] is None


def test_newest_approval_wins_even_when_its_campaign_ran_under_the_earlier_revision(
    client, catalog_factory, user_factory, unit
):
    from compliance.models import ConformityResult, ProgramControl
    from compliance.services.evidence import create_evidence
    from compliance.services.workflow import approve_assessment, submit_assessment

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="OVERLAP", name="Overlap", unit=unit)
    baseline, _item = configured_baseline(program, release, control, manager)
    activate(baseline, manager)
    prepare_procedures(program)
    open_r1 = start_campaign(
        program=program,
        name="Still open under r1",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
        reviewer=reviewer,
    ).assessments.get()

    next_baseline = _activate_next_revision(program, release, manager)
    prepare_procedures(program)
    # Legacy overlap: start_campaign now refuses a control still open elsewhere, so hide r1 briefly.
    r1_state = open_r1.state
    type(open_r1).objects.filter(pk=open_r1.pk).update(state=AssessmentState.APPROVED)
    r2 = start_campaign(
        program=program,
        name="Under r2",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    ).assessments.get()
    type(r2).objects.filter(pk=r2.pk).update(
        state=AssessmentState.APPROVED,
        result="PARTIAL",
        actual_maturity=2,
        approved_by=reviewer,
        approved_at=timezone.now() - timedelta(hours=1),
    )
    type(open_r1).objects.filter(pk=open_r1.pk).update(state=r1_state)
    open_r1.refresh_from_db()

    open_r1.test_runs.update(result="PASS")
    open_r1.result = ConformityResult.CONFORMS
    open_r1.actual_maturity = 3
    open_r1.save()
    create_evidence(
        actor=manager,
        program=program,
        assessment=open_r1,
        title="Evidence",
        upload=evidence_file("https://example.org/e"),
    )
    submit_assessment(open_r1, manager)
    approve_assessment(open_r1, reviewer)

    [row] = effective_control_rows([program])
    assert row["assessment"].pk == open_r1.pk
    assert row["assessed_revision"] == 1
    current = ProgramControl.objects.get(baseline=next_baseline, control=control)
    assert current.next_due is not None and current.next_due > timezone.localdate()

    client.force_login(reviewer)
    content = client.get(reverse("compliance:assessment-list"), {"focus": "latest-approved"}).content.decode()
    assert str(open_r1.pk) in content and str(r2.pk) not in content


def test_unit_central_control_follows_the_parent_retest_cycle(catalog_factory, user_factory, unit):
    from compliance.models import ExecutionMode
    from compliance.services.programs import schedule_baseline_controls
    from compliance.services.workflow import _advance_next_due

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    today = timezone.localdate()
    parent = ComplianceProgram.objects.create(code="ORG", name="Organizational")
    parent_baseline, _item = configured_baseline(
        parent, release, control, manager, mode=ExecutionMode.CENTRAL
    )
    activate(parent_baseline, manager)
    schedule_baseline_controls(parent_baseline, manager, first_due=today - timedelta(days=1))
    child = ComplianceProgram.objects.create(code="UNIT", name="Unit", unit=unit, parent=parent)
    child_baseline, child_item = configured_baseline(
        child, release, control, manager, parent_revision=parent_baseline, mode=ExecutionMode.CENTRAL
    )
    activate(child_baseline, manager)
    prepare_procedures(parent)
    assessment = start_campaign(
        program=parent, name="Retest", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    ).assessments.get()
    type(assessment).objects.filter(pk=assessment.pk).update(
        state=AssessmentState.APPROVED, result="CONFORMS", actual_maturity=3, approved_at=timezone.now()
    )
    _advance_next_due(assessment, today)  # as approve_assessment does

    child_item.refresh_from_db()
    assert child_item.next_due > today
    # A copy left stale by an earlier release still follows the parent's row.
    type(child_item).objects.filter(pk=child_item.pk).update(next_due=today - timedelta(days=1))
    [row] = effective_control_rows([child])
    assert row["assessment"].pk == assessment.pk
    assert not row["retest_due"]
    assert compliance_posture([child])["evaluated_count"] == 1
