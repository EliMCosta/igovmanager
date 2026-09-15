from decimal import Decimal

import pytest
from django.utils import translation

from governance import models as m
from governance.services import planning_value as value
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


@pytest.fixture(autouse=True)
def english_messages():
    with translation.override("en"):
        yield


def demand(actor, unit, **overrides):
    return value.save_record(
        actor,
        m.PlanningDemand(),
        {
            "unit": unit,
            "owner": actor,
            "title": "Reduce citizen waiting time",
            "category": "SERVICE",
            "description": "Slow service",
            "justification": "Citizen access",
            "expected_outcome": "Reduce turnaround to five days",
            "visibility": "INTERNAL",
            **overrides,
        },
    )


def option(actor, need, **overrides):
    return value.save_record(
        actor,
        m.PlanningSolutionOption(),
        {
            "demand": need,
            "title": "Reuse the existing service",
            "approach": "REUSE",
            "description": "Simplify the workflow",
            "expected_benefit": "Faster access",
            "risks": "Adoption",
            "initial_cost": Decimal("100.00"),
            "annual_running_cost": Decimal("10.00"),
            "person_days": Decimal("2"),
            "assumptions": "Two staff days based on a pilot",
            **overrides,
        },
    )
