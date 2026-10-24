from __future__ import annotations

from governance.models import (
    ReferenceValue,
)
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def join_change_board(unit, *users):
    """Seat users on the unit's change advisory board, which deliberates on its normal changes."""
    from governance.models import GovernanceBody

    board, _ = GovernanceBody.objects.update_or_create(
        code="CAB",
        unit=unit,
        defaults={"name": "Change advisory board", "mandate": "Normal changes.", "change_authority": True},
    )
    board.members.add(*users)
    return board


def indicator(unit, owner, **values):
    from decimal import Decimal

    from governance.models import (
        IndicatorDirection,
        IndicatorPeriodicity,
        PerformanceIndicator,
        ReferenceValueKind,
        Service,
        ServiceType,
    )

    service = Service.objects.create(
        name="Portal", service_type=ServiceType.BUSINESS, description="Service", unit=unit
    )
    return PerformanceIndicator.objects.create(
        code="AVAIL",
        name="Availability",
        description="Monthly availability.",
        unit=unit,
        owner=owner,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available hours divided by planned hours.",
        **values,
    )
