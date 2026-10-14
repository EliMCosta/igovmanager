"""Operate services, changes and releases (GOVTIC-3.2, 3.3)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import ChangeAssessment
from governance.release_models import Release
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow
from governance.services.instrumentations.plan import PLANNING_ROLES
from governance.services.releases import RELEASE_CAP


def _after(name: str, prefix: str):
    """The audited record's ``name`` starts with ``prefix`` (improvements name their source this way)."""
    return lambda event: str((event.after or {}).get(name) or "").startswith(prefix)


SERVICE_PRACTICES = VolumeFlow(
    process_key="service-practices",
    tallies=(
        Tally(
            task="service-practices-prepare-1",
            object_type="governance.processpractice",
            actions=("CREATE", "UPDATE"),
        ),
        # A new revision of a policy is its review; the first revision is its definition.
        Tally(
            task="service-practices-review-1",
            object_type="governance.changepolicy",
            actions=("CREATE",),
            when=lambda event: int((event.after or {}).get("revision") or 1) > 1,
        ),
        Tally(
            task="service-practices-prepare-1",
            object_type="governance.changepolicy",
            actions=("CREATE", "UPDATE"),
            where={"approved_at": None},  # approved policies are immutable; approval is counted below
        ),
        Tally(
            task="service-practices-approve-1",
            object_type="governance.changepolicy",
            actions=("WORKFLOW_APPROVE",),
        ),
        Tally(
            task="service-practices-operate-1",
            object_type="governance.changeauthorization",
            actions=("CREATE",),
            when=lambda event: (event.after or {}).get("policy") is not None,
            unit_field="change__unit_id",
        ),
        Tally(
            task="service-practices-review-1",
            object_type="governance.processcapabilityassessment",
            actions=("CREATE",),
        ),
        Tally(
            task="service-practices-revoke-revoke",
            object_type="governance.changepolicy",
            actions=("WORKFLOW_REVOKE",),
        ),
    ),
    roles=(CapabilityCode.PROCESSES_MANAGE, CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
)

# ponytail: GLPI tickets resolved against an agreement arrive in bulk, so they count under their own task
# (observe-import) and never swamp manual observations. Sample or aggregate them if a period grows too large.
SERVICE_LEVELS = VolumeFlow(
    process_key="service-levels",
    tallies=(
        # Creating an agreement also requests its approval; the save alone is counted.
        Tally(
            task="service-levels-agreement-1",
            object_type="governance.serviceagreement",
            actions=("CREATE", "UPDATE"),
            where={"approved_at": None},
        ),
        Tally(
            task="service-levels-approve-1",
            object_type="governance.serviceagreement",
            actions=("WORKFLOW_APPROVE",),
        ),
        Tally(
            task="service-levels-observe-import",
            object_type="governance.serviceobservation",
            actions=("WORKFLOW_RECEIVE",),
            when=lambda event: str((event.metadata or {}).get("source", "")).startswith("GLPI:"),
        ),
        Tally(
            task="service-levels-observe-manual",
            object_type="governance.serviceobservation",
            actions=("WORKFLOW_RECEIVE",),  # every other source; the first matching rule counts
        ),
        # Observations are immutable except for the measurement they are projected into.
        Tally(
            task="service-levels-observe-project",
            object_type="governance.serviceobservation",
            actions=("UPDATE",),
            changed="measurement",
        ),
        Tally(
            task="service-levels-observe-breach",
            object_type="governance.serviceimprovement",
            actions=("CREATE",),
            when=_after("source_key", "observation:"),
        ),
        Tally(
            task="service-levels-collect-1",
            object_type="governance.collectedexecutionevidence",
            actions=("CREATE",),
            unit_field="collection__unit_id",
        ),
        Tally(
            task="service-levels-refer-1",
            object_type="governance.contractperformancereview",
            actions=("WORKFLOW_PREPARE_FROM_SERVICE",),
            unit_field="contract__unit_id",
        ),
    ),
    roles=(
        CapabilityCode.SERVICES_MANAGE,
        CapabilityCode.GOVERNANCE_MANAGE,
        CapabilityCode.INDICATORS_MANAGE,
    ),
)

# ponytail: a handover has no stored state (accepted_at only), so it is counted, not followed as a case.
# Make it a StateFlow once states can be derived from a field being set.
SERVICE_HANDOVER = VolumeFlow(
    process_key="service-handover",
    tallies=(
        Tally(
            task="service-handover-prepare-1",
            object_type="governance.planningoperationalhandover",
            actions=("WORKFLOW_HANDOVER_SAVE",),
            unit_field="action__execution_unit_id",
        ),
        Tally(
            task="service-handover-accept-1",
            object_type="governance.planningoperationalhandover",
            actions=("WORKFLOW_HANDOVER_ACCEPT",),
            unit_field="action__execution_unit_id",
        ),
    ),
    roles=(*PLANNING_ROLES, CapabilityCode.SERVICES_MANAGE),
)

_RECONCILIATION = _after("source_key", "configuration:")
CONFIGURATION_VERIFICATION = VolumeFlow(
    process_key="configuration-verification",
    tallies=(
        Tally(
            task="configuration-verification-observe-1",
            object_type="governance.configurationobservation",
            actions=("CREATE",),
        ),
        # The comparison with the installed version is recorded with its drift result.
        Tally(
            task="configuration-verification-compare-1",
            object_type="governance.configurationobservation",
            actions=("WORKFLOW_OBSERVE_CONFIGURATION",),
        ),
        Tally(
            task="configuration-verification-refer-1",
            object_type="governance.serviceimprovement",
            actions=("CREATE",),
            when=_RECONCILIATION,
        ),
        # Treatment started, action recorded or task created: one count per operation.
        *(
            Tally(
                task="configuration-verification-follow-1",
                object_type="governance.serviceimprovement",
                actions=("UPDATE",),
                changed=name,
                when=_RECONCILIATION,
            )
            for name in ("action_recorded_at", "started_at", "task")
        ),
        Tally(
            task="configuration-verification-verify-verify",
            object_type="governance.serviceimprovement",
            actions=("UPDATE",),
            changed="verified_at",
            when=_RECONCILIATION,
        ),
    ),
    roles=(
        CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
        CapabilityCode.GOVERNANCE_MANAGE,
        CapabilityCode.SERVICES_MANAGE,
    ),
)

# ponytail: an outcome consolidated from release stages ends on the "close" path like one recorded by
# hand; the save does not say which. Split on WORKFLOW_CONSOLIDATE if the path must tell them apart.
CHANGE_CONTROL = StateFlow(
    process_key="change-control",
    model=ChangeAssessment,
    state_field="status",
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "ASSESSED": "review", "APPROVED": "execute"},
    ends={
        "REJECTED": ("REJECTED", "review"),
        "IMPLEMENTED": ("IMPLEMENTED", "close"),
        "FAILED": ("FAILED", "close"),
        "CANCELLED": ("CANCELLED", "cancel"),
    },
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    discard=frozenset({"DRAFT", "RETURNED"}),
    responsible={"prepare": "owner", "review": "decision_reviewer", "execute": "owner"},
    roles=(CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    rework_definition=_(
        "A change returned to preparation by its reviewer, or sent back for replanning after approval."
    ),
)

# Stages run in parallel; the release waits in one activity per state (lazy mapping).
RELEASE_DELIVERY = StateFlow(
    process_key="release-delivery",
    model=Release,
    activities={"DRAFT": "plan", "APPROVED": "execute", "RUNNING": "execute"},
    ends={"COMPLETED": ("COMPLETED", "accept"), "CANCELLED": ("CANCELLED", "cancel")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"DRAFT"}),  # only replanning returns a release to planning
    discard=frozenset({"DRAFT"}),
    responsible={"plan": "owner", "execute": "owner"},
    roles=(RELEASE_CAP,),
    rework_definition=_("An approved or running release sent back to planning."),
)

INSTRUMENTATIONS = (
    SERVICE_PRACTICES,
    SERVICE_LEVELS,
    SERVICE_HANDOVER,
    CONFIGURATION_VERIFICATION,
    CHANGE_CONTROL,
    RELEASE_DELIVERY,
)

# Workflow -> why it is only partly observable (shown in the coverage matrix).
PARTIAL: dict = {}
