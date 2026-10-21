"""Assure controls and respond to audits (GOVTIC-5.2, 5.3)."""

from django.utils.translation import gettext_lazy as _

from compliance.models import (
    LEGACY_ASSESSMENT_STATES,
    AssessmentState,
    BaselineRevision,
    ControlAssessment,
    ControlException,
    ControlTestRevision,
    ExternalAuditDiligence,
    FindingDisposition,
)
from core.models import CapabilityCode
from governance.models import GRCReport
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow

COMPLIANCE_ROLES = (CapabilityCode.COMPLIANCE_VIEW, CapabilityCode.COMPLIANCE_ASSURANCE_READ)

COMPLIANCE_BASELINE = StateFlow(
    process_key="compliance-baseline",
    model=BaselineRevision,
    activities={"DRAFT": "prepare"},
    # SUPERSEDED is a discarded draft, or (after the end) an active baseline replaced by the next one;
    # the outcome cannot depend on the state left, so a discard completes instead of cancelling.
    ends={"ACTIVE": ("ACTIVE", "activate"), "SUPERSEDED": ("DISCARDED", "discard")},
    start=frozenset({"DRAFT"}),
    responsible={"prepare": "created_by"},
    unit_field="program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_("Baselines have no return step; none is counted."),
)

CONTROL_ASSESSMENT = StateFlow(
    process_key="control-assessment",
    model=ControlAssessment,
    activities={
        AssessmentState.DRAFT: "prepare",
        AssessmentState.IN_PROGRESS: "prepare",
        AssessmentState.RETURNED: "prepare",
        AssessmentState.SUBMITTED: "review",
    },
    ends={
        AssessmentState.APPROVED: ("APPROVED", "freeze"),
        AssessmentState.REMOVED: ("CANCELLED", "campaign"),
    },
    start=frozenset({AssessmentState.DRAFT}),
    rework=frozenset({AssessmentState.RETURNED}),
    # Audit snapshots and process events recorded before the codes were renamed keep the old ones.
    legacy=LEGACY_ASSESSMENT_STATES,
    mapping_version=2,
    responsible={"prepare": "executor", "review": "reviewer"},
    unit_field="campaign__program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_(
        "A submitted assessment sent back to execution, returned by its reviewer or withdrawn by its executor."
    ),
)

CONTROL_EXCEPTION = StateFlow(
    process_key="control-exception",
    model=ControlException,
    state_field="status",
    activities={"REQUESTED": "decide", "APPROVED": "monitor"},
    ends={
        "REJECTED": ("REJECTED", "decide"),
        "EXPIRED": ("EXPIRED", "expire"),
        # Revoking a request is its requester withdrawing it; revoking an approval closes it early.
        "REVOKED": ("REVOKED", {None: "revoke", "REQUESTED": "withdraw"}),
    },
    start=frozenset({"REQUESTED"}),
    responsible={"monitor": "requested_by"},
    unit_field="program_control__baseline__program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_("Exception requests have no return step; none is counted."),
)


def readable_reports(actor):
    from governance.services.grc_reports import can_read_report

    # ponytail: the read rule depends on kind, state and columns, so every report is checked in Python;
    # reports are periodic and few. Express can_read_report as a Q if they grow to thousands.
    return GRCReport.objects.filter(
        pk__in=[report.pk for report in GRCReport.objects.all() if can_read_report(actor, report)]
    )


# Periodic GRC reports carry the human steps of the diagram; compliance exports (ComplianceReport) only
# queue and generate files, and one process maps one record type.
COMPLIANCE_REPORTS = StateFlow(
    process_key="compliance-reports",
    model=GRCReport,
    activities={"DRAFT": "submit", "RETURNED": "request", "REVIEW": "review"},
    ends={"VALIDATED": ("VALIDATED", "review")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    responsible={"submit": "created_by", "request": "created_by", "review": "reviewer"},
    predecessor_field="predecessor",
    roles=(CapabilityCode.GOVERNANCE_MANAGE, *COMPLIANCE_ROLES),
    visible=readable_reports,
    rework_definition=_("A report snapshot returned by its reviewer for adjustment."),
)

CONTROL_TEST_PROCEDURES = StateFlow(
    process_key="control-test-procedures",
    model=ControlTestRevision,
    activities={"DRAFT": "draft", "RETURNED": "draft", "REVIEW": "review"},
    ends={"APPROVED": ("APPROVED", "review")},
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    ignored=frozenset({"LEGACY"}),  # procedures from before the revision flow
    responsible={"draft": "author", "review": "reviewer"},
    unit_field="test__program_control__baseline__program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_("A procedure revision returned by its reviewer to drafting."),
)

AUDIT_DILIGENCE = StateFlow(
    process_key="audit-diligence",
    model=ExternalAuditDiligence,
    state_field="status",
    # An approved response leaves the request UNDER_REVIEW until it is sent: review includes that wait.
    activities={
        "RECEIVED": "prepare",
        "IN_PROGRESS": "prepare",
        "UNDER_REVIEW": "review",
        "RESPONDED": "close",
    },
    ends={"CLOSED": ("CLOSED", "close")},
    start=frozenset({"RECEIVED"}),
    rework=frozenset({"IN_PROGRESS"}),  # entered from review only: RECEIVED waits in the same activity
    responsible={"prepare": "owner"},
    unit_field="engagement__program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_("A response rejected by the second line, sent back to preparation."),
)

FINDING = "compliance.compliancefinding"
ACTION = "compliance.findingaction"
RESPONSE = "compliance.findingresponse"

FINDING_RESPONSE = VolumeFlow(
    process_key="finding-response",
    tallies=(
        Tally(
            task="finding-response-record-raise",
            object_type=FINDING,
            actions=("CREATE",),
            where={"external_report": None},
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-record-external",
            object_type=FINDING,
            actions=("CREATE",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-record-external",
            object_type="compliance.externalauditreport",
            actions=("CREATE",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-record-assign",
            object_type=FINDING,
            actions=("WORKFLOW_REASSIGN",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-record-1",
            object_type=FINDING,
            actions=("COMPLIANCE_FINDING_RISKS_LINKED",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-correct-1",
            object_type=FINDING,
            actions=("WORKFLOW_LINK_CONTROLS",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-correct-1",
            object_type=ACTION,
            actions=("CREATE", "WORKFLOW_EDIT", "WORKFLOW_CANCEL", "WORKFLOW_REASSIGN"),
            unit_field="finding__program__unit_id",
        ),
        Tally(
            task="finding-response-correct-request",
            object_type=FINDING,
            actions=("WORKFLOW_EXTENSION_REQUEST",),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-correct-decide",
            object_type=FINDING,
            actions=("WORKFLOW_EXTENSION_APPROVE", "WORKFLOW_EXTENSION_REJECT"),
            unit_field="program__unit_id",
        ),
        Tally(
            task="finding-response-respond-1",
            object_type=RESPONSE,
            actions=("CREATE",),
            unit_field="finding__program__unit_id",
        ),
        Tally(
            task="finding-response-review-1",
            object_type=RESPONSE,
            actions=("WORKFLOW_APPROVE", "WORKFLOW_RETURN"),
            unit_field="finding__program__unit_id",
        ),
        Tally(
            task="finding-response-send-1",
            object_type=RESPONSE,
            actions=("WORKFLOW_SEND",),
            unit_field="finding__program__unit_id",
        ),
        Tally(
            task="finding-response-verify-1",
            object_type=ACTION,
            actions=("WORKFLOW_ACTION_IN_PROGRESS", "WORKFLOW_ACTION_COMPLETED"),
            unit_field="finding__program__unit_id",
        ),
        Tally(
            task="finding-response-verify-1",
            object_type="compliance.evidenceartifact",
            actions=("CREATE",),
            when=lambda event: bool((event.after or {}).get("finding_action")),
            unit_field="finding_action__finding__program__unit_id",
        ),
    ),
    roles=COMPLIANCE_ROLES,
)

FINDING_DISPOSITIONS = StateFlow(
    process_key="finding-dispositions",
    model=FindingDisposition,
    state_field="decision",
    activities={"PENDING": "decide"},
    ends={"CORRECT": ("CORRECT", "apply"), "REPLAN": ("REPLAN", "apply"), "KEEP": ("KEEP", "apply")},
    start=frozenset({"PENDING"}),
    unit_field="finding__program__unit_id",
    roles=COMPLIANCE_ROLES,
    rework_definition=_("Dispositions are decided once; none is counted."),
)

INSTRUMENTATIONS = (
    COMPLIANCE_BASELINE,
    CONTROL_ASSESSMENT,
    CONTROL_EXCEPTION,
    COMPLIANCE_REPORTS,
    CONTROL_TEST_PROCEDURES,
    AUDIT_DILIGENCE,
    FINDING_RESPONSE,
    FINDING_DISPOSITIONS,
)

# Workflow -> why it is only partly observable (shown in the coverage matrix).
PARTIAL: dict = {}
