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
from tests.support.compliance import configured_baseline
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
        result="CONFORME",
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
    assert before["rows"][0]["assessed_revision"] is None

    _activate_next_revision(program, release, manager)

    [row] = effective_control_rows([program])
    assert row["assessment"].pk == assessment.pk
    assert row["assessed_revision"] == 1
    assert row["result"] == "CONFORME"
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
        result="PARCIAL",
        actual_maturity=2,
        approved_by=manager,
        approved_at=timezone.now() + timedelta(seconds=1),
    )
    content = client.get(url, {"focus": "latest-approved"}).content.decode()
    assert str(retest.pk) in content
    assert str(assessment.pk) not in content
    [row] = effective_control_rows([program])
    assert row["assessment"].pk == retest.pk and row["assessed_revision"] is None
