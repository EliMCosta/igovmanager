"""Shared organizational-analysis fixtures for security and browser tests."""

from decimal import Decimal

import pytest

from core.models import OrganizationUnit
from governance.models import (
    IndicatorDirection,
    IndicatorPeriodicity,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
)
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import planned_objective


@pytest.fixture
def scope_tree():
    root = OrganizationUnit.objects.create(code="ROOT", name="Organization")
    tic = OrganizationUnit.objects.create(code="TIC", name="TIC", parent=root)
    leaf = OrganizationUnit.objects.create(code="INFRA", name="Infrastructure", parent=tic, active=False)
    adm = OrganizationUnit.objects.create(code="ADM", name="Administration", parent=root)
    outside = OrganizationUnit.objects.create(code="OUT", name="Other organization")
    return {"root": root, "tic": tic, "leaf": leaf, "adm": adm, "outside": outside}


def services_for_tree(tree):
    return {
        key: Service.objects.create(
            name=f"Service {key}", service_type=ServiceType.BUSINESS, description=key, unit=unit
        )
        for key, unit in tree.items()
    }


def indicator_at(unit, owner):
    # An indicator measures exactly one record: a service in the unit, or an organizational objective.
    link = (
        {
            "service": Service.objects.create(
                name="Measured", service_type=ServiceType.BUSINESS, description="KPI", unit=unit
            )
        }
        if unit
        else {"objective": planned_objective(code="OBJ", owner=owner)}
    )
    return PerformanceIndicator.objects.create(
        **link,
        code=f"KPI-{unit.code if unit else 'ORG'}",
        name="Availability",
        description="Monthly availability",
        unit=unit,
        owner=owner,
        management_level="OPERATIONAL" if unit else "STRATEGIC",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.5"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Measured over the period.",
    )
