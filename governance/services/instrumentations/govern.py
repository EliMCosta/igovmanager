"""Govern ICT (GOVTIC-1)."""

from datetime import timedelta

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import ArchitectureTransition, DeploymentTarget, GovernanceDecision, ReleaseStage
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow

GOVERNANCE_DECISIONS = StateFlow(
    process_key="governance-decisions",
    model=GovernanceDecision,
    state_field="status",
    activities={"OPEN": "follow", "IN_PROGRESS": "follow"},
    ends={"IMPLEMENTED": ("IMPLEMENTED", "close"), "CANCELLED": ("CANCELLED", "close")},
    start=frozenset({"OPEN"}),
    discard=frozenset({"OPEN", "IN_PROGRESS"}),
    responsible={"follow": "owner"},
    roles=(CapabilityCode.GOVERNANCE_MANAGE,),
    rework_definition=_("Decisions have no return step; none is counted."),
)

CATALOG_RECORDS = (
    "governance.service",
    "governance.product",
    "governance.application",
    "governance.configurationitem",
    "governance.itprocess",
)


def _general_production(event) -> bool:
    """Only an accepted production stage for a general audience writes its versions to the catalog."""
    # One query per accepted stage, a rare event.
    return ReleaseStage.objects.filter(
        pk=(event.metadata or {}).get("stage") or None,
        target__environment="PRODUCTION",
        target__audience__in=DeploymentTarget.GENERAL_AUDIENCES,
    ).exists()


def _imported(event) -> bool:
    return bool((event.after or {}).get("external_source"))


# ponytail: catalog saves made by a release projection count as maintenance too (the audit row does not
# mark them); exclude them if the projection ever records its own marker.
CATALOG_TOPOLOGY = VolumeFlow(
    process_key="catalog-topology",
    tallies=(
        *(
            Tally(
                task="catalog-topology-catalog-1",
                object_type=object_type,
                actions=("CREATE", "UPDATE", "DELETE"),
            )
            for object_type in CATALOG_RECORDS
        ),
        # Every catalog save refreshes its canonical node; imported nodes have an external source.
        Tally(
            task="catalog-topology-node-1",
            object_type="governance.topologynode",
            actions=("CREATE", "UPDATE"),
            where={"external_source": ""},
        ),
        Tally(
            task="catalog-topology-scope-scope",
            object_type="governance.topologynode",
            actions=("UPDATE",),
            changed="unit",
            when=_imported,
        ),
        Tally(
            task="catalog-topology-edge-1",
            object_type="governance.topologyedge",
            actions=("CREATE", "UPDATE"),
            unit_field="source__unit_id",
        ),
        # The removal with a reason; the deletion that follows it is not counted again.
        Tally(
            task="catalog-topology-remove-remove",
            object_type="governance.topologyedge",
            actions=("TOPOLOGY_EDGE_REMOVED",),
            unit_field="source__unit_id",
        ),
        Tally(
            task="catalog-topology-project-project",
            object_type="governance.release",
            actions=("RELEASE_ACCEPTED",),
            when=_general_production,
        ),
    ),
    roles=(
        CapabilityCode.TOPOLOGY_MANAGE,
        CapabilityCode.SERVICES_MANAGE,
        CapabilityCode.PRODUCTS_MANAGE,
        CapabilityCode.APPLICATIONS_MANAGE,
        CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
        CapabilityCode.PROCESSES_MANAGE,
    ),
)


def _realizing(event) -> bool:
    """A verification made by the realization of a transition of this element.

    ``verify`` refuses an element with an approved, unrealized transition unless that transition is being
    realized, and the realization is stamped right after it (recovered events find it by time).
    """
    # One query per element verification, a deliberate reviewer action.
    at = event.occurred_at
    return ArchitectureTransition.objects.filter(
        Q(realized_at__isnull=True, scenario__plan_revision__state="APPROVED")
        | Q(realized_at__gte=at, realized_at__lte=at + timedelta(minutes=1)),
        element_id=event.object_id,
    ).exists()


ARCHITECTURE_RECORDS = ("governance.architectureelement", "governance.architecturerelation")
ARCHITECTURE_PROPOSALS = ("governance.architecturescenario", "governance.architecturetransition")

# Counts the WORKFLOW_ARCHITECTURE_* events: plan revision clones copy records without them.
ARCHITECTURE_TRANSITION = VolumeFlow(
    process_key="architecture-transition",
    tallies=(
        *(
            Tally(
                task="architecture-transition-model-1",
                object_type=object_type,
                actions=(
                    "WORKFLOW_ARCHITECTURE_CREATE",
                    "WORKFLOW_ARCHITECTURE_UPDATE",
                    "WORKFLOW_ARCHITECTURE_RELATION_RETIRE",
                ),
            )
            for object_type in ARCHITECTURE_RECORDS
        ),
        Tally(
            task="architecture-transition-verify-1",
            object_type="governance.architectureelement",
            actions=("WORKFLOW_ARCHITECTURE_VERIFY",),
            when=_realizing,
        ),
        *(
            Tally(
                task="architecture-transition-verify_baseline-1",
                object_type=object_type,
                actions=("WORKFLOW_ARCHITECTURE_VERIFY",),
            )
            for object_type in ARCHITECTURE_RECORDS
        ),
        Tally(
            task="architecture-transition-baseline-1",
            object_type="governance.architecturesnapshot",
            actions=("WORKFLOW_ARCHITECTURE_BASELINE",),
        ),
        *(
            Tally(
                task="architecture-transition-scenario-scenario",
                object_type=object_type,
                actions=("WORKFLOW_ARCHITECTURE_CREATE", "WORKFLOW_ARCHITECTURE_UPDATE"),
            )
            for object_type in ARCHITECTURE_PROPOSALS
        ),
        Tally(
            task="architecture-transition-deliver-1",
            object_type="governance.architecturetransition",
            actions=("WORKFLOW_ARCHITECTURE_REALIZED",),
        ),
    ),
    roles=(CapabilityCode.ARCHITECTURE_MANAGE, CapabilityCode.ARCHITECTURE_REVIEW),
)

INSTRUMENTATIONS = (GOVERNANCE_DECISIONS, CATALOG_TOPOLOGY, ARCHITECTURE_TRANSITION)

PARTIAL: dict = {}
