from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import AuditEvent, Role
from governance.models import ContinuityPlan, ReferenceValueKind, Service
from governance.services.oversight import approve_continuity_plan, submit_continuity_plan
from tests.support.governance_oversight import reference

pytestmark = pytest.mark.django_db


def test_unchanged_continuity_patch_preserves_approval(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = ContinuityPlan.objects.create(
        code="NOOP",
        title="Recovery",
        unit=unit,
        owner=owner,
        service=Service.objects.create(name="Recovery target", service_type="TECHNICAL", unit=unit),
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Outage",
        recovery_procedure="Restore",
        communication_plan="Notify",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    plan = approve_continuity_plan(submit_continuity_plan(plan, owner, reviewer), reviewer)
    client.force_login(owner)
    url = f"/api/v1/management/continuity/{plan.pk}/"
    before = AuditEvent.objects.filter(object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED").count()
    response = client.patch(url, {"recovery_procedure": "Restore"}, content_type="application/json")
    assert response.status_code == 200, response.content
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    assert (
        AuditEvent.objects.filter(object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED").count() == before
    )
    response = client.patch(
        url, {"recovery_procedure": "Restore and verify"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED" and plan.approved_by == reviewer
    assert (
        AuditEvent.objects.filter(object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED").count()
        == before + 1
    )
