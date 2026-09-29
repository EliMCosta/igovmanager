from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from tests.support.bpm import approve as approve
from tests.support.bpm import start as start
from tests.support.it_processes import make_process as make_process


@pytest.fixture
def context(unit, user_factory):
    role = AccessRole.objects.create(code="MONITOR_TEST", name="Monitoring test")
    role.capabilities.add(*Capability.objects.all())
    author, reviewer = user_factory(role=None), user_factory(role=None)
    for actor in (author, reviewer):
        RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    m.ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="OPERATION", defaults={"label": "Operation"}
    )
    m.ReferenceValue.objects.get_or_create(kind="INDICATOR_UNIT", code="HOURS", defaults={"label": "Hours"})
    process = make_process(unit, author)
    indicator = m.PerformanceIndicator.objects.create(
        code="PROC-TIME",
        name="Response time",
        description="Elapsed hours",
        unit=unit,
        process=process,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="HOURS"),
        direction="AT_MOST",
        target_value=Decimal("4"),
        warning_value=Decimal("6"),
        periodicity="MONTHLY",
        calculation_method="Case register",
    )
    from tests.support.planning_helpers import plan_execution

    plan_execution(indicator=indicator)
    return author, reviewer, process, indicator


def measure(context, *, age=0, value="8", approved=True):
    author, reviewer, _, indicator = context
    date = timezone.localdate() - timedelta(days=age)
    row = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=date,
        period_end=date,
        actual_value=Decimal(value),
        measured_by=author,
        reviewer=reviewer,
        approved_by=reviewer if approved else None,
        approved_at=timezone.now() if approved else None,
    )
    if approved:
        row.state = "APPROVED"
        row.save()
    return row
