from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceFinding, ControlAssessment
from compliance.services.findings import finding_verifications
from compliance.services.workflow import start_campaign
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _later_assessment(manager, first, result):
    ControlAssessment.objects.filter(pk=first.pk).update(
        state="APROVADA", result="NAO_CONFORME", approved_at=timezone.now() - timedelta(days=1)
    )
    type(first.campaign).objects.filter(pk=first.campaign_id).update(status="COMPLETED")
    today = timezone.localdate()
    second = start_campaign(
        program=first.campaign.program,
        name="C2",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    ).assessments.get()
    ControlAssessment.objects.filter(pk=second.pk).update(
        state="APROVADA", result=result, approved_at=timezone.now() + timedelta(seconds=5)
    )
    return second


@pytest.mark.parametrize("result,state", [("CONFORME", "verified"), ("PARCIAL", "not_verified")])
def test_later_assessment_verifies_a_finding(client, catalog_factory, user_factory, unit, result, state):
    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program, assessment=first, title="Weak passwords", description="D"
    )
    assert finding_verifications([finding])[finding.pk]["state"] is None
    second = _later_assessment(manager, first, result)
    verification = finding_verifications([finding])[finding.pk]
    assert verification["state"] == state
    assert verification["assessments"] == [second]
    client.force_login(manager)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.context["verification"]["state"] == state
    # A verified correction ends the work; otherwise, without a responsible, assigning one is next.
    action = page.context["next_action"]
    assert b'class="workflow-stepper"' in page.content
    if state == "verified":
        assert action["action"].startswith("Correction verified on") and action["step"] == 5
        assert not action["responsible"]
    else:
        assert action["step"] == 1


def test_not_applicable_does_not_verify(catalog_factory, user_factory, unit):
    manager, _campaign_obj, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=first.campaign.program, assessment=first, title="Weak passwords", description="D"
    )
    _later_assessment(manager, first, "NAO_APLICAVEL")
    assert finding_verifications([finding])[finding.pk]["state"] is None
