from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from rest_framework.permissions import BasePermission

from compliance.lifecycle import archived
from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    apply_active_unit_scope,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
)

COMPLIANCE_CAPABILITY = CapabilityCode.COMPLIANCE_VIEW
COMPLIANCE_ASSURANCE_CAPABILITY = CapabilityCode.COMPLIANCE_ASSURANCE_READ


def is_audit_user(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    cached = getattr(user, "_compliance_is_audit_user", None)
    if cached is None:
        cached = bool(
            has_action_capability(user, COMPLIANCE_ASSURANCE_CAPABILITY, "read")
            and not has_action_capability(user, COMPLIANCE_CAPABILITY, "read")
        )
        user._compliance_is_audit_user = cached
    return cached


def _read_capability(user) -> str:
    return COMPLIANCE_ASSURANCE_CAPABILITY if is_audit_user(user) else COMPLIANCE_CAPABILITY


class ComplianceAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        return can_access_compliance(request.user)


def can_access_compliance(user, *, known_roles=None, known_capabilities=None) -> bool:
    """Apply the same coarse access policy used by compliance web and API views."""
    if not user or not user.is_authenticated:
        return False
    if known_roles is not None:
        known_roles = set(known_roles)
        if known_capabilities is not None:
            values = set(known_capabilities)
            if any(
                candidate in values
                for capability in (COMPLIANCE_CAPABILITY, COMPLIANCE_ASSURANCE_CAPABILITY)
                for candidate in action_capability_candidates(capability, "read")
            ):
                return True
        elif has_action_capability(user, COMPLIANCE_CAPABILITY, "read"):
            return True
    elif is_audit_user(user):
        return has_action_capability(user, COMPLIANCE_ASSURANCE_CAPABILITY, "read")
    elif has_action_capability(user, COMPLIANCE_CAPABILITY, "read"):
        return True
    return False


def scoped_programs(user, capability=COMPLIANCE_CAPABILITY) -> QuerySet:
    from compliance.models import ComplianceProgram

    queryset = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    read_capability = _read_capability(user) if capability == COMPLIANCE_CAPABILITY else capability
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        authorized = queryset.filter(unit_id__in=unit_ids)
    return apply_active_unit_scope(authorized, user)


def authorized_programs(user, capability=COMPLIANCE_CAPABILITY):
    from core.unit_scope import authorization_only

    with authorization_only(user):
        return scoped_programs(user, capability=capability)


def can_view_program(user, program) -> bool:
    if not user.is_authenticated:
        return False
    capability = _read_capability(user)
    if program.unit_id is None:
        return globally_scoped(user, capability=capability)
    return has_action_capability(user, capability, "read", unit_id=str(program.unit_id))


def can_export_program(user, program) -> bool:
    if not can_view_program(user, program):
        return False
    # An auditor who also reads compliance keeps the assurance export of the audit role.
    return any(
        has_action_capability(user, capability, "export", unit_id=str(program.unit_id or ""))
        for capability in (COMPLIANCE_CAPABILITY, COMPLIANCE_ASSURANCE_CAPABILITY)
    )


def can_manage_program(user, program, *, action: str = "update") -> bool:
    if archived(program):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        action,
        unit_id=unit_id,
    )


def can_execute_program(user, program) -> bool:
    if archived(program):
        return False
    return can_view_program(user, program) and has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        "execute",
        unit_id=str(program.unit_id or ""),
    )


def can_execute_assessment(user, assessment) -> bool:
    from compliance.models import AssessmentState, CampaignStatus

    return (
        assessment.executor_id == user.pk
        and can_execute_program(user, assessment.campaign.program)
        and assessment.campaign.status == CampaignStatus.ACTIVE
        and assessment.state
        in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }
    )


def can_review_program(user, program, *, action: str = "review") -> bool:
    if archived(program):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        action,
        unit_id=unit_id,
    )


def can_coordinate_findings(user, program, *, action: str = "update") -> bool:
    if archived(program):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
        action,
        unit_id=unit_id,
    )


def can_register_external_report(user, program, *, action: str = "update") -> bool:
    if archived(program):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_action_capability(
        user,
        CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        action,
        unit_id=unit_id,
    )


def can_manage_external_audit(user, program, *, action: str = "update") -> bool:
    return can_register_external_report(user, program, action=action)


def can_handle_diligence(user, diligence, *, action: str = "update") -> bool:
    return can_coordinate_findings(user, diligence.engagement.program, action=action)


def can_prepare_diligence_response(user, diligence, *, action: str = "update") -> bool:
    return bool(
        (
            diligence.owner_id == user.pk
            and can_coordinate_findings(user, diligence.engagement.program, action=action)
        )
        or can_manage_external_audit(user, diligence.engagement.program, action=action)
    )


def can_create_finding_action(user, finding) -> bool:
    return finding.owner_id == user.pk and can_coordinate_findings(
        user,
        finding.program,
        action="create",
    )


def can_edit_finding(user, finding) -> bool:
    return can_coordinate_findings(user, finding.program, action="update")


def can_handle_finding_action(user, action, *, permission_action: str = "update") -> bool:
    return user.pk in {action.owner_id, action.finding.owner_id} and can_coordinate_findings(
        user,
        action.finding.program,
        action=permission_action,
    )


def can_view_catalog_imports(user) -> bool:
    return has_action_capability(user, CapabilityCode.SCF_CATALOG_IMPORT, "read", unit_id="")


def ensure_program_access(
    user,
    program,
    *,
    manage=False,
    review=False,
    action: str | None = None,
) -> None:
    allowed = (
        can_manage_program(user, program, action=action or "update")
        if manage
        else can_review_program(user, program, action=action or "review")
        if review
        else can_view_program(user, program)
    )
    if not allowed:
        raise PermissionDenied


def scoped_assessments(user) -> QuerySet:
    from compliance.models import ControlAssessment

    queryset = ControlAssessment.objects.select_related(
        "campaign__program__unit",
        "program_control__control",
        "executor",
        "reviewer",
    )
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        authorized = queryset.filter(campaign__program__unit_id__in=unit_ids)
    return apply_active_unit_scope(authorized, user, "campaign__program__unit_id")


def review_queue_assessments(user) -> QuerySet:
    """SUBMITTED assessments awaiting this user's review: assigned to them, or
    unassigned in a program they are allowed to review. Mirrors the "can_review"
    gate assessment_detail uses for its Approve/Return buttons. Oldest submission
    first."""
    from compliance.models import AssessmentState, CampaignStatus

    reviewable_program_ids = [
        program.pk
        for program in scoped_programs(user, capability=CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW)
        if can_review_program(user, program)
    ]
    return (
        scoped_assessments(user)
        .filter(
            state=AssessmentState.SUBMITTED,
            campaign__status=CampaignStatus.ACTIVE,
            campaign__program_id__in=reviewable_program_ids,
        )
        .exclude(executor=user)
        .exclude(submitted_by=user)
        .filter(Q(reviewer=user) | Q(reviewer__isnull=True))
        .order_by("submitted_at", "pk")
    )


def scoped_findings(user) -> QuerySet:
    from compliance.models import ComplianceFinding

    queryset = ComplianceFinding.objects.select_related(
        "program__unit",
        "assessment__program_control__control",
        "assessment__campaign",
        "external_report",
        "owner",
    )
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        authorized = queryset.filter(program__in=authorized_programs(user, capability=read_capability))
    return apply_active_unit_scope(authorized, user, "program__unit_id")


def scoped_external_audit_engagements(user) -> QuerySet:
    from compliance.models import ExternalAuditEngagement

    queryset = ExternalAuditEngagement.objects.select_related("program__unit", "registered_by")
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        programs = authorized_programs(user, capability=read_capability)
        authorized = queryset.filter(program__in=programs)
    return apply_active_unit_scope(authorized, user, "program__unit_id")


def scoped_external_audit_diligences(user) -> QuerySet:
    from compliance.models import ExternalAuditDiligence

    queryset = ExternalAuditDiligence.objects.select_related(
        "engagement__program__unit",
        "owner",
        "closed_by",
    )
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        programs = authorized_programs(user, capability=read_capability)
        authorized = queryset.filter(engagement__program__in=programs)
    return apply_active_unit_scope(authorized, user, "engagement__program__unit_id")


def scoped_evidence(user) -> QuerySet:
    from compliance.models import EvidenceArtifact

    queryset = EvidenceArtifact.objects.select_related(
        "program",
        "assessment__executor",
        "assessment__reviewer",
        "finding_action__finding__owner",
        "finding_action__owner",
        "uploaded_by",
    ).prefetch_related("collectedexecutionevidence_set__execution")
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    programs = authorized_programs(user, capability=read_capability)
    from core.unit_scope import authorization_only

    with authorization_only(user):
        assessments = scoped_assessments(user)
        findings = scoped_findings(user)
    visible = (
        Q(program__in=programs) | Q(assessment__in=assessments) | Q(finding_action__finding__in=findings)
    )
    if not globally_scoped(user, capability=read_capability):
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        visible |= Q(
            program__unit__isnull=True,
            program__unit_programs__unit_id__in=unit_ids,
            shared_with_descendants=True,
        )
    authorized = queryset.filter(visible).distinct()
    return apply_active_unit_scope(authorized, user, "program__unit_id")


def can_export_evidence(user, evidence) -> bool:
    """Export in the evidence's unit, or in a unit it is shared with; visibility is checked apart."""

    def exports(unit_id) -> bool:
        # An auditor who also reads compliance keeps the assurance export of the audit role.
        return any(
            has_action_capability(user, capability, "export", unit_id=str(unit_id or ""))
            for capability in (COMPLIANCE_CAPABILITY, COMPLIANCE_ASSURANCE_CAPABILITY)
        )

    if exports(evidence.program.unit_id):
        return True
    if evidence.program.unit_id is not None or not evidence.shared_with_descendants:
        return False
    return any(
        exports(unit_id)
        for unit_id in evidence.program.unit_programs.exclude(unit_id=None).values_list("unit_id", flat=True)
    )


def downloadable_evidence(user, evidence) -> set:
    """Ids of the shown evidence files ``user`` may download; shown evidence is already visible."""
    return {item.pk for item in evidence if item.file and can_export_evidence(user, item)}


def can_download_evidence(user, evidence) -> bool:
    return scoped_evidence(user).filter(pk=evidence.pk).exists() and can_export_evidence(user, evidence)
