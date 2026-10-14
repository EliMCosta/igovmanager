"""Govern ICT (GOVTIC-1)."""

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import GovernanceDecision
from governance.services.instrumentations.base import StateFlow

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

INSTRUMENTATIONS = (GOVERNANCE_DECISIONS,)

PARTIAL: dict = {}
