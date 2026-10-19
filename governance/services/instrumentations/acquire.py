"""Acquire and oversee suppliers and contracts (GOVTIC-4)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.acquisition_models import AcquisitionCatalogVersion, AcquisitionItem
from governance.models import ContractPerformanceReview, PlanningProcurement, SupplierEvaluation
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow

CONTRACT_ROLES = (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)

# ponytail: a published version ends its execution; the compatibility job that follows is a second field
# (compatibility_running) and its manual resolutions are other records. Add a reconcile stay when a flow can
# read two fields.
ACQUISITION_CATALOGS = StateFlow(
    process_key="acquisition-catalogs",
    model=AcquisitionCatalogVersion,
    activities={"QUEUED": "validate", "PROCESSING": "validate", "READY": "publish"},
    # An invalid version is never published: the correction is a new upload, hence a new execution.
    ends={"PUBLISHED": ("PUBLISHED", "publish"), "INVALID": ("CANCELLED", "correct")},
    start=frozenset({"QUEUED"}),
    unit_field="",  # catalogs are shared reference data
    roles=(CapabilityCode.ACQUISITION_CATALOG_READ,),
    rework_definition=_(
        "Catalog versions have no return step; an invalid version is replaced by a new upload."
    ),
)


def _operation_on(parent: str, unit_field: str) -> Tally:
    """Operations follow the unit of their item's contract, plan action or need."""
    return Tally(
        task="acquisition-execution-record-operate",
        object_type="governance.acquisitionoperation",
        actions=("CREATE",),
        when=lambda event: AcquisitionItem._base_manager.filter(
            pk=(event.after or {}).get("item"), **{f"{parent}__isnull": False}
        ).exists(),
        unit_field=unit_field,
    )


# Records are immutable: each one is a single CREATE. Authorizing and inspecting only read.
ACQUISITION_EXECUTION = VolumeFlow(
    process_key="acquisition-execution",
    tallies=(
        Tally(
            task="acquisition-execution-terms-1",
            object_type="governance.acquisitionsupplyterms",
            actions=("CREATE",),
            unit_field="item__contract__unit_id",
        ),
        Tally(
            task="acquisition-execution-terms-1",
            object_type="governance.acquisitioncontractceiling",
            actions=("CREATE",),
            unit_field="contract__unit_id",
        ),
        Tally(
            task="acquisition-execution-record-receive",
            object_type="governance.acquisitionconsumption",
            actions=("CREATE",),
            where={"reversal_of": None},
            unit_field="item__contract__unit_id",
        ),
        Tally(
            task="acquisition-execution-reverse-1",
            object_type="governance.acquisitionconsumption",
            actions=("CREATE",),
            unit_field="item__contract__unit_id",
        ),
        Tally(
            task="acquisition-execution-record-accept",
            object_type="governance.acquisitionacceptance",
            actions=("CREATE",),
            unit_field="receipt__item__contract__unit_id",
        ),
        _operation_on("contract", "item__contract__unit_id"),
        _operation_on("action", "item__action__execution_unit_id"),
        _operation_on("need", "item__need__unit_id"),
    ),
    roles=(CapabilityCode.ACQUISITION_CATALOG_READ,),
)


def _readable_procurements(actor):
    from governance.services.planning_value import visible  # reaches process_execution

    return None if actor.is_superuser else visible(actor, PlanningProcurement)


# ponytail: the process run for a procurement (its built-in process) is not projected: one flow per process,
# and the procurement's own state carries the workflow. Lots concluded without an award leave it in
# supplier selection until it is cancelled.
PROCUREMENT_FLOW = StateFlow(
    process_key="procurement-flow",
    model=PlanningProcurement,
    activities={"PLANNED": "prepare", "PREPARATION": "prepare", "SELECTION": "award"},
    ends={"CONTRACTED": ("CONTRACTED", "conclude"), "CANCELLED": ("CANCELLED", "terminate")},
    start=frozenset({"PLANNED", "PREPARATION"}),
    rework=frozenset({"PREPARATION"}),  # a republished notice: supplier selection back to preparation
    unit_field="demand__unit_id",
    roles=(CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE),
    visible=_readable_procurements,  # restricted demands only for their owner and requester
    rework_definition=_("A procurement sent back from supplier selection to preparation."),
)


def _not_worker(event) -> bool:
    return event.source != "WORKER"  # CSV imports apply their rows in the job worker


def _manual(task, object_type, actions, **options) -> Tally:
    return Tally(task=task, object_type=object_type, actions=actions, when=_not_worker, **options)


BATCH = "governance.importbatch"

CONTRACT_ADMINISTRATION = VolumeFlow(
    process_key="contract-administration",
    tallies=(
        _manual("contract-administration-register-1", "governance.contract", ("CREATE",)),
        _manual("contract-administration-register-1", "governance.supplier", ("CREATE",), unit_field=""),
        _manual(
            "contract-administration-assign-1",
            "governance.contractassignment",
            ("CREATE", "UPDATE"),
            unit_field="contract__unit_id",
        ),
        _manual(
            "contract-administration-assign-1",
            "governance.contractinstrument",
            ("CREATE", "UPDATE"),
            unit_field="contract__unit_id",
        ),
        _manual(
            "contract-administration-track-1",
            "governance.contractobligation",
            ("CREATE",),
            unit_field="contract__unit_id",
        ),
        _manual(
            "contract-administration-review-1",
            "governance.contractobligation",
            ("UPDATE",),
            changed="status",
            unit_field="contract__unit_id",
        ),
        Tally(
            task="contract-administration-track-finance",
            object_type="governance.financialentry",
            actions=("CREATE",),
            when=lambda event: _not_worker(event) and bool((event.after or {}).get("contract")),
            unit_field="contract__unit_id",
        ),
        _manual("contract-administration-closure-close", "governance.contract", ("WORKFLOW_CLOSE",)),
        _manual("contract-administration-closure-reopen", "governance.contract", ("WORKFLOW_REOPEN",)),
        # Suspending or resuming is a plain status change; closing and reopening have their own events.
        Tally(
            task="contract-administration-closure-suspend",
            object_type="governance.contract",
            actions=("UPDATE",),
            where={"status": frozenset({"SUSPENDED", "NORMAL"})},
            changed="status",
            when=lambda event: _not_worker(event) and (event.before or {}).get("status") != "CLOSED",
        ),
        # Import batches have no unit: imports are read by global readers.
        Tally(
            task="contract-administration-import-upload",
            object_type=BATCH,
            actions=("CREATE",),
            unit_field="",
        ),
        Tally(
            task="contract-administration-import-validate",
            object_type=BATCH,
            actions=("UPDATE",),
            where={"status": "VALIDATED"},
            changed="status",
            unit_field="",
        ),
        Tally(
            task="contract-administration-import-confirm",
            object_type=BATCH,
            actions=("UPDATE",),
            changed="confirmed_at",
            unit_field="",
        ),
        Tally(
            task="contract-administration-import-apply",
            object_type=BATCH,
            actions=("UPDATE",),
            where={"status": "COMPLETED"},
            changed="status",
            unit_field="",
        ),
    ),
    roles=CONTRACT_ROLES,
)

REVIEW_ROLES = (CapabilityCode.CONTRACTS_INSPECT, CapabilityCode.CONTRACTS_INSPECT_REVIEW)


def _readable_reviews(actor):
    """Reviews whose measurements the reader may all see, as the contract pages and the API show them."""
    from core.permissions import globally_scoped, permitted_unit_ids
    from governance.services.oversight import visible_contract_reviews

    if any(globally_scoped(actor, capability=role) for role in REVIEW_ROLES):
        units = None
        reviews = ContractPerformanceReview.objects.all()
    else:
        units = set().union(*(permitted_unit_ids(actor, capability=role) for role in REVIEW_ROLES))
        reviews = ContractPerformanceReview.objects.filter(contract__unit_id__in=units)
    return visible_contract_reviews(reviews, actor, units)


CONTRACT_REVIEW = StateFlow(
    process_key="contract-review",
    model=ContractPerformanceReview,
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review"), "CANCELLED": ("CANCELLED", "discard")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    discard=frozenset({"DRAFT", "RETURNED"}),
    responsible={"prepare": "prepared_by", "review": "reviewer"},
    unit_field="contract__unit_id",
    roles=REVIEW_ROLES,
    visible=_readable_reviews,
    rework_definition=_("A monitoring record returned by its reviewer to preparation."),
)

# ponytail: completing the improvement action of an approved evaluation is a later save that a state flow
# does not read; count it when flows can record facts after the end.
SUPPLIER_EVALUATION = StateFlow(
    process_key="supplier-evaluation",
    model=SupplierEvaluation,
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    discard=frozenset({"DRAFT", "RETURNED"}),
    # Handing a draft to another evaluator is a reassignment within preparation, not a return.
    responsible={"prepare": "evaluator", "review": "reviewer"},
    roles=(CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW),
    rework_definition=_("A supplier evaluation returned by its reviewer to preparation."),
)

RENEWAL = "contract-renewal"
CONTRACT = "governance.contract"
INSTANCE = "governance.processinstance"


def _renewal_instance(event) -> bool:
    from governance.bpms_models import ProcessInstance

    return ProcessInstance._base_manager.filter(pk=event.object_id, context=RENEWAL).exists()


def _renewal_step(event) -> bool:
    """A task of a renewal's process: its audited snapshot is a digest, so the live task says (ponytail: one
    query per closed process task; a stored context flag on the event if it ever shows)."""
    from work.models import Task

    return Task._base_manager.filter(pk=event.object_id, source_snapshot__context=RENEWAL).exists()


def _extended(event) -> bool:
    before, after = (event.before or {}).get("current_end_date"), (event.after or {}).get("current_end_date")
    return bool(before and after and after > before)  # ISO dates compare as text


# ponytail: a renewal has no stored state (the window opens by date and the decision is a plain field), so it
# is counted by volume. Term alerts are notifications and are not audited; eligibility review only reads.
CONTRACT_RENEWAL = VolumeFlow(
    process_key=RENEWAL,
    tallies=(
        # First: the extension also resets the decision of the term that ended.
        Tally(
            task="contract-renewal-extend-reset",
            object_type=CONTRACT,
            actions=("UPDATE",),
            changed="current_end_date",
            when=_extended,
        ),
        Tally(
            task="contract-renewal-decide-decide",
            object_type=CONTRACT,
            actions=("UPDATE",),
            changed="renewal_decision",
            when=_not_worker,  # CSV imports carry the decision recorded elsewhere
        ),
        Tally(
            task="contract-renewal-plan-request",
            object_type=CONTRACT,
            actions=("WORKFLOW_RENEWAL_PLANNING_REQUESTED",),
        ),
        Tally(
            task="contract-renewal-plan-register",
            object_type="governance.planningdemand",
            actions=("CREATE",),
            when=lambda event: bool((event.after or {}).get("source_contract")),
        ),
        Tally(
            task="contract-renewal-extend-addendum",
            object_type="governance.contractinstrument",
            actions=("CREATE",),
            where={"instrument_type": "ADDENDUM"},
            when=lambda event: bool((event.after or {}).get("end_date")),
            unit_field="contract__unit_id",
        ),
        Tally(
            task="contract-renewal-start-start",
            object_type=INSTANCE,
            actions=("CREATE",),
            where={"context": RENEWAL},
        ),
        Tally(
            task="contract-renewal-perform-perform",
            object_type="work.task",
            actions=("UPDATE",),
            where={"source_type": "governance.processtoken", "status": "DONE"},
            changed="status",
            when=_renewal_step,
        ),
        # A cancellation requested by someone, or the cascade of closing the contract, names its actor.
        Tally(
            task="contract-renewal-cancel-cancel",
            object_type=INSTANCE,
            actions=("WORKFLOW_BPMS_INSTANCE_CANCELLED",),
            when=lambda event: event.actor_id is not None and _renewal_instance(event),
        ),
        Tally(
            task="contract-renewal-autocancel-autocancel",
            object_type=INSTANCE,
            actions=("WORKFLOW_BPMS_INSTANCE_CANCELLED",),
            when=lambda event: event.actor_id is None and _renewal_instance(event),
        ),
    ),
    roles=CONTRACT_ROLES,
    mapping_version=2,  # the renewal's flow runs on its process
)

INSTRUMENTATIONS = (
    ACQUISITION_CATALOGS,
    ACQUISITION_EXECUTION,
    PROCUREMENT_FLOW,
    CONTRACT_ADMINISTRATION,
    CONTRACT_REVIEW,
    SUPPLIER_EVALUATION,
    CONTRACT_RENEWAL,
)

PARTIAL: dict = {}
