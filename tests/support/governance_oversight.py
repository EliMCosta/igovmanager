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
