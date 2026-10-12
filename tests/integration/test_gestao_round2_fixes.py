from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone, translation

from core.models import Role
from governance.models import (
    ContinuityPlan,
    ContinuityPlanStatus,
    IndicatorDirection,
    IndicatorPeriodicity,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
)
from governance.services.oversight import approve_continuity_plan, submit_continuity_plan
from tests.support.governance_oversight import reference
from work.execution import planning_link_required
from work.models import Task, TaskActivity
from work.reconciliation import reconcile_responsibilities
from work.services import close_source_task


def _indicator(unit, owner, code="R2-KPI", **extra):
    service = Service.objects.create(
        name=f"{code} service", service_type=ServiceType.TECHNICAL, description="Service", unit=unit
    )
    return PerformanceIndicator.objects.create(
        service=service,
        code=code,
        name="Round two indicator",
        description="Test indicator",
        unit=unit,
        owner=owner,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Manual measurement.",
        **extra,
    )


@pytest.mark.django_db
def test_indicator_owner_task_shows_no_plan_link_banner_and_closing_is_translated(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _indicator(unit, owner)

    reconcile_responsibilities({owner.pk})

    task = Task.objects.get(
        source_managed=True, source_snapshot__model_label="governance.performanceindicator"
    )
    assert not planning_link_required(task)

    close_source_task(source_key=task.source_key)
    activity = TaskActivity.objects.get(task=task, event_type="SOURCE_CLOSED")
    legacy = TaskActivity(task=task, description="Closed by the source module.", metadata={})
    with translation.override("pt-br"):
        assert activity.display_description == "Encerrada pelo módulo de origem."
        assert legacy.display_description == "Encerrada pelo módulo de origem."


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_indicator_form_shows_coverage_and_measurement_form_states_the_period_rules(
    client, unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = _indicator(unit, owner)
    client.force_login(owner)

    create = client.get(reverse("management:indicator-create")).content.decode()
    edit = client.get(reverse("management:indicator-edit", args=[indicator.pk])).content.decode()
    measure = client.get(reverse("management:measurement-create", args=[indicator.pk]))
    form = measure.context["form"]

    for html in (create, edit):
        assert 'id="planning-gate"' in html and "No IT plan coverage for this indicator" in html
    help_text = form.fields["period_end"].help_text
    assert "cannot end after today" in help_text and "one monthly period" in help_text
    assert help_text in measure.content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_continuity_plan_in_review_lists_changes_since_its_last_approval(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Recovery service", service_type=ServiceType.TECHNICAL, description="Service", unit=unit
    )
    plan = ContinuityPlan.objects.create(
        code="PC-R2",
        title="Portal recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability.",
        recovery_procedure="Restore.",
        communication_plan="Notify.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan.refresh_from_db()
    plan.recovery_procedure = "Restore and validate the integrations."
    plan.status = ContinuityPlanStatus.REVIEW_REQUIRED
    plan.save()
    submit_continuity_plan(plan, owner, approver)
    client.force_login(approver)

    response = client.get(reverse("management:continuity-detail", args=[plan.pk]))

    assert response.context["approval_changes"] == {"fields": ["Recovery procedure"]}
    html = response.content.decode()
    assert "Changes since the last approval" in html and "Last approval" in html


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_continuity_reviewer_sees_what_an_edit_changed_since_the_approval(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Portal service", service_type=ServiceType.TECHNICAL, description="Service", unit=unit
    )
    plan = ContinuityPlan.objects.create(
        code="PC-R3",
        title="Portal recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability.",
        recovery_procedure="Restore.",
        communication_plan="Notify.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    client.force_login(owner)
    edit = reverse("management:continuity-edit", args=[plan.pk])
    form = client.get(edit).context["form"]
    data = {name: value for name, value in form.initial.items() if value is not None and name in form.fields}
    data |= {"communication_plan": "Notify citizens on the portal banner.", "strategy": plan.strategy_id}
    data |= {"owner": owner.pk, "service": service.pk}
    client.post(edit, data)
    plan.refresh_from_db()
    assert plan.status == ContinuityPlanStatus.REVIEW_REQUIRED and plan.approved_by == approver
    submit_continuity_plan(plan, owner, approver)

    client.force_login(approver)
    response = client.get(reverse("management:continuity-detail", args=[plan.pk]))

    assert response.context["approval_changes"] == {"fields": ["Communication plan"]}
    assert response.context["next_action"]["pending"] == ["Changed after approval: Communication plan."]
    assert response.context["next_action"]["step"] == 2
