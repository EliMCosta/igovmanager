from __future__ import annotations

from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import translation

from core.models import Role
from governance.models import (
    IndicatorDirection,
    IndicatorPeriodicity,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
)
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
