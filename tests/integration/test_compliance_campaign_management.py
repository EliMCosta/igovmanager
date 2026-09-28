from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import ControlException, ProgramControl
from compliance.services.workflow import (
    close_campaign_with_open_items,
    decide_exception,
    remove_assessment,
)
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def test_removing_every_assessment_cancels_the_campaign(client, catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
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
    assert campaign.status == "CANCELLED" and campaign.cancellation_reason
    from compliance.services.workflow import reassign_assessment_executor

    with pytest.raises(ValidationError):
        reassign_assessment_executor(assessment, manager, manager, reason="Cover")


def test_approved_exception_takes_the_control_out_of_running_campaigns(catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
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
