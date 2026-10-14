"""Monitor and improve performance (GOVTIC-6)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import IndicatorMeasurement, PlanningMonitoringPeriod
from governance.services.instrumentations.base import StateFlow
from governance.services.instrumentations.plan import PLANNING_ROLES

MEASUREMENT_APPROVAL = StateFlow(
    process_key="measurement-approval",
    model=IndicatorMeasurement,
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    ignored=frozenset({"CANCELLED"}),  # only planning-origin measurements are cancelled, with their period
    discard=frozenset({"DRAFT", "RETURNED"}),
    responsible={"prepare": "measured_by", "review": "reviewer"},
    unit_field="indicator__unit_id",
    # Planning-origin measurements are decided through their monitoring period (planning-monitoring).
    where={"source_monitoring_period": None},
    roles=(CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW),
    rework_definition=_("A measurement returned by its reviewer to preparation."),
)

# ponytail: periods are created when their plan is approved, so cycle time counts the wait for the period
# to start. Start from period_start if that wait should be excluded.
PLANNING_MONITORING = StateFlow(
    process_key="planning-monitoring",
    model=PlanningMonitoringPeriod,
    activities={"OPEN": "prepare", "RETURNED": "prepare", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review"), "CANCELLED": ("CANCELLED", "cancel")},
    start=frozenset({"OPEN"}),
    rework=frozenset({"RETURNED"}),
    responsible={"review": "decision_recorder"},
    unit_field="plan_revision__plan__unit_id",
    roles=PLANNING_ROLES,
    rework_definition=_("A monitoring report returned by the deliberation to preparation."),
)

INSTRUMENTATIONS = (MEASUREMENT_APPROVAL, PLANNING_MONITORING)

PARTIAL: dict = {}
