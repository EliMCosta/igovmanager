from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram, ControlException, ProgramControl
from compliance.services.programs import activate_baseline
from compliance.services.workflow import (
    close_campaign_with_open_items,
    decide_exception,
    remove_assessment,
    start_campaign,
)
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _campaign(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CAMP", name="Campaigns", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program, name="C1", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    )
    return manager, campaign, campaign.assessments.get()


def test_removing_the_last_open_assessment_completes_the_campaign(
    client, catalog_factory, user_factory, unit
):
    manager, campaign, assessment = _campaign(catalog_factory, user_factory, unit)
    with pytest.raises(ValidationError):
        close_campaign_with_open_items(campaign, manager, reason="Budget")
    with pytest.raises(ValidationError):
        remove_assessment(assessment, manager, reason=" ")
    client.force_login(manager)
    page = client.get(reverse("compliance:campaign-detail", args=[campaign.pk]))
    assert page.context["progress"]["total"] == 1
    client.post(reverse("compliance:assessment-remove", args=[assessment.pk]), {"reason": "Out of scope"})
    assessment.refresh_from_db()
    campaign.refresh_from_db()
    assert (assessment.state, assessment.removal_reason) == ("REMOVIDA", "Out of scope")
    assert campaign.status == "COMPLETED"


def test_approved_exception_takes_the_control_out_of_running_campaigns(catalog_factory, user_factory, unit):
    manager, campaign, assessment = _campaign(catalog_factory, user_factory, unit)
    ProgramControl.objects.filter(pk=assessment.program_control_id).update(classification="MCS")
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    exception = ControlException.objects.create(
        program_control=assessment.program_control,
        requested_by=manager,
        justification="Legacy system retired",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=90),
    )
    decide_exception(exception, decider, approve=True, notes="Ok")
    assessment.refresh_from_db()
    assert assessment.state == "REMOVIDA"
    assert assessment.removal_reason
