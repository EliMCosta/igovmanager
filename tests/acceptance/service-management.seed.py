"""Synthetic service-governance pilot for an isolated acceptance database."""

import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from core.models import AccessRole, Capability, OrganizationUnit, RoleAssignment
from governance.models import Service, TopologyNode
from governance.service_management_models import ChangePolicy, ServiceImprovement
from governance.services.service_management import approve_record

suffix = uuid.uuid4().hex[:8]
unit = OrganizationUnit.objects.create(code=f"SM-{suffix}", name="Service pilot")
role = AccessRole.objects.create(code=f"SM-{suffix}", name="Service pilot responsibilities")
role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
actor = get_user_model().objects.create_user(username=f"service-owner-{suffix}")
reviewer = get_user_model().objects.create_user(username=f"service-reviewer-{suffix}")
for user in (actor, reviewer):
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
service = Service.objects.create(
    name="Citizen portal",
    description="Service governance pilot",
    unit=unit,
    owner=actor,
    service_type="BUSINESS",
)
policy = ChangePolicy.objects.create(
    title="Routine maintenance",
    unit=unit,
    owner=actor,
    code=f"ROUTINE-{suffix}",
    valid_from=timezone.now() - timedelta(days=1),
    valid_until=timezone.now() + timedelta(days=30),
    max_risk_score=10,
    max_duration_minutes=60,
    max_uses=10,
    preconditions="Verified backup",
    test_plan="Successful functional checks",
    rollback_plan="Restore confirmed baseline",
    review_due=timezone.localdate() + timedelta(days=20),
)
policy.allowed_nodes.add(TopologyNode.objects.get(service=service))
policy = approve_record(actor=reviewer, record=policy)
improvement = ServiceImprovement.objects.create(
    title="Restore service response",
    unit=unit,
    owner=actor,
    service=service,
    source_key=f"pilot:{suffix}",
    expected_result="Response within the agreed target",
    due_date=timezone.localdate(),
    started_at=timezone.now(),
    action_taken="Added a second application node",
    action_recorded_at=timezone.now(),
)
client = Client()
client.force_login(reviewer)
print(
    json.dumps(
        {
            "session": client.cookies["sessionid"].value,
            "policy": str(policy.pk),
            "improvement": str(improvement.pk),
            "service": str(service.pk),
        }
    )
)
