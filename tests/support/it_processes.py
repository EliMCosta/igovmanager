from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from governance.models import (
    ITProcess,
    ReferenceValue,
    ReferenceValueKind,
)
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def governance_objective(*, processes=(), **kwargs):
    return planned_objective(processes=processes, **kwargs)


def make_process(unit, owner, *, code="PRC-1", name="Incident management", **kwargs) -> ITProcess:
    return ITProcess.objects.create(
        code=code,
        name=name,
        description="Governed information technology process.",
        purpose="Restore operations in a controlled way.",
        category=reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION"),
        unit=unit,
        owner=owner,
        inputs="Recorded incidents.",
        outputs="Restored services and closed records.",
        next_review=timezone.localdate() + timedelta(days=180),
        **kwargs,
    )
