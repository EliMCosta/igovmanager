"""Manage risk and continuity (GOVTIC-5.1, 5.4)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import ContinuityExercise, ContinuityPlan, GovernanceRisk
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow

RISK_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)
CONTINUITY_ROLES = (CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW)

# A risk runs from its identification (or a review that reopens it) until its response is in force:
# monitoring, or closure. Leaving monitoring or closure for an activity starts the next linked cycle.
# Risks also reached through confirmed findings (institutional_risks.visible_risks) only widen the unit
# scope, which executions cannot do, so the unit scope stands.
RISK_ASSESSMENT = StateFlow(
    process_key="risk-assessment",
    model=GovernanceRisk,
    state_field="status",
    activities={"OPEN": "assess", "TREATING": "treat"},
    ends={"MONITORING": ("MONITORING", "monitor"), "CLOSED": ("CLOSED", "close")},
    start=frozenset({"OPEN", "TREATING"}),
    responsible={"assess": "owner", "treat": "owner"},
    roles=RISK_ROLES,
    rework_definition=_(
        "Risks have no return state; an acceptance returned by the second line keeps the risk open and "
        "is not counted."
    ),
)

RISK = "governance.governancerisk"


def _from_finding(event) -> bool:
    return bool((event.metadata or {}).get("finding"))


RISK_TREATMENT = VolumeFlow(
    process_key="risk-treatment",
    tallies=(
        Tally(
            task="risk-treatment-plan-1",
            object_type="governance.risktreatmentaction",
            actions=("CREATE",),
            unit_field="risk__unit_id",
        ),
        Tally(
            task="risk-treatment-plan-1", object_type=RISK, actions=("WORKFLOW_TREATMENT_ACTION_CANCELLED",)
        ),
        Tally(task="risk-treatment-refer-1", object_type=RISK, actions=("WORKFLOW_TREATMENT_SENT",)),
        Tally(task="risk-treatment-decide-1", object_type=RISK, actions=("WORKFLOW_TREATMENT_RETURNED",)),
        Tally(
            task="risk-treatment-follow-1",
            object_type="work.task",
            actions=("UPDATE",),
            where={"source_type": "governance.risktreatmentaction", "status": "DONE"},
            changed="status",
        ),
        # The daily schedule opens the follow-up of a due external return.
        Tally(
            task="risk-treatment-alert-1",
            object_type="work.task",
            actions=("CREATE",),
            where={"source_type": "governance.risktreatmentreferral"},
        ),
        Tally(
            task="risk-treatment-include-manual",
            object_type=RISK,
            actions=("WORKFLOW_RISK_INSTITUTIONAL_ADMISSION",),
            when=lambda event: not _from_finding(event),
        ),
        Tally(
            task="risk-treatment-include-finding",
            object_type=RISK,
            actions=("WORKFLOW_RISK_INSTITUTIONAL_ADMISSION", "WORKFLOW_RISK_ORIGIN_LINKED"),
            when=_from_finding,
        ),
    ),
    roles=RISK_ROLES,
)

# One execution per approval cycle: editing an approved plan, or an exercise that fell short, requires a
# renewed review, which starts the next cycle linked to the approved one.
CONTINUITY_PLANS = StateFlow(
    process_key="continuity-plans",
    model=ContinuityPlan,
    state_field="status",
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "REVIEW_REQUIRED": "prepare", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review"), "RETIRED": ("CANCELLED", "retire")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    responsible={"prepare": "owner", "review": "reviewer"},
    roles=CONTINUITY_ROLES,
    rework_definition=_("A continuity plan returned by its reviewer to preparation."),
)

# Carrying out the exercise is not recorded apart from its result: the whole wait is planning.
CONTINUITY_EXERCISES = StateFlow(
    process_key="continuity-exercises",
    model=ContinuityExercise,
    state_field="outcome",
    activities={"PLANNED": "prepare"},
    ends={
        "SUCCESS": ("SUCCESS", "complete"),
        "PARTIAL": ("PARTIAL", "deviation"),
        "FAILED": ("FAILED", "deviation"),
        "CANCELLED": ("CANCELLED", "cancel"),
    },
    start=frozenset({"PLANNED"}),
    responsible={"prepare": "led_by"},
    unit_field="plan__unit_id",
    roles=CONTINUITY_ROLES,
    rework_definition=_("Exercises have no return step; none is counted."),
)

INSTRUMENTATIONS = (RISK_ASSESSMENT, RISK_TREATMENT, CONTINUITY_PLANS, CONTINUITY_EXERCISES)

# Workflow -> why it is only partly observable (shown in the coverage matrix).
PARTIAL: dict = {
    "risk-assessment": _(
        "The response decision, the second-line approval of an acceptance above appetite and reassessments "
        "that keep the status are recorded as assessments, not states, so they are not separate "
        "activities. Risk-policy revisions and the daily review schedule are not counted."
    ),
    "continuity-exercises": _(
        "Carrying out the exercise is recorded only with its result, so it is not a separate activity."
    ),
}
