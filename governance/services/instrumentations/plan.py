"""Plan investments and value (GOVTIC-2)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import PlanningFoundationRevision
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow

PLANNING_ROLES = (
    CapabilityCode.PLANNING_MANAGE,
    CapabilityCode.PLANNING_APPROVE,
    CapabilityCode.PLANNING_MONITOR,
)

PLANNING_FOUNDATION = StateFlow(
    process_key="planning-foundation",
    model=PlanningFoundationRevision,
    activities={
        "PREPARATION_DRAFT": "prepare",
        "PREPARATION_RETURNED": "prepare",
        "PREPARATION_REVIEW": "review",
    },
    # Approving the work plan opens the diagnosis; carrying a previous approval skips deliberation.
    ends={
        "DIAGNOSIS_DRAFT": (
            "APPROVED",
            {None: "review", "PREPARATION_DRAFT": "reuse", "PREPARATION_RETURNED": "reuse"},
        )
    },
    beyond=frozenset({"INVENTORY_REVIEW", "INVENTORY_RETURNED", "READY"}),  # the needs inventory follows
    start=frozenset({"PREPARATION_DRAFT"}),
    rework=frozenset({"PREPARATION_RETURNED"}),
    discard=frozenset({"PREPARATION_DRAFT", "PREPARATION_RETURNED"}),
    responsible={"review": "decision_recorder"},
    unit_field="",  # a planning cycle covers its scope, not one unit
    predecessor_field="predecessor",
    roles=PLANNING_ROLES,
    rework_definition=_("A work plan returned by the deliberation to preparation."),
)

# The same revision then collects and prioritizes needs until the inventory gate approves the basis.
NEEDS_INVENTORY = StateFlow(
    process_key="needs-inventory",
    model=PlanningFoundationRevision,
    activities={"DIAGNOSIS_DRAFT": "prepare", "INVENTORY_RETURNED": "prepare", "INVENTORY_REVIEW": "review"},
    ends={"READY": ("APPROVED", {None: "review", "DIAGNOSIS_DRAFT": "reuse", "INVENTORY_RETURNED": "reuse"})},
    ignored=frozenset({"PREPARATION_DRAFT", "PREPARATION_RETURNED", "PREPARATION_REVIEW"}),
    start=frozenset({"DIAGNOSIS_DRAFT"}),
    rework=frozenset({"INVENTORY_RETURNED"}),
    responsible={"review": "decision_recorder"},
    unit_field="",
    predecessor_field="predecessor",
    roles=PLANNING_ROLES,
    rework_definition=_("An inventory returned by the deliberation to preparation."),
)

BUDGET_APPROPRIATIONS = VolumeFlow(
    process_key="budget-appropriations",
    tallies=(
        Tally(
            task="budget-appropriations-define-define",
            object_type="governance.budgetappropriation",
            actions=("CREATE", "UPDATE"),
        ),
        Tally(
            task="budget-appropriations-move-move",
            object_type="governance.budgetmovement",
            actions=("CREATE",),
            unit_field="appropriation__unit_id",
        ),
        Tally(
            task="budget-appropriations-export-export",
            object_type="governance.budgetappropriation",
            actions=("EXPORT",),
            when=lambda event: (event.metadata or {}).get("spreadsheet", "").startswith("appropriations-"),
            unit_field="",  # the export covers the reader's whole scope
        ),
    ),
    roles=(CapabilityCode.BUDGET_MANAGE,),
)

INSTRUMENTATIONS = (PLANNING_FOUNDATION, NEEDS_INVENTORY, BUDGET_APPROPRIATIONS)

PARTIAL: dict = {}
