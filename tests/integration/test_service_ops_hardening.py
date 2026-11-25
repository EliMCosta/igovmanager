from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    Capability,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from governance.api import IndicatorMeasurementViewSet
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractStatus,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    MeasurementState,
    PerformanceIndicator,
    Product,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
    TopologyNode,
)
from governance.service_management_models import (
    CapacityMetric,
    ChangePolicy,
    ServiceAgreement,
    ServiceImprovement,
)
from governance.services import service_management as sm_services
from governance.services.oversight import (
    approve_measurement,
    discard_measurement,
    discard_supplier_evaluation,
    return_measurement,
    submit_measurement,
)
from tests.support import releases as release_fixtures
from tests.support.client import refused_post
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution
from tests.support.releases import make_agreement, make_policy, observation_values
from work import routines
from work.models import Project, ProjectStatus, Task, TaskActivity, TaskStatus
from work.reconciliation import reconcile_responsibilities
from work.routine_views import RoutineForm
from work.services import (
    assign_task,
    configure_pool_policy,
    create_project,
    create_task,
    return_task_to_pool,
    update_task,
)

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup

pytestmark = pytest.mark.django_db


def _role_with_codes(code: str, codes: set[str]) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.set(Capability.objects.filter(code__in=codes))
    return role


# ---------------------------------------------------------------------------
# 1. Service Management hardening
# ---------------------------------------------------------------------------


def test_service_management_prepare_contract_review_uses_contract_inspect_rbac(
    client, release_setup, unit, user_factory
):
    s = release_setup
    supplier = Supplier.objects.create(legal_name="SLA Vendor Ltd.")
    contract = Contract.objects.create(
        number="010",
        year=2026,
        supplier=supplier,
        unit=unit,
        object="Managed service support",
        current_end_date=timezone.localdate() + timedelta(days=180),
        current_value=Decimal("10000.00"),
        status=ContractStatus.NORMAL,
    )
    indicator = PerformanceIndicator.objects.create(
        code="SLA-AVAIL",
        name="Contracted availability",
        description="Availability tied to contract",
        unit=unit,
        owner=s["actor"],
        contract=contract,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.OUTPUT,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.00"),
        warning_value=Decimal("98.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Uptime percentage",
    )
    today = timezone.localdate()
    agreement = ServiceAgreement.objects.create(
        title="Contracted SLA",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service,
        revision=1,
        audience="Internal users",
        valid_from=today - timedelta(days=60),
        valid_until=today + timedelta(days=60),
        calendar="24x7",
        availability_target=Decimal("99.00"),
        response_minutes=30,
        resolution_minutes=120,
        contract=contract,
        supplier_commitment="99% uptime guaranteed.",
        indicator=indicator,
    )
    sm_services.approve_record(actor=s["reviewer"], record=agreement)

    # Service manager has SERVICES_MANAGE update, NOT CONTRACTS_INSPECT create.
    svc_role = _role_with_codes(
        "SVC_MGR_ONLY",
        {"portfolio.services.read", "portfolio.services.update"},
    )
    svc_mgr = user_factory(role=None)
    RoleAssignment.objects.create(user=svc_mgr, role=svc_role, unit=unit)

    detail_url = reverse("management:service-management-detail", args=["agreements", agreement.pk])
    client.force_login(svc_mgr)
    page = client.get(detail_url)
    assert page.status_code == 200
    assert "prepare-contract-review" not in dict(page.context["actions"])
    assert "reference_month" not in page.context["form"].fields
    denied = client.post(
        detail_url,
        {
            "operation": "prepare-contract-review",
            "reference_month": today.replace(day=1).isoformat(),
            "gross_amount": "1000.00",
            "recommendation": AcceptanceRecommendation.ACCEPT,
            "notes": "Attempt without contract inspect permission.",
        },
    )
    assert denied.status_code == 403

    # Contract inspector has SERVICES_MANAGE read + CONTRACTS_INSPECT create (no SERVICES_MANAGE update).
    insp_role = _role_with_codes(
        "CONTRACT_INSP_READ_SVC",
        {
            "portfolio.services.read",
            "contracts.inspection.read",
            "contracts.inspection.create",
            "contracts.contracts.read",
        },
    )
    inspector = user_factory(role=None)
    RoleAssignment.objects.create(user=inspector, role=insp_role, unit=unit)

    client.force_login(inspector)
    insp_page = client.get(detail_url)
    assert insp_page.status_code == 200
    assert "prepare-contract-review" in dict(insp_page.context["actions"])
    assert "reference_month" in insp_page.context["form"].fields


def test_service_management_edit_blocks_immutable_approved_and_verified_records(client, release_setup, unit):
    s = release_setup
    policy = make_policy(s, unit)
    agreement = make_agreement(s, unit)
    obs = sm_services.ingest_observation(actor=s["actor"], values=observation_values(s, unit, agreement))
    improvement = ServiceImprovement.objects.get(observation=obs)
    sm_services.record_improvement_action(
        actor=s["actor"], record=improvement, notes="Restored service capacity."
    )
    sm_services.verify_record(
        actor=s["reviewer"], record=improvement, notes="Verified against telemetry.", effective=True
    )

    client.force_login(s["actor"])
    # Strictly immutable kinds are blocked on both GET and POST.
    assert (
        client.get(reverse("management:service-management-edit", args=["observations", obs.pk])).status_code
        == 403
    )
    # Approved and verified records block POST mutation via edit().
    for kind, pk in (
        ("policies", policy.pk),
        ("agreements", agreement.pk),
        ("improvements", improvement.pk),
    ):
        resp = client.post(reverse("management:service-management-edit", args=[kind, pk]), {})
        assert resp.status_code == 403, f"Expected 403 posting edit to immutable {kind}"

    # API empty PATCH on a verified improvement is rejected cleanly (400).
    api_resp = client.patch(
        f"/api/v1/management/service-management/improvements/{improvement.pk}/",
        {},
        content_type="application/json",
    )
    assert api_resp.status_code == 400


def test_service_management_edit_and_api_put_preserve_unreadable_relations(
    client, release_setup, unit, user_factory
):
    s = release_setup
    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=pm,
        code="PRJ-HID",
        title="Hidden project",
        description="Restricted project",
        manager=pm,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    improvement = ServiceImprovement.objects.create(
        title="Initial improvement",
        unit=unit,
        owner=s["actor"],
        project=project,
        expected_result="Better resilience",
        due_date=today + timedelta(days=10),
        source_key="manual:hidden-rel-test",
    )

    # Governance editor can manage improvements in unit, but has NO projects read capability.
    gov_role = _role_with_codes(
        "GOV_NO_PROJECTS",
        {
            "governance.strategy.read",
            "governance.strategy.update",
            "management.tasks.read",
            "management.tasks.execute",
        },
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=gov_role, unit=unit)

    client.force_login(editor)
    api_url = f"/api/v1/management/service-management/improvements/{improvement.pk}/"
    fetched = client.get(api_url)
    assert fetched.status_code == 200
    payload = fetched.json()
    assert payload["project"] is None  # Redacted on read

    # Echoing the GET payload back on PUT must NOT clear the unreadable project link.
    payload["title"] = "Updated via PUT"
    put_resp = client.put(api_url, payload, content_type="application/json")
    assert put_resp.status_code == 200, put_resp.content
    improvement.refresh_from_db()
    assert improvement.title == "Updated via PUT"
    assert improvement.project_id == project.pk

    # HTML edit form disables the unreadable FK and preserves it on save.
    edit_url = reverse("management:service-management-edit", args=["improvements", improvement.pk])
    get_form = client.get(edit_url)
    assert get_form.status_code == 200
    assert get_form.context["form"].fields["project"].disabled is True

    post_form = client.post(
        edit_url,
        {
            "unit": str(unit.pk),
            "owner": str(s["actor"].pk),
            "title": "Updated via HTML",
            "expected_result": "Better resilience",
            "priority": "NORMAL",
            "due_date": (today + timedelta(days=12)).isoformat(),
        },
    )
    assert post_form.status_code == 302
    improvement.refresh_from_db()
    assert improvement.title == "Updated via HTML"
    assert improvement.project_id == project.pk


def test_service_management_m2m_blocks_cross_unit_drift_with_hidden_and_omitted_links(
    client, release_setup, unit, other_unit, user_factory
):
    s = release_setup
    node_a = TopologyNode.objects.get(product=s["new"].product)
    prod_b = Product.objects.create(
        name="Other Unit Product",
        description="Product in other unit",
        purpose="Serve other unit",
        unit=other_unit,
        owner=s["actor"],
        expected_results="Digital service",
    )
    node_b = TopologyNode.objects.get(product=prod_b)
    policy = ChangePolicy.objects.create(
        title="Draft policy",
        unit=unit,
        owner=s["actor"],
        code="DRAFT-M2M",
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
    )
    policy.allowed_nodes.add(node_a)

    # Editor can manage changes in both units, but can read topology ONLY in other_unit (node_a is hidden).
    chg_role = _role_with_codes("CHG_EDIT_BOTH", {"governance.changes.read", "governance.changes.update"})
    topo_role = _role_with_codes("TOPO_READ_ONLY", {"portfolio.topology.read"})
    hidden_editor = user_factory(role=None)
    RoleAssignment.objects.create(user=hidden_editor, role=chg_role, unit=unit)
    RoleAssignment.objects.create(user=hidden_editor, role=chg_role, unit=other_unit)
    RoleAssignment.objects.create(user=hidden_editor, role=topo_role, unit=other_unit)

    api_url = f"/api/v1/management/service-management/policies/{policy.pk}/"
    client.force_login(hidden_editor)
    fetched = client.get(api_url)
    assert fetched.status_code == 200
    assert fetched.json()["allowed_nodes"] == []  # node_a is redacted

    # 1. Moving an existing policy to another unit (passing node_b or omitting allowed_nodes) is rejected.
    hidden_move = client.patch(
        api_url,
        {"unit": str(other_unit.pk), "allowed_nodes": [str(node_b.pk)]},
        content_type="application/json",
    )
    assert hidden_move.status_code == 400
    policy.refresh_from_db()
    assert policy.unit_id == unit.pk
    assert list(policy.allowed_nodes.values_list("pk", flat=True)) == [node_a.pk]

    omitted_move = client.patch(api_url, {"unit": str(other_unit.pk)}, content_type="application/json")
    assert omitted_move.status_code == 400
    policy.refresh_from_db()
    assert policy.unit_id == unit.pk
    assert list(policy.allowed_nodes.values_list("pk", flat=True)) == [node_a.pk]

    # 2. Submitting a cross-unit node while staying in unit is rejected on allowed_nodes.
    cross_node = client.patch(
        api_url,
        {"allowed_nodes": [str(node_b.pk)]},
        content_type="application/json",
    )
    assert cross_node.status_code == 400
    assert "allowed_nodes" in cross_node.json()["error"]["detail"]
    policy.refresh_from_db()
    assert list(policy.allowed_nodes.values_list("pk", flat=True)) == [node_a.pk]

    # 3. Updating title in the same unit preserves hidden node_a cleanly.
    same_unit = client.patch(api_url, {"title": "Draft policy updated"}, content_type="application/json")
    assert same_unit.status_code == 200, same_unit.content
    policy.refresh_from_db()
    assert policy.title == "Draft policy updated"
    assert list(policy.allowed_nodes.values_list("pk", flat=True)) == [node_a.pk]

    # 4. If a retained hidden or omitted M2M link is cross-unit (e.g. unit drift), both omitted PATCH
    #    and explicit M2M PATCH reject re-attaching the mismatched hidden node.
    ChangePolicy.allowed_nodes.through.objects.create(changepolicy=policy, topologynode=node_b)
    unit_a_only_editor = user_factory(role=None)
    RoleAssignment.objects.create(user=unit_a_only_editor, role=chg_role, unit=unit)
    RoleAssignment.objects.create(user=unit_a_only_editor, role=topo_role, unit=unit)
    client.force_login(unit_a_only_editor)
    assert client.get(api_url).json()["allowed_nodes"] == [str(node_a.pk)]  # node_b is hidden

    omitted_drift = client.patch(api_url, {"title": "Drift omitted"}, content_type="application/json")
    assert omitted_drift.status_code == 400
    assert "allowed_nodes" in omitted_drift.json()["error"]["detail"]

    explicit_drift = client.patch(
        api_url,
        {"title": "Drift explicit", "allowed_nodes": [str(node_a.pk)]},
        content_type="application/json",
    )
    assert explicit_drift.status_code == 400
    assert "allowed_nodes" in explicit_drift.json()["error"]["detail"]


def test_service_management_policy_double_revocation_and_inactive_owner_fallback(
    release_setup, unit, user_factory
):
    s = release_setup
    policy = make_policy(s, unit)
    sm_services.revoke_policy(actor=s["reviewer"], record=policy, notes="Superseded.")
    with pytest.raises(ValidationError, match="already revoked"):
        sm_services.revoke_policy(actor=s["reviewer"], record=policy, notes="Second revocation.")

    # Inactive agreement owner should not block SLA breach ingestion.
    agreement = make_agreement(s, unit)
    inactive_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    ServiceAgreement.objects.filter(pk=agreement.pk).update(owner=inactive_owner)
    type(inactive_owner).objects.filter(pk=inactive_owner.pk).update(is_active=False)
    agreement.refresh_from_db()

    obs = sm_services.ingest_observation(
        actor=s["actor"],
        values={**observation_values(s, unit, agreement), "external_id": "evt-inactive-owner"},
    )
    imp = ServiceImprovement.objects.get(observation=obs)
    assert imp.owner_id == s["actor"].pk

    # Capacity observation: inactive metric owner fallback + overflow validation.
    metric = CapacityMetric.objects.create(
        title="CPU headroom",
        unit=unit,
        owner=s["actor"],
        service=s["service"].service,
        resource_kind="TECHNICAL",
        unit_of_measure="cores",
        capacity=Decimal("0.0001"),
        warning_percent=Decimal("80.00"),
        critical_percent=Decimal("95.00"),
    )
    with pytest.raises(ValidationError, match="utilization range"):
        sm_services.ingest_capacity(
            actor=s["actor"],
            values={
                "title": "Overflow sample",
                "unit": unit,
                "owner": s["actor"],
                "metric": metric,
                "source": "prom",
                "external_id": "cap-overflow",
                "measured_at": timezone.now(),
                "value": Decimal("99999999"),
                "evidence": "spike",
            },
        )

    CapacityMetric.objects.filter(pk=metric.pk).update(capacity=Decimal("100.0000"), owner=inactive_owner)
    cap_obs = sm_services.ingest_capacity(
        actor=s["actor"],
        values={
            "title": "Critical sample",
            "unit": unit,
            "owner": s["actor"],
            "metric": metric,
            "source": "prom",
            "external_id": "cap-critical-fallback",
            "measured_at": timezone.now(),
            "value": Decimal("97.0000"),
            "evidence": "high cpu",
        },
    )
    cap_imp = ServiceImprovement.objects.get(capacity_observation=cap_obs)
    assert cap_imp.owner_id == s["actor"].pk


# ---------------------------------------------------------------------------
# 2. Indicators & SLAs hardening
# ---------------------------------------------------------------------------


def _make_indicator(unit, owner, *, code="IND-H1", contract=None):
    if contract is None:
        service = Service.objects.create(
            name=f"Service {code}",
            service_type=ServiceType.BUSINESS,
            description="Service",
            unit=unit,
        )
        scope_kwargs = {"service": service}
    else:
        scope_kwargs = {"contract": contract}
    return PerformanceIndicator.objects.create(
        code=code,
        name=f"Indicator {code}",
        description="Test indicator",
        unit=unit,
        owner=owner,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.OUTPUT,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95.00"),
        warning_value=Decimal("90.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Manual",
        **scope_kwargs,
    )


def _last_closed_month():
    end = timezone.localdate().replace(day=1) - timedelta(days=1)
    start = end.replace(day=1)
    return start, end


def test_indicator_measurement_api_reassign_for_reviewer_only_and_notification_settling(
    client, unit, user_factory
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer_role = _role_with_codes(
        "IND_REVIEW_REASSIGN_ONLY",
        {
            "governance.indicators.read",
            "governance.indicators.review",
            "governance.indicators.approve",
            "governance.indicators.reassign",
        },
    )
    reviewer1 = user_factory(role=None)
    reviewer2 = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer1, role=reviewer_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer2, role=reviewer_role, unit=unit)

    indicator = _make_indicator(unit, author, code="IND-REASSIGN")
    plan_execution(indicator=indicator)
    start, end = _last_closed_month()
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=start,
        period_end=end,
        actual_value=Decimal("96.00"),
        measured_by=author,
    )
    submit_measurement(measurement, author, reviewer1)
    assert Notification.objects.filter(recipient=reviewer1, read_at__isnull=True).exists()

    # Reviewer-only role (without INDICATORS_MANAGE) can reassign via API.
    client.force_login(reviewer1)
    reassigned = client.post(
        f"/api/v1/management/measurements/{measurement.pk}/reassign/",
        {"reviewer": str(reviewer2.pk), "reason": "Coverage handoff"},
        content_type="application/json",
    )
    assert reassigned.status_code == 200, reassigned.content
    measurement.refresh_from_db()
    assert measurement.reviewer_id == reviewer2.pk
    # Previous reviewer's request notification was settled.
    assert not Notification.objects.filter(
        recipient=reviewer1,
        about=f"governance.indicatormeasurement:{measurement.pk}",
        read_at__isnull=True,
    ).exists()

    # Returning settles reviewer2's request notification; approving settles all requests.
    return_measurement(measurement, reviewer2, reason="Need source ref")
    assert not Notification.objects.filter(
        recipient=reviewer2,
        about=f"governance.indicatormeasurement:{measurement.pk}",
        read_at__isnull=True,
    ).exists()
    submit_measurement(measurement, author, reviewer2)
    approve_measurement(measurement, reviewer2)
    assert not Notification.objects.filter(
        about=f"governance.indicatormeasurement:{measurement.pk}",
        read_at__isnull=True,
    ).exists()


def test_indicator_measurement_blocks_indicator_drift_non_contract_deduction_and_stale_edit(
    client, unit, user_factory
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    ind1 = _make_indicator(unit, author, code="IND-DRIFT-1")
    ind2 = _make_indicator(unit, author, code="IND-DRIFT-2")
    plan_execution(indicator=ind1)
    start, end = _last_closed_month()
    measurement = IndicatorMeasurement.objects.create(
        indicator=ind1,
        period_start=start,
        period_end=end,
        actual_value=Decimal("88.00"),
        measured_by=author,
    )

    client.force_login(author)
    # 1. API PATCH cannot switch a measurement's indicator.
    drift_resp = client.patch(
        f"/api/v1/management/measurements/{measurement.pk}/",
        {"indicator": str(ind2.pk)},
        content_type="application/json",
    )
    assert drift_resp.status_code == 400
    assert "indicator" in drift_resp.json()["error"]["detail"]
    measurement.refresh_from_db()
    assert measurement.indicator_id == ind1.pk

    # 2. Non-contract indicator rejects positive deduction_amount via API (form parity).
    ded_resp = client.patch(
        f"/api/v1/management/measurements/{measurement.pk}/",
        {"deduction_amount": "50.00"},
        content_type="application/json",
    )
    assert ded_resp.status_code == 400
    assert "deduction_amount" in ded_resp.json()["error"]["detail"]

    # 3. Submitting measurement blocks web edit POST (cannot reset REVIEW back to DRAFT).
    submit_measurement(measurement, author, reviewer)
    edit_url = reverse("management:measurement-edit", args=[ind1.pk, measurement.pk])
    stale_post = client.post(
        edit_url,
        {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "actual_value": "99.00",
        },
    )
    assert refused_post(stale_post)
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.REVIEW


def test_indicator_measurement_update_queryset_avoids_distinct_for_update(client, rf, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _make_indicator(unit, author, code="IND-PG-LOCK")
    plan_execution(indicator=indicator)
    start, end = _last_closed_month()
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=start,
        period_end=end,
        actual_value=Decimal("91.00"),
        measured_by=author,
    )

    request = rf.patch(f"/api/v1/management/measurements/{measurement.pk}/")
    request.user = author
    viewset = IndicatorMeasurementViewSet()
    viewset.request = request
    viewset.action = "partial_update"
    qs = viewset.get_queryset()
    assert qs.query.distinct is False
    assert qs.query.select_for_update is True
    assert qs.query.select_for_update_of == ("self",)

    client.force_login(author)
    resp = client.patch(
        f"/api/v1/management/measurements/{measurement.pk}/",
        {"actual_value": "93.50"},
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    measurement.refresh_from_db()
    assert measurement.actual_value == Decimal("93.50")


def test_indicator_measurement_discard_enforces_unit_delete_capability_and_active_owner(
    client, unit, user_factory
):
    child = OrganizationUnit.objects.create(code="CHILD-IND", name="Child unit", parent=unit)
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=child)
    indicator = _make_indicator(child, author, code="IND-DEL-SCOPE")
    start, end = _last_closed_month()
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=start,
        period_end=end,
        actual_value=Decimal("95.00"),
        measured_by=author,
    )

    # Strip delete capability from author (keep create/update/read only).
    no_del_role = _role_with_codes(
        "IND_NO_DELETE",
        {"governance.indicators.read", "governance.indicators.create", "governance.indicators.update"},
    )
    RoleAssignment.objects.filter(user=author).delete()
    RoleAssignment.objects.create(user=author, role=no_del_role, unit=child)

    with pytest.raises(PermissionDenied):
        discard_measurement(measurement, author)
    assert IndicatorMeasurement.objects.filter(pk=measurement.pk).exists()

    # Creating an indicator with an inactive owner is rejected; deactivating an existing one still works.
    inactive = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    type(inactive).objects.filter(pk=inactive.pk).update(is_active=False)
    inactive.refresh_from_db()
    svc = Service.objects.create(
        name="Inactive owner check", service_type=ServiceType.BUSINESS, description="d", unit=unit
    )
    bad_ind = PerformanceIndicator(
        code="IND-INACTIVE-OWN",
        name="Bad owner",
        description="desc",
        unit=unit,
        owner=inactive,
        service=svc,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.OUTPUT,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="manual",
    )
    with pytest.raises(ValidationError) as exc_info:
        bad_ind.full_clean(exclude=["definition_hash"])
    assert "owner" in exc_info.value.message_dict

    # Existing indicator whose owner later became inactive can still be deactivated without changing owner.
    PerformanceIndicator.objects.filter(pk=indicator.pk).update(owner=inactive)
    indicator.refresh_from_db()
    indicator.active = False
    indicator.save()
    indicator.refresh_from_db()
    assert indicator.active is False


# ---------------------------------------------------------------------------
# 3. Tasks & Work Workflows hardening
# ---------------------------------------------------------------------------


def test_routine_preserves_unreadable_services_and_scopes_write_units(client, unit, user_factory):
    child = OrganizationUnit.objects.create(code="CHILD-RT", name="Child routine unit", parent=unit)
    creator_role = _role_with_codes(
        "ROUTINE_CREATOR_WITH_SVC",
        {
            "management.tasks.read",
            "management.tasks.create",
            "management.tasks.update",
            "management.tasks.execute",
            "portfolio.services.read",
        },
    )
    parent_mgr = user_factory(role=None)
    RoleAssignment.objects.create(user=parent_mgr, role=creator_role, unit=unit)
    svc = Service.objects.create(
        name="Hidden routine service", service_type=ServiceType.BUSINESS, description="d", unit=unit
    )
    today = timezone.localdate()
    routine = routines.save_routine(
        parent_mgr,
        {
            "title": "Weekly check",
            "description": "Check things",
            "unit": unit,
            "owner": parent_mgr,
            "assignee": parent_mgr,
            "priority": "NORMAL",
            "time_zone": "UTC",
            "services": [svc],
        },
        schedule_values={
            "effective_from": today,
            "start_date": today,
            "frequency": "WEEKLY",
            "interval": 1,
            "weekdays": [today.weekday()],
            "due_after_days": 1,
        },
    )
    assert list(routine.services.values_list("pk", flat=True)) == [svc.pk]

    # Editor with TASKS_MANAGE in parent unit ONLY (no SERVICES_MANAGE read, no write in child unit).
    tasks_only_role = _role_with_codes(
        "TASKS_ONLY_NO_SVC",
        {
            "management.tasks.read",
            "management.tasks.create",
            "management.tasks.update",
            "management.tasks.execute",
        },
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=tasks_only_role, unit=unit)

    # RoutineForm offers only direct write units, NOT inherited child unit.
    form = RoutineForm(actor=editor)
    unit_ids = set(form.fields["unit"].queryset.values_list("pk", flat=True))
    assert unit.pk in unit_ids
    assert child.pk not in unit_ids

    # API PATCH echoing redacted empty services[] preserves the unreadable service link.
    client.force_login(editor)
    api_url = f"/api/v1/tasks/routines/{routine.pk}/"
    fetched = client.get(api_url)
    assert fetched.status_code == 200
    assert fetched.json()["services"] == []  # redacted
    put_resp = client.patch(
        api_url,
        {"title": "Weekly check updated", "services": []},
        content_type="application/json",
    )
    assert put_resp.status_code == 200, put_resp.content
    routine.refresh_from_db()
    assert routine.title == "Weekly check updated"
    assert list(routine.services.values_list("pk", flat=True)) == [svc.pk]

    # Read-only user gets 403 immediately on routine API PATCH (before serializer validation).
    ro_role = _role_with_codes("TASKS_READ_ONLY", {"management.tasks.read"})
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=ro_role, unit=unit)
    client.force_login(reader)
    denied = client.patch(api_url, {"title": ""}, content_type="application/json")
    assert denied.status_code == 403


def test_task_update_move_guards_return_to_pool_idempotency_and_pool_policy_xor(
    client, unit, other_unit, user_factory
):
    full_tasks_role = _role_with_codes(
        "FULL_TASKS_MGR",
        {
            "management.tasks.read",
            "management.tasks.create",
            "management.tasks.update",
            "management.tasks.execute",
            "management.tasks.reassign",
            "portfolio.projects.read",
            "portfolio.projects.create",
            "portfolio.projects.update",
        },
    )
    global_mgr = user_factory(role=None)
    RoleAssignment.objects.create(user=global_mgr, role=full_tasks_role, unit=None)
    unit_a_worker = user_factory(role=None)
    RoleAssignment.objects.create(user=unit_a_worker, role=full_tasks_role, unit=unit)
    today = timezone.localdate()

    # 1. Moving an assigned task to a unit where the assignee has no task access is rejected.
    task = create_task(
        actor=global_mgr,
        title="Unit A task",
        assignee=unit_a_worker,
        unit=unit,
    )
    with pytest.raises(ValidationError) as exc_info:
        update_task(actor=global_mgr, task=task, unit=other_unit)
    assert "assignee" in exc_info.value.message_dict

    # 2. Moving an open task into a closed project is rejected.
    project = create_project(
        actor=global_mgr,
        code="PRJ-CLOSED",
        title="Closed project",
        description="desc",
        manager=global_mgr,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=10),
    )
    Project.objects.filter(pk=project.pk).update(status=ProjectStatus.COMPLETED)
    project.refresh_from_db()
    with pytest.raises(ValidationError, match="closed project"):
        update_task(actor=global_mgr, task=task, project=project)

    # 3. Returning an already-unassigned pool task is rejected without creating duplicate activity.
    pool_role = AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER)
    pool_task = create_task(
        actor=global_mgr,
        title="Pool task",
        unit=unit,
        required_role=pool_role,
    )
    before_count = TaskActivity.objects.filter(task=pool_task, event_type="RETURNED_TO_POOL").count()
    with pytest.raises(ValidationError, match="already in the task pool"):
        return_task_to_pool(actor=global_mgr, task=pool_task, justification="Duplicate return")
    assert TaskActivity.objects.filter(task=pool_task, event_type="RETURNED_TO_POOL").count() == before_count

    # 4. configure_pool_policy rejects passing both required_role and required_capability.
    cap = Capability.objects.get(code="management.tasks.execute")
    with pytest.raises(ValidationError, match="exactly a role or permission"):
        configure_pool_policy(
            actor=global_mgr,
            unit=unit,
            required_role=pool_role,
            required_capability=cap,
            self_claim_enabled=True,
        )

    # 5. Bulk assign checks reassign permission before leaking assignee eligibility.
    no_reassign_role = _role_with_codes(
        "TASK_EXEC_NO_REASSIGN",
        {"management.tasks.read", "management.tasks.execute"},
    )
    executor = user_factory(role=None)
    RoleAssignment.objects.create(user=executor, role=no_reassign_role, unit=unit)
    exec_task = create_task(actor=global_mgr, title="Assigned to executor", assignee=executor, unit=unit)
    other_worker = user_factory(role=None)
    RoleAssignment.objects.create(user=other_worker, role=full_tasks_role, unit=other_unit)
    client.force_login(executor)
    bulk_resp = client.post(
        reverse("management:task-bulk"),
        {
            "action": "assign",
            "selected": [str(exec_task.pk)],
            "assignee": str(other_worker.pk),
            "justification": "Attempted unauthorized reassignment",
        },
        follow=True,
    )
    assert bulk_resp.status_code == 200
    exec_task.refresh_from_db()
    assert exec_task.assignee_id == executor.pk


# ---------------------------------------------------------------------------
# 4. Supplier Performance integration touchpoints
# ---------------------------------------------------------------------------


def test_supplier_evaluation_draft_task_reassignment_and_discard_sync(client, unit, user_factory):
    eval1 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    eval2 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supp_task_mgr_role = _role_with_codes(
        "SUPP_AND_TASK_REASSIGN",
        {
            "management.tasks.read",
            "management.tasks.reassign",
            "governance.supplier-evaluations.read",
            "governance.supplier-evaluations.reassign",
        },
    )
    manager = user_factory(role=None)
    RoleAssignment.objects.create(user=manager, role=supp_task_mgr_role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Integrated Vendor Corp.")
    today = timezone.localdate()

    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=today - timedelta(days=30),
        period_end=today,
        evaluator=eval1,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Draft findings.",
    )
    reconcile_responsibilities({eval1.pk})
    task = Task.objects.get(
        source_object_id=str(evaluation.pk),
        source_snapshot__model_label="governance.supplierevaluation",
    )
    assert task.assignee_id == eval1.pk
    assert task.source_snapshot.get("assignment_field") == "evaluator"

    # Reassigning the evaluation task from Tasks delegates to reassign_supplier_evaluator.
    assign_task(actor=manager, task=task, assignee=eval2, reason="Evaluator on leave")
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == eval2.pk

    # Reassigning without SUPPLIER_EVALUATIONS_MANAGE reassign capability is rejected atomically.
    tasks_only_reassign = _role_with_codes(
        "TASK_REASSIGN_ONLY_NO_SUPP",
        {
            "management.tasks.read",
            "management.tasks.reassign",
            "governance.supplier-evaluations.read",
        },
    )
    limited = user_factory(role=None)
    RoleAssignment.objects.create(user=limited, role=tasks_only_reassign, unit=unit)
    task.refresh_from_db()
    with pytest.raises(ValidationError):
        assign_task(actor=limited, task=task, assignee=eval1, reason="Unauthorized handoff")
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == eval2.pk

    # Discarding the draft evaluation closes the open responsibility task on commit.
    discard_supplier_evaluation(evaluation, eval2)
    task.refresh_from_db()
    assert task.status in {TaskStatus.DONE, TaskStatus.CANCELLED}
