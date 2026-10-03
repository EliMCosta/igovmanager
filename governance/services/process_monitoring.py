"""Read-only process performance and improvement priorities from governed records."""

from django.db.models import Prefetch
from django.utils import timezone
from django.utils.translation import gettext as _

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance import models as m
from governance.models import IndicatorDirection, IndicatorPeriodicity
from governance.services import bpm, planning_value

MONTHS = {"MONTHLY": 1, "BIMONTHLY": 2, "QUARTERLY": 3, "SEMIANNUAL": 6, "ANNUAL": 12}


def workspace(actor, process):
    today = timezone.localdate()
    measurements = (
        bpm.related(actor, m.IndicatorMeasurement)
        .filter(period_end__lte=today)
        .order_by("-period_end", "-pk")[:6]
    )
    indicators = (
        bpm.related(actor, m.PerformanceIndicator)
        .filter(process=process, active=True)
        .select_related("unit_of_measure")
        .prefetch_related(Prefetch("measurements", queryset=measurements, to_attr="approved_history"))
    )
    cycles = list(bpm.visible(actor).filter(process=process))
    rows = []
    for indicator in indicators:
        history = indicator.approved_history
        latest = history[0] if history else None
        due = (
            m._add_months(latest.period_end, MONTHS[indicator.periodicity])
            if latest and indicator.periodicity != IndicatorPeriodicity.ON_DEMAND
            else None
        )
        trend = _("Not enough measurements")
        if len(history) > 1:
            previous = history[1]
            delta = latest.actual_value - previous.actual_value
            if indicator.direction == IndicatorDirection.AT_MOST:
                delta = -delta
            elif indicator.direction == IndicatorDirection.EXACT:
                delta = abs(previous.actual_value - indicator.target_value) - abs(
                    latest.actual_value - indicator.target_value
                )
            trend = _("Improving") if delta > 0 else _("Worsening") if delta < 0 else _("Unchanged")
        rows.append(
            {
                "indicator": indicator,
                "latest": latest,
                "history": history,
                "trend": trend,
                "due": due,
                "stale": bool(due and due < today),
                "deviation": bool(latest and latest.result != "MET"),
                "cycles": [cycle for cycle in cycles if latest and cycle.origin_measurement_id == latest.pk],
                "can_measure": has_action_capability(
                    actor, CapabilityCode.INDICATORS_MANAGE, "create", unit_id=str(indicator.unit_id or "")
                ),
            }
        )
    priorities = sorted(
        [cycle for cycle in cycles if cycle.state not in bpm.TERMINAL],
        key=lambda cycle: (
            {"CRITICAL": 0, "HIGH": 1, "NORMAL": 2}[cycle.priority],
            cycle.due_date,
            str(cycle.pk),
        ),
    )
    return {
        "monitoring_rows": rows,
        "deviation_count": sum(row["deviation"] for row in rows),
        "measurement_gap_count": sum(row["stale"] or row["latest"] is None for row in rows),
        "priorities": priorities,
        "monitoring_today": today,
        "value_streams": planning_value.visible(actor, m.ValueStream).filter(processes=process),
        "can_create_stream": has_action_capability(
            actor, CapabilityCode.PLANNING_MANAGE, "create", unit_id=str(process.unit_id)
        ),
    }
