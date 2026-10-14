"""Monitor and improve performance (GOVTIC-6)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.bpm_models import ProcessCycle
from governance.models import IndicatorMeasurement, PlanningExecutionAuthorization, PlanningMonitoringPeriod
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow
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

# ponytail: ends at the decision; regularization of an authorized execution spans other records.
EXECUTION_AUTHORIZATION = StateFlow(
    process_key="execution-authorization",
    model=PlanningExecutionAuthorization,
    state_field="decision",
    activities={"PENDING": "decide"},
    # Expiry by the daily schedule and by discarding the draft revision (a bulk update) look the same.
    ends={
        "APPROVED": ("APPROVED", "decide"),
        "REJECTED": ("REJECTED", "decide"),
        "EXPIRED": ("CANCELLED", "alerts"),
    },
    start=frozenset({"PENDING"}),
    unit_field="action__plan_revision__plan__unit_id",
    roles=PLANNING_ROLES,
    rework_definition=_("Authorization requests have no return step; none is counted."),
)

PROCESS_ROLES = (CapabilityCode.PROCESSES_MANAGE, CapabilityCode.PROCESSES_REVIEW)
MAINTENANCE = "execution-monitoring-maintenance"

# Collection, recovery, reconciliation and alerts write no audited records; only these operations are counted.
EXECUTION_MONITORING_MAINTENANCE = VolumeFlow(
    process_key=MAINTENANCE,
    tallies=(
        Tally(
            task=f"{MAINTENANCE}-correct-correct",
            object_type="governance.processexecution",
            actions=("WORKFLOW_PROCESS_EVENT_CORRECT",),
        ),
        Tally(
            task=f"{MAINTENANCE}-measure-measure",
            object_type="governance.measurementcomputation",
            actions=("CREATE",),
            unit_field="measurement__indicator__unit_id",
        ),
        Tally(
            task=f"{MAINTENANCE}-target-target",
            object_type="governance.activitytarget",
            actions=("CREATE", "UPDATE", "DELETE"),
            unit_field="",  # targets apply to every unit
        ),
        Tally(
            task=f"{MAINTENANCE}-improve-improve",
            object_type="governance.processcycle",
            actions=("CREATE",),
            when=lambda event: ((event.after or {}).get("origin_snapshot") or {}).get("kind")
            == "operational",
        ),
    ),
    roles=PROCESS_ROLES,
)


def _readable_cycles(actor):
    from governance.services import bpm  # bpm reaches process_execution, which loads this module

    return bpm.visible(actor)


# ponytail: AS IS and TO BE model reviews (baseline, approve) and their returns are recorded only as workflow
# events on the cycle, so a cycle waits in analyze or design while its model is reviewed and no rework is
# counted. Observe ProcessModelRevision state if review time must be measured on its own.
PROCESS_IMPROVEMENT = StateFlow(
    process_key="process-improvement",
    model=ProcessCycle,
    activities={
        "ANALYZE": "analyze",
        "DESIGN": "design",
        "IMPLEMENT": "implement",
        "MEASURE": "measure",
        "DEFERRED": "resume",
    },
    # A cycle replaced by its follow-up is cancelled too.
    ends={"CLOSED": ("CLOSED", "measure"), "CANCELLED": ("CANCELLED", "cancel")},
    start=frozenset({"ANALYZE", "DESIGN"}),
    responsible={"analyze": "owner", "design": "owner", "implement": "owner", "resume": "owner"},
    predecessor_field="previous_cycle",
    roles=PROCESS_ROLES,
    visible=_readable_cycles,
    rework_definition=_(
        "Model returns and redesigns after implementation are not told apart from forward steps; none is "
        "counted."
    ),
)

MONITORED = ("observation:", "capacity:", "configuration:", "continuity:", "operation:")


def _source(event) -> str:
    return (event.after or {}).get("source_key") or ""


# ponytail: counted by volume, since an improvement's stage is derived from effective, action_recorded_at and
# verified_at rather than stored. A case flow needs a derived-state reader in the engine.
SERVICE_IMPROVEMENT = VolumeFlow(
    process_key="service-improvement",
    tallies=(
        Tally(
            task="service-improvement-open-1",
            object_type="governance.serviceimprovement",
            actions=("CREATE",),
            when=lambda event: _source(event).startswith(MONITORED),
        ),
        # Recorded by hand, or referred by planning-need triage and process improvement.
        Tally(
            task="service-improvement-assess-1",
            object_type="governance.serviceimprovement",
            actions=("CREATE",),
        ),
        Tally(
            task="service-improvement-assess-1",
            object_type="governance.processcapabilityassessment",
            actions=("CREATE",),
        ),
        Tally(
            task="service-improvement-assign-1",
            object_type="governance.serviceimprovement",
            actions=("WORKFLOW_CREATE_TASK",),
        ),
        Tally(
            task="service-improvement-deliver-1",
            object_type="governance.serviceimprovement",
            actions=("WORKFLOW_START_TREATMENT", "WORKFLOW_RECORD_ACTION"),
        ),
        Tally(
            task="service-improvement-verify-1",
            object_type="governance.serviceimprovement",
            actions=("WORKFLOW_VERIFY",),
        ),
    ),
    roles=(CapabilityCode.GOVERNANCE_MANAGE, CapabilityCode.SERVICES_MANAGE),
)

INSTRUMENTATIONS = (
    MEASUREMENT_APPROVAL,
    PLANNING_MONITORING,
    EXECUTION_AUTHORIZATION,
    EXECUTION_MONITORING_MAINTENANCE,
    PROCESS_IMPROVEMENT,
    SERVICE_IMPROVEMENT,
)

PARTIAL: dict = {}
