from __future__ import annotations

from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, CapabilityCode, Role, RoleAssignment
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractPerformanceReview,
    ICTPlanKind,
    ICTPlanRevisionState,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    PerformanceIndicator,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningIndicatorCommitment,
    PlanningMode,
    PlanningMonitoringState,
    PlanningScope,
    PlanningVisibility,
    Supplier,
)
from governance.services.oversight import (
    approve_contract_review,
    reassign_contract_review,
    submit_contract_review,
)
from governance.services.oversight import submit_measurement as submit_individual_measurement
from governance.services.planning import (
    ensure_monitor_contributor,
    monitoring_payload,
    set_planning_indicator_measurement,
    submit_plan_revision,
    sync_indicator_commitment,
)
from governance.services.publication import resource_payload
from tests.support.client import institutional_url, without_analysis_html
from tests.support.contract_integrity import month_period
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _grant_legacy_capability as _grant_legacy_capability
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning import _tactical_plan as _tactical_plan


@pytest.mark.django_db
@pytest.mark.parametrize("scope", [PlanningScope.SELECTED_UNITS, PlanningScope.INSTITUTIONAL])
def test_contributor_updates_owned_monitoring_item_without_monitor_role(client, unit, user_factory, scope):
    manager = user_factory(superuser=True, username="monitoring.manager")
    approver = user_factory(superuser=True, username="monitoring.approver")
    contributor_role = AccessRole.objects.create(
        code="PLANNING_MONITOR_CONTRIB_TEST",
        name="Monitoring contributor",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    contributor = user_factory(role=None, username="monitoring.contributor")
    RoleAssignment.objects.create(
        user=contributor,
        role=contributor_role,
        unit=unit,
    )
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit if scope == PlanningScope.SELECTED_UNITS else None,
        suffix="MONITORING-CONTRIBUTOR",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, contributor)
    action, _budget, _risk = _tactical_content(
        revision,
        objective,
        need,
        contributor,
    )
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-CONTRIB-MONITOR"))
    period = revision.monitoring_periods.order_by("period_start").first()

    ensure_monitor_contributor(contributor, cycle, owner_id=contributor.pk)
    with pytest.raises(PermissionDenied):
        ensure_monitor_contributor(contributor, cycle, owner_id=manager.pk)

    client.force_login(contributor)
    detail = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert detail.status_code == 200
    update_url = reverse(
        "management:planning-monitoring-update-create",
        args=[period.pk, "action"],
    )
    assert update_url in without_analysis_html(detail.content.decode())
    assert "Close period and submit" not in without_analysis_html(detail.content.decode())

    response = client.post(
        update_url,
        {
            "action": str(action.pk),
            "status": PlanningActionStatus.ACTIVE,
            "progress_percent": 20,
            "narrative": "Update recorded by the owner.",
            "evidence_url": "",
        },
    )
    assert response.status_code == 302
    assert PlanningActionUpdate.objects.filter(
        period=period,
        action=action,
        updated_by=contributor,
    ).exists()


@pytest.mark.django_db
def test_indicator_commitment_rules_sync_reuse_contextual_target_and_cancel_provisional(
    client, unit, user_factory
):
    manager = user_factory(superuser=True, username="commitment.manager")
    approver = user_factory(superuser=True, username="commitment.approver")
    outsider = user_factory(
        role=Role.GOVERNANCE_MANAGER,
        username="commitment.outsider",
    )
    contract_reviewer = user_factory(
        role=Role.CONTRACT_MANAGER,
        unit=unit,
        username="commitment.contract.reviewer",
    )
    restricted_blind_admin = user_factory(
        role=Role.ADMIN,
        username="commitment.contract.admin",
    )
    backup_approver = user_factory(
        superuser=True,
        username="commitment.backup.approver",
    )
    cycle = _cycle(
        mode=PlanningMode.SEPARATE,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="INDICATOR-RULES",
    )
    RoleAssignment.objects.create(user=manager, role=Role.CONTRACT_INSPECTOR, unit=unit)
    RoleAssignment.objects.create(user=approver, role=Role.CONTRACT_MANAGER, unit=unit)
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    revision = _revision(strategic_plan, foundation, manager)
    objective, commitment = _strategic_content(revision, manager)
    commitment.target_value = Decimal("99.0000")
    commitment.visibility = PlanningVisibility.RESTRICTED
    commitment.save()

    wrong_cadence = PerformanceIndicator.objects.create(
        code="IND-WRONG-CADENCE",
        name="Indicator with incompatible cadence",
        description="Cannot be linked to the cycle.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Monthly calculation.",
    )
    annual_index = PerformanceIndicator.objects.create(
        code="IND-ANNUAL-INDEX",
        name="Annual index measured in some periods",
        description="Annual index in a plan with a shorter cadence.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Annual calculation.",
    )
    with pytest.raises(ValidationError, match="periodicity of the indicator"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_cadence,
            baseline_value=Decimal("80"),
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    wrong_level = PerformanceIndicator.objects.create(
        code="IND-WRONG-LEVEL",
        name="Operational indicator in the strategic plan",
        description="Incompatible level.",
        unit=None,
        owner=manager,
        objective=objective.objective,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Calculation.",
    )
    with pytest.raises(ValidationError, match="indicator management level"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=revision,
            objective=objective,
            indicator=wrong_level,
            baseline_value=Decimal("80"),
            target_value=Decimal("90"),
            target_date=revision.end_date,
        )

    supplier = Supplier.objects.create(legal_name="Restricted indicator supplier")
    contract = Contract.objects.create(
        number="77",
        year=2026,
        object="Service measured in planning",
        supplier=supplier,
        unit=unit,
    )
    contract_indicator = PerformanceIndicator.objects.create(
        code="IND-CONTRACT-RESTRICTED",
        name="Restricted contract indicator",
        description="Indicator used to validate monitoring consumers.",
        unit=unit,
        owner=manager,
        contract=contract,
        unit_of_measure=commitment.indicator.unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.INPUT,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Consolidated contract calculation.",
    )
    contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=revision,
        objective=objective,
        indicator=contract_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95"),
        target_date=revision.end_date,
        visibility=PlanningVisibility.RESTRICTED,
    )

    accepted_hash = commitment.definition_hash
    accepted_name = commitment.indicator.name
    manager.first_name = "Renamed"
    manager.last_name = "Manager"
    manager.save(update_fields=["first_name", "last_name"])
    commitment.indicator.name = "Name changed only in memory"
    commitment.indicator.active = False
    commitment.indicator.save(update_fields=["active"])
    commitment.indicator.refresh_from_db()
    commitment.refresh_from_db()
    assert commitment.indicator.name == accepted_name
    assert commitment.indicator.definition_hash == accepted_hash
    assert not commitment.definition_stale

    commitment.indicator.active = True
    commitment.indicator.description = "Canonical definition revised by the indicator manager."
    commitment.indicator.save()
    commitment.refresh_from_db()
    assert commitment.definition_stale
    assert commitment.definition_hash == accepted_hash
    with pytest.raises(ValidationError, match="Accept the current definition"):
        submit_plan_revision(revision, manager, approver)
    sync_indicator_commitment(commitment, manager)
    commitment.refresh_from_db()
    assert not commitment.definition_stale
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {**{"tab": "plan", "section": "strategy"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    strategy_body = without_analysis_html(strategy_page.content.decode())
    assert (
        reverse(
            "management:planning-content-edit",
            args=["indicator", revision.pk, commitment.pk],
        )
        in strategy_body
    )
    assert (
        reverse(
            "management:planning-content-delete",
            args=["indicator", commitment.pk],
        )
        in strategy_body
    )
    commitment.indicator.active = False
    commitment.indicator.save(update_fields=["active"])
    edit_page = client.get(
        institutional_url(
            reverse(
                "management:planning-content-edit",
                args=["indicator", revision.pk, commitment.pk],
            )
        )
    )
    assert edit_page.status_code == 200
    offered = {item.pk for item in edit_page.context["form"].fields["indicator"].queryset}
    assert commitment.indicator_id in offered
    # The plan cadence or a multiple of it, matching the model rule.
    assert annual_index.pk in offered and wrong_cadence.pk not in offered
    commitment.indicator.active = True
    commitment.indicator.save(update_fields=["active"])

    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-INDICATOR-RULES"))
    revision.refresh_from_db()
    frozen_snapshot = revision.snapshot

    commitment.indicator.direction = IndicatorDirection.AT_MOST
    commitment.indicator.save(update_fields=["direction"])

    tactical_plan = _tactical_plan(cycle)
    tactical_revision = _revision(
        tactical_plan,
        foundation,
        manager,
        strategic=revision,
    )
    with pytest.raises(ValidationError, match="IT strategic objectives of the same revision"):
        PlanningIndicatorCommitment.objects.create(
            plan_revision=tactical_revision,
            objective=objective,
            indicator=commitment.indicator,
            baseline_value=Decimal("80"),
            target_value=Decimal("99"),
            target_date=tactical_revision.end_date,
        )

    period = revision.monitoring_periods.order_by("period_start").first()
    approved_measurement = IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=period.period_start,
        period_end=period.period_end,
        actual_value=Decimal("99.5000"),
        measured_by=manager,
        state="APPROVED",
        approved_by=approver,
        approved_at=timezone.now(),
    )
    link = set_planning_indicator_measurement(
        period,
        manager,
        commitment=commitment,
        existing_measurement=approved_measurement,
        narrative="Central measurement reused.",
    )
    contract_link = set_planning_indicator_measurement(
        period,
        manager,
        commitment=contract_commitment,
        actual_value=Decimal("96"),
        narrative="Restricted contract measurement.",
    )
    IndicatorMeasurement.objects.filter(pk=contract_link.measurement_id).update(
        state="APPROVED",
        approved_by=approver,
        approved_at=timezone.now(),
    )
    assert approved_measurement.result == "MET"
    assert link.result == "MET"
    assert link.measurement_id == approved_measurement.pk
    IndicatorMeasurement.objects.filter(pk=approved_measurement.pk).update(source_monitoring_period=period)
    revision.monitoring_periods.filter(pk=period.pk).update(state=PlanningMonitoringState.APPROVED)
    approved_measurement.refresh_from_db()
    contract_review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(period.period_end.replace(day=1)),
        prepared_by=manager,
        summary="Oversight based on restricted monitoring.",
        gross_amount=Decimal("1000"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    contract_review.measurements.add(contract_link.measurement)
    with pytest.raises(ValidationError, match="outside the visible scope"):
        submit_contract_review(contract_review, manager, contract_reviewer)
    submit_contract_review(contract_review, manager, approver)
    with pytest.raises(ValidationError, match="outside the visible scope"):
        reassign_contract_review(
            contract_review,
            manager,
            contract_reviewer,
            reason="Reassignment without access to restricted content.",
        )
    with pytest.raises(ValidationError, match="permission to reassign"):
        reassign_contract_review(
            contract_review,
            restricted_blind_admin,
            backup_approver,
            reason="Administrator without access to restricted content.",
        )
    approve_contract_review(contract_review, approver)
    client.force_login(contract_reviewer)
    assert (
        client.get(f"/api/v1/portfolio/contracts/performance-reviews/{contract_review.pk}/").status_code
        == 404
    )
    contract_page = client.get(institutional_url(reverse("management:contract-detail", args=[contract.pk])))
    assert contract_page.status_code == 200
    assert contract_review.pk not in {item.pk for item in contract_page.context["performance_reviews"]}
    with pytest.raises(ValidationError, match="no longer available"):
        resource_payload(commitment.indicator)
    accepted_monitoring = monitoring_payload(period)
    commitment.indicator.code = "IND-CANONICAL-RENAMED"
    commitment.indicator.save(update_fields=["code"])
    assert monitoring_payload(period) == accepted_monitoring
    assert accepted_monitoring["indicators"][0]["code"] == "IND-001"
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    monitoring_page = client.get(
        institutional_url(reverse("management:planning-monitoring-detail", args=[period.pk]))
    )
    assert monitoring_page.status_code == 200
    assert "IND-001" in without_analysis_html(monitoring_page.content.decode())
    assert "IND-CANONICAL-RENAMED" not in without_analysis_html(monitoring_page.content.decode())
    strategy_page = client.get(
        reverse("management:planning-cycle-detail", args=[cycle.pk]),
        {
            **{"tab": "plan", "section": "strategy", "revision": revision.pk},
            "scope_content": "institutional",
            "scope_unit": "all",
        },
    )
    assert strategy_page.status_code == 200
    assert "IND-001" in without_analysis_html(strategy_page.content.decode())
    assert "IND-CANONICAL-RENAMED" not in without_analysis_html(strategy_page.content.decode())

    provisional_period = revision.monitoring_periods.order_by("period_start")[1]
    provisional_link = set_planning_indicator_measurement(
        provisional_period,
        manager,
        commitment=commitment,
        actual_value=Decimal("98.5000"),
        source_reference="RESTRICTED-PLANNING-SOURCE",
        narrative="Provisional measurement that will be cancelled.",
    )
    with pytest.raises(ValidationError, match="originated in the planning"):
        submit_individual_measurement(
            provisional_link.measurement,
            manager,
            approver,
        )
    edit_response = client.get(
        institutional_url(
            reverse(
                "management:planning-monitoring-update-edit",
                args=[provisional_period.pk, "indicator", provisional_link.pk],
            )
        )
    )
    assert edit_response.status_code == 200
    assert edit_response.context["form"].fields["commitment"].disabled
    indicator_page = client.get(
        institutional_url(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    )
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id in {item.pk for item in indicator_page.context["measurements"]}
    assert commitment.pk in {item.pk for item in indicator_page.context["commitments"]}
    # Revisions of the same plan read apart (IND-17).
    revision = commitment.plan_revision
    assert f"Revision {revision.revision} · {revision.get_state_display()}" in indicator_page.content.decode()

    client.force_login(outsider)
    assert (
        client.get(f"/api/v1/management/measurements/{provisional_link.measurement_id}/").status_code == 404
    )
    indicator_page = client.get(
        institutional_url(reverse("management:indicator-detail", args=[commitment.indicator_id]))
    )
    assert indicator_page.status_code == 200
    assert provisional_link.measurement_id not in {item.pk for item in indicator_page.context["measurements"]}
    assert not list(indicator_page.context["commitments"])
    indicator_list = client.get(institutional_url(reverse("management:indicator-list")))
    listed_indicator = next(
        item for item in indicator_list.context["page"] if item.pk == commitment.indicator_id
    )
    assert listed_indicator.dashboard_actual is None
    assert listed_indicator.dashboard_result == "NO_DATA"

    second_revision = _revision(
        strategic_plan,
        foundation,
        manager,
        predecessor=revision,
    )
    second_objective, _second_commitment = _strategic_content(
        second_revision,
        manager,
    )
    reusable_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=second_revision,
        objective=second_objective,
        indicator=commitment.indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("99.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    broadened_contract_commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=second_revision,
        objective=second_objective,
        indicator=contract_indicator,
        baseline_value=Decimal("80"),
        target_value=Decimal("95.0000"),
        target_date=second_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
    )
    with pytest.raises(ValidationError, match="commitment.*unchangeable"):
        set_planning_indicator_measurement(
            provisional_period,
            manager,
            commitment=reusable_commitment,
            existing_link=provisional_link,
            actual_value=Decimal("97.0000"),
        )
    submit_plan_revision(second_revision, manager, approver)
    _approve_plan(second_revision, approver, **_decision("ATA-INDICATOR-RULES-2"))
    contributor_role = AccessRole.objects.create(
        code="PLAN_RESTRICTED_MEASURE_TEST",
        name="Contributor without restricted access",
    )
    _grant_legacy_capability(contributor_role, CapabilityCode.PLANNING_CONTRIBUTE)
    RoleAssignment.objects.create(
        user=outsider,
        role=contributor_role,
        unit=unit,
    )
    forbidden_edit = client.get(
        institutional_url(
            reverse(
                "management:planning-monitoring-update-edit",
                args=[provisional_period.pk, "indicator", provisional_link.pk],
            )
        )
    )
    assert forbidden_edit.status_code == 403
    commitment.indicator.owner = outsider
    commitment.indicator.save(update_fields=["owner"])
    # The second revision resumes monitoring after the approved period; the reuse guards below
    # still apply to any period of it covering the measurement's dates.
    second_revision.refresh_from_db()
    matching_period, _created = second_revision.monitoring_periods.get_or_create(
        period_start=period.period_start,
        period_end=period.period_end,
        defaults={"due_date": period.due_date},
    )
    with pytest.raises(ValidationError, match="increase the visibility"):
        set_planning_indicator_measurement(
            matching_period,
            manager,
            commitment=broadened_contract_commitment,
            existing_measurement=contract_link.measurement,
        )
    with pytest.raises(PermissionDenied, match="out of its scope"):
        set_planning_indicator_measurement(
            matching_period,
            outsider,
            commitment=reusable_commitment,
            existing_measurement=approved_measurement,
        )
    provisional_period.refresh_from_db()
    provisional_link.measurement.refresh_from_db()
    revision.refresh_from_db()
    assert revision.state == ICTPlanRevisionState.SUPERSEDED
    assert provisional_period.state == PlanningMonitoringState.CANCELLED
    assert provisional_link.measurement.state == "CANCELLED"
    approved_measurement.refresh_from_db()
    assert approved_measurement.state == "APPROVED"
    assert revision.snapshot == frozen_snapshot
