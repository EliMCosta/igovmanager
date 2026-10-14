"""Plan investments and value (GOVTIC-2)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import PlanningDemand, PlanningFoundationRevision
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


def _readable_demands(actor):
    from governance.services.planning_access import visible_demands  # reaches process_execution

    return None if actor.is_superuser else visible_demands(actor)


# ponytail: an open demand waits in triage for its whole open phase; its triage disposition (propose, hand
# off, follow, requeue) is a second stored field. Refine the activity when a flow can read two fields.
DEMAND_SOLUTIONS = StateFlow(
    process_key="demand-solutions",
    model=PlanningDemand,
    activities={"OPEN": "triage", "PLANNED": "execute", "VERIFY": "review"},
    ends={"SATISFIED": ("SATISFIED", "review"), "WITHDRAWN": ("CANCELLED", "status")},
    start=frozenset({"OPEN"}),
    rework=frozenset({"OPEN"}),  # reopened while planned or awaiting verification
    discard=frozenset({"OPEN"}),
    responsible={"triage": "owner", "execute": "owner", "review": "owner"},
    roles=(CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE),
    visible=_readable_demands,  # restricted demands only for their owner and requester
    rework_definition=_("A planned demand, or one awaiting verification, reopened for triage."),
)


def _owned(task, object_type, actions, owners, *, where=None, **options):
    """One tally per owner foreign key; the last owner set, in this order, gives the unit."""
    return tuple(
        Tally(
            task=task,
            object_type=object_type,
            actions=actions,
            where={**(where or {}), **dict.fromkeys(owners[index + 1 :])},
            unit_field=f"{owner}__unit_id",
            **options,
        )
        for index, owner in enumerate(owners)
    )


ASSESSMENT = "governance.planningsolutionassessment"

PLANNING_ASSURANCE = VolumeFlow(
    process_key="planning-assurance",
    tallies=(
        Tally(
            task="planning-assurance-assess-1",
            object_type=ASSESSMENT,
            actions=("WORKFLOW_SOLUTION_ASSESSMENT_SAVE",),
            unit_field="solution__unit_id",
        ),
        # Consolidated by hand, or inherited unchanged by a revision copy (a bulk update).
        Tally(
            task="planning-assurance-complete-1",
            object_type=ASSESSMENT,
            actions=("UPDATE",),
            where={"state": "COMPLETE"},
            changed="state",
            unit_field="solution__unit_id",
        ),
        Tally(
            task="planning-assurance-allocate-1",
            object_type="governance.planningprocurementallocation",
            actions=("WORKFLOW_PROCUREMENT_ALLOCATION_SAVE",),
            unit_field="procurement__demand__unit_id",
        ),
        Tally(
            task="planning-assurance-allocate-2",
            object_type="governance.planningprocurementallocation",
            actions=("DELETE",),
            unit_field="procurement__demand__unit_id",
        ),
        # Plan readiness is validated when the revision is submitted.
        Tally(
            task="planning-assurance-validate-1",
            object_type="governance.ictplanrevision",
            actions=("WORKFLOW_PLANNING_PLAN_SUBMIT",),
            unit_field="plan__unit_id",
        ),
        # Authorization is checked when a procurement leaves preparation for supplier selection or a contract.
        Tally(
            task="planning-assurance-authorize-1",
            object_type="governance.planningprocurement",
            actions=("UPDATE",),
            where={"state": frozenset({"SELECTION", "CONTRACTED"})},
            when=lambda event: (event.before or {}).get("state") in {"PLANNED", "PREPARATION"},
            unit_field="demand__unit_id",
        ),
    ),
    roles=(CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE),
)

GROUPS = ("work.program", "work.managementportfolio")


def _status(task, status, **options):
    return tuple(
        Tally(
            task=task,
            object_type=kind,
            actions=("UPDATE",),
            where={"status": status},
            changed="status",
            **options,
        )
        for kind in GROUPS
    )


# ponytail: counted by volume, since the engine maps one flow per process and programs and portfolios are two
# models; their status says little about the activity under way.
PORTFOLIO_PROGRAMS = VolumeFlow(
    process_key="portfolio-programs",
    tallies=(
        *(Tally(task="portfolio-programs-scope-1", object_type=kind, actions=("CREATE",)) for kind in GROUPS),
        Tally(
            task="portfolio-programs-scope-2",
            object_type="work.managementportfolio",
            actions=("UPDATE",),
            changed="planning_plan",
        ),
        *_owned(
            "portfolio-programs-associate-1",
            "work.managementmembership",
            ("CREATE",),
            ("program", "portfolio"),
        ),
        *_owned(
            "portfolio-programs-associate-1",
            "work.managementrelation",
            ("CREATE",),
            ("source_project", "source_program"),
        ),
        *_owned(
            "portfolio-programs-associate-2",
            "work.managementmembership",
            ("DELETE",),
            ("program", "portfolio"),
        ),
        *_owned(
            "portfolio-programs-associate-2",
            "work.managementrelation",
            ("DELETE",),
            ("source_project", "source_program"),
        ),
        *_owned(
            "portfolio-programs-report-1",
            "work.executivereport",
            ("CREATE",),
            ("project", "program", "portfolio"),
        ),
        # Reopening first: it also enters ACTIVE.
        *_status(
            "portfolio-programs-status-4",
            "ACTIVE",
            when=lambda event: (event.before or {}).get("status") == "COMPLETED",
        ),
        *_status("portfolio-programs-status-1", frozenset({"ACTIVE", "PAUSED"})),
        *_status("portfolio-programs-status-2", "COMPLETED"),
        *_status("portfolio-programs-status-3", "CANCELLED"),
    ),
    roles=(CapabilityCode.PROGRAMS_MANAGE, CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE),
)

# Contract entries and forecasts belong to the contract's unit, the others to their appropriation's.
PAYEE = ("appropriation", "contract")
ENTRY = "governance.financialentry"
ENTRY_TASKS = {
    "COMMITMENT": "financial-ledger-commit-commit",
    "ADJUSTMENT": "financial-ledger-commit-adjust",
    "SETTLEMENT": "financial-ledger-recognize-recognize",
    "PAYMENT": "financial-ledger-pay-pay",
    "REVERSAL": "financial-ledger-reverse-reverse",
}

# ponytail: imported rows are saved like entries recorded on screen and counted under their type; the import
# itself (preview, commit) leaves no audit row of its own.
FINANCIAL_LEDGER = VolumeFlow(
    process_key="financial-ledger",
    tallies=(
        *(
            tally
            for entry_type, task in ENTRY_TASKS.items()
            for tally in _owned(task, ENTRY, ("CREATE",), PAYEE, where={"entry_type": entry_type})
        ),
        # Amounts, types, charges and dates are locked: an update edits references and notes.
        *_owned("financial-ledger-edit-edit", ENTRY, ("UPDATE",), PAYEE),
        Tally(
            task="financial-ledger-export-export",
            object_type="governance.exportrequest",
            actions=("CREATE",),
            where={"resource": "FINANCIAL_ENTRIES"},
            unit_field="",  # the export covers the reader's whole scope
        ),
    ),
    roles=(CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT, CapabilityCode.BUDGET_MANAGE),
)

FORECAST = "governance.financialforecast"

# Projections, alerts and the carryover review are read-only.
FINANCIAL_REPORTING = VolumeFlow(
    process_key="financial-reporting",
    tallies=(
        *_owned("financial-reporting-forecast-forecast", FORECAST, ("CREATE", "UPDATE"), PAYEE),
        *_owned("financial-reporting-forecast-remove", FORECAST, ("DELETE",), PAYEE),
        Tally(
            task="financial-reporting-review-export",
            object_type=ENTRY,  # the projection workbook; ledger exports are export requests
            actions=("EXPORT",),
            unit_field="",
        ),
    ),
    roles=(CapabilityCode.BUDGET_MANAGE,),
)

INSTRUMENTATIONS = (
    PLANNING_FOUNDATION,
    NEEDS_INVENTORY,
    BUDGET_APPROPRIATIONS,
    DEMAND_SOLUTIONS,
    PLANNING_ASSURANCE,
    PORTFOLIO_PROGRAMS,
    FINANCIAL_LEDGER,
    FINANCIAL_REPORTING,
)

PARTIAL: dict = {}
