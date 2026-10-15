import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import ChangeAssessment, Product, ReferenceValue, Service, TopologyNode
from governance.release_models import (
    DeploymentTarget,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    VersionDependency,
)
from governance.service_management_models import ChangePolicy
from governance.services.releases import (
    approve_version,
    create_version,
)
from governance.services.service_management import approve_record
from integrations.release_models import ReleaseExecutor
from integrations.release_transport import apply_callback, dispatch_release
from tests.support.governance_oversight import join_change_board


@pytest.fixture
def release_actor(user_factory, unit):
    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="RELEASE_TEST", name="Release manager")
    role.capabilities.add(*Capability.objects.all())
    RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    return actor


@pytest.fixture
def release_reviewer(user_factory, release_actor, unit):
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    join_change_board(unit, reviewer)
    return reviewer


@pytest.fixture
def release_setup(release_actor, release_reviewer, unit, settings):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example"}
    settings.RELEASE_ALLOWED_PRIVATE_ORIGINS = set()
    settings.RELEASE_CALLBACK_BASE_URL = "https://govtic.example"
    product = Product.objects.create(
        name="X",
        description="Product",
        purpose="Serve citizens",
        unit=unit,
        owner=release_actor,
        expected_results="Digital service",
    )
    service = Service.objects.create(
        name="Online Services", description="Digital support", unit=unit, service_type="BUSINESS"
    )
    old = create_version(actor=release_actor, target=product, label="1.0.0")
    approve_version(actor=release_reviewer, version=old)
    new = create_version(actor=release_actor, target=product, label="2.0.0", origin=old)
    approve_version(actor=release_reviewer, version=new)
    sv = create_version(actor=release_actor, target=service, label="2.0.0")
    VersionDependency.objects.create(source=sv, accepted_version=new)
    approve_version(actor=release_reviewer, version=sv)
    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="General")
    executor = ReleaseExecutor.objects.create(
        unit=unit, name="CI", endpoint="https://executor.example/deploy", secret="x" * 40
    )
    release = Release.objects.create(
        code="R1",
        title="Online Services 2",
        unit=unit,
        owner=release_actor,
        justification="Improvement",
        acceptance_criteria="Test approved",
        communication="Notify users",
        deployment_plan="Deploy",
        rollback_plan="Restore previous version",
    )
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Staging",
        target=target,
        executor=executor,
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    for version in [new, sv]:
        item = ReleaseItem.objects.create(release=release, version=version)
        StageItem.objects.create(stage=stage, item=item)
    return {
        "actor": release_actor,
        "reviewer": release_reviewer,
        "old": old,
        "new": new,
        "service": sv,
        "target": target,
        "release": release,
        "stage": stage,
        "executor": executor,
    }


def callback(operation, status="SUCCEEDED", sequence=1, failed=None):
    data = {
        "schema_version": operation.payload.get("schema_version", 1),
        "operation_id": str(operation.pk),
        "event_id": f"event-{sequence}",
        "sequence": sequence,
        "status": status,
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item["version_id"],
                "status": "FAILED" if item["item_key"] == failed else "SUCCEEDED",
                "evidence": "Verified result",
            }
            for item in operation.payload["items"]
        ],
    }
    return apply_callback(
        execution_id=operation.pk, data=data, digest=hashlib.sha256(json.dumps(data).encode()).hexdigest()
    )


def dispatch(operation):
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(202)) as post,
    ):
        dispatch_release({"execution_id": str(operation.pk)})
        post.assert_called_once()
    operation.refresh_from_db()
    return operation


def make_change(s, unit, **values):
    record = ChangeAssessment.objects.create(
        title="Service change",
        unit=unit,
        owner=s["actor"],
        requester=s["actor"],
        change_type=ReferenceValue.objects.get_or_create(
            kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
        )[0],
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(minutes=20),
        likelihood=1,
        **values,
    )
    record.target_nodes.add(TopologyNode.objects.get(product=s["new"].product))
    return record


def conflicting_stage(s, code="R2", title="Conflicting stage"):
    other_release = Release.objects.create(
        code=code,
        title=f"Other release {code}",
        unit=s["target"].unit,
        owner=s["actor"],
        justification="Improvement",
        acceptance_criteria="Test approved",
        communication="Notify users",
        deployment_plan="Deploy",
        rollback_plan="Restore previous version",
        state="DRAFT",
    )
    other_item = ReleaseItem.objects.create(release=other_release, version=s["new"])
    other_stage = ReleaseStage.objects.create(
        release=other_release,
        position=1,
        title=title,
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    StageItem.objects.create(stage=other_stage, item=other_item)
    # Bypass full_clean (which forbids adding items/stages once approved): the
    # readiness conflict check only cares about the release's state column.
    Release.objects.filter(pk=other_release.pk).update(state="APPROVED")
    return other_stage


def make_policy(s, unit, **values):
    record = ChangePolicy.objects.create(
        title="Approved routine",
        unit=unit,
        owner=s["actor"],
        code="ROUTINE",
        revision=1,
        valid_from=timezone.now() - timedelta(days=1),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=1,
        preconditions="Backup verified",
        test_plan="Health check",
        rollback_plan="Restore snapshot",
        review_due=timezone.localdate() + timedelta(days=20),
        **values,
    )
    record.allowed_nodes.add(TopologyNode.objects.get(product=s["new"].product))
    return approve_record(actor=s["reviewer"], record=record)


def make_agreement(s, unit, contract=None):
    from decimal import Decimal

    from governance.models import PerformanceIndicator
    from governance.service_management_models import ServiceAgreement

    indicator = PerformanceIndicator.objects.create(
        code="SLA-TEST",
        name="Availability",
        description="Measured availability",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service if not contract else None,
        contract=contract,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"}
        )[0],
        direction="AT_LEAST",
        target_value=Decimal("99.50"),
        warning_value=Decimal("99.00"),
        periodicity="MONTHLY",
        calculation_method="External measurement",
    )
    agreement = ServiceAgreement.objects.create(
        title="Citizen service",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service,
        audience="Citizens",
        valid_from=timezone.localdate() - timedelta(days=30),
        valid_until=timezone.localdate() + timedelta(days=30),
        calendar="24x7",
        contract=contract,
        supplier_commitment="Contracted service levels" if contract else "",
        availability_target="99.50",
        response_minutes=30,
        resolution_minutes=120,
        indicator=indicator,
    )
    return approve_record(actor=s["reviewer"], record=agreement)


def observation_values(s, unit, agreement, **extra):
    return dict(
        title="Measured service",
        unit=unit,
        owner=s["actor"],
        agreement=agreement,
        source="monitor",
        external_id="event-1",
        period_start=timezone.now() - timedelta(days=1),
        period_end=timezone.now(),
        method="Monitor probe",
        evidence="Monitor export SHA-256",
        quality="INCOMPLETE",
        response_minutes=60,
        **extra,
    )
