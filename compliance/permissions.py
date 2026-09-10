from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from rest_framework.permissions import SAFE_METHODS, BasePermission

from core.models import CapabilityCode, Role
from core.permissions import (
    apply_active_unit_scope,
    globally_scoped,
    has_capability,
    is_independent_auditor,
    permitted_unit_ids,
)
from core.unit_scope import active_unit_scope

COMPLIANCE_CAPABILITY = CapabilityCode.COMPLIANCE_VIEW
COMPLIANCE_ASSURANCE_CAPABILITY = CapabilityCode.COMPLIANCE_ASSURANCE_READ


def is_audit_user(user) -> bool:
    if not user or not user.is_authenticated or user.is_superuser:
        return False
    cached = getattr(user, "_compliance_is_audit_user", None)
    if cached is None:
        cached = is_independent_auditor(user)
        user._compliance_is_audit_user = cached
    return cached


def _read_capability(user) -> str:
    return COMPLIANCE_ASSURANCE_CAPABILITY if is_audit_user(user) else COMPLIANCE_CAPABILITY


class ComplianceAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        if request.method not in SAFE_METHODS and is_audit_user(request.user):
            return False
        return can_access_compliance(request.user)


def can_access_compliance(user, *, known_roles=None, known_capabilities=None) -> bool:
    """Apply the same coarse access policy used by compliance web and API views."""
    if not user or not user.is_authenticated:
        return False
    if known_roles is not None:
        known_roles = set(known_roles)
        if Role.AUDITOR in known_roles and not user.is_superuser:
            return bool(
                known_capabilities is not None and COMPLIANCE_ASSURANCE_CAPABILITY in known_capabilities
            ) or has_capability(user, COMPLIANCE_ASSURANCE_CAPABILITY)
        if user.is_superuser or (
            known_capabilities is not None
            and (
                COMPLIANCE_CAPABILITY in known_capabilities
                or COMPLIANCE_ASSURANCE_CAPABILITY in known_capabilities
            )
        ):
            return True
        if known_capabilities is None and has_capability(user, COMPLIANCE_CAPABILITY):
            return True
    elif is_audit_user(user):
        return has_capability(user, COMPLIANCE_ASSURANCE_CAPABILITY)
    elif has_capability(user, COMPLIANCE_CAPABILITY):
        return True
    from compliance.models import (
        ComplianceFinding,
        ControlAssessment,
        ExternalAuditDiligence,
        FindingAction,
    )

    return (
        ControlAssessment.objects.filter(Q(executor=user) | Q(reviewer=user)).exists()
        or ExternalAuditDiligence.objects.filter(owner=user).exists()
        or ComplianceFinding.objects.filter(owner=user).exists()
        or FindingAction.objects.filter(owner=user).exists()
    )


def scoped_programs(user, capability=COMPLIANCE_CAPABILITY) -> QuerySet:
    from compliance.models import ComplianceProgram

    queryset = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    read_capability = _read_capability(user) if capability == COMPLIANCE_CAPABILITY else capability
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        authorized = queryset.filter(unit_id__in=unit_ids)
    return apply_active_unit_scope(authorized, user)


def can_view_program(user, program) -> bool:
    if not user.is_authenticated:
        return False
    capability = _read_capability(user)
    scope = active_unit_scope(user)
    if scope is not None and not scope.contains(program.unit_id):
        return False
    if program.unit_id is None:
        return globally_scoped(user, capability=capability)
    return has_capability(user, capability, unit_id=str(program.unit_id))


def can_manage_program(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_capability(user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, unit_id=unit_id)


def can_execute_assessment(user, assessment) -> bool:
    from compliance.models import AssessmentState, CampaignStatus

    return (
        assessment.executor_id == user.pk
        and assessment.campaign.status == CampaignStatus.ACTIVE
        and assessment.state
        in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }
    )


def can_review_program(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_capability(user, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, unit_id=unit_id)


def can_coordinate_findings(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_capability(user, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, unit_id=unit_id)


def can_register_external_report(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_capability(user, CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE, unit_id=unit_id)


def can_manage_external_audit(user, program) -> bool:
    return can_register_external_report(user, program)


def can_handle_diligence(user, diligence) -> bool:
    if is_audit_user(user):
        return False
    return diligence.owner_id == user.pk or can_coordinate_findings(user, diligence.engagement.program)


def can_prepare_diligence_response(user, diligence) -> bool:
    if is_audit_user(user):
        return False
    return diligence.owner_id == user.pk or can_manage_external_audit(user, diligence.engagement.program)


def can_create_finding_action(user, finding) -> bool:
    if is_audit_user(user):
        return False
    return finding.owner_id == user.pk or can_coordinate_findings(user, finding.program)


def can_edit_finding(user, finding) -> bool:
    return can_coordinate_findings(user, finding.program)


def can_handle_finding_action(user, action) -> bool:
    if is_audit_user(user):
        return False
    return user.pk in {action.owner_id, action.finding.owner_id} or can_coordinate_findings(
        user, action.finding.program
    )


def can_import_catalog(user) -> bool:
    if is_audit_user(user):
        return False
    return has_capability(user, CapabilityCode.SCF_CATALOG_IMPORT, unit_id="")


def ensure_program_access(user, program, *, manage=False, review=False) -> None:
    allowed = (
        can_manage_program(user, program)
        if manage
        else can_review_program(user, program)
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
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        if is_audit_user(user):
            authorized = queryset.filter(campaign__program__unit_id__in=unit_ids)
        else:
            authorized = queryset.filter(
                Q(campaign__program__unit_id__in=unit_ids) | Q(executor=user)
            ).distinct()
    return apply_active_unit_scope(authorized, user, "campaign__program__unit_id")


def scoped_findings(user) -> QuerySet:
    from compliance.models import ComplianceFinding

    queryset = ComplianceFinding.objects.select_related(
        "program__unit",
        "assessment__program_control__control",
        "external_report",
        "owner",
    )
    read_capability = _read_capability(user)
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        if is_audit_user(user):
            authorized = queryset.filter(program__unit_id__in=unit_ids)
        else:
            authorized = queryset.filter(
                Q(program__unit_id__in=unit_ids) | Q(owner=user) | Q(actions__owner=user)
            ).distinct()
    return apply_active_unit_scope(authorized, user, "program__unit_id")


def scoped_external_audit_engagements(user) -> QuerySet:
    from compliance.models import ExternalAuditEngagement

    queryset = ExternalAuditEngagement.objects.select_related("program__unit", "registered_by")
    read_capability = _read_capability(user)
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        programs = scoped_programs(user, capability=read_capability)
        if is_audit_user(user):
            authorized = queryset.filter(program__in=programs)
        else:
            authorized = queryset.filter(
                Q(program__in=programs)
                | Q(diligences__owner=user)
                | Q(reports__findings__owner=user)
                | Q(reports__findings__actions__owner=user)
            ).distinct()
    return apply_active_unit_scope(authorized, user, "program__unit_id")


def scoped_external_audit_diligences(user) -> QuerySet:
    from compliance.models import ExternalAuditDiligence

    queryset = ExternalAuditDiligence.objects.select_related(
        "engagement__program__unit",
        "owner",
        "closed_by",
    )
    read_capability = _read_capability(user)
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        programs = scoped_programs(user, capability=read_capability)
        if is_audit_user(user):
            authorized = queryset.filter(engagement__program__in=programs)
        else:
            authorized = queryset.filter(Q(engagement__program__in=programs) | Q(owner=user)).distinct()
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
    )
    read_capability = _read_capability(user)
    programs = scoped_programs(user, capability=read_capability)
    if is_audit_user(user):
        visible = (
            Q(program__in=programs)
            | Q(assessment__in=scoped_assessments(user))
            | Q(finding_action__finding__in=scoped_findings(user))
        )
    else:
        visible = (
            Q(program__in=programs)
            | Q(assessment__in=scoped_assessments(user))
            | Q(finding_action__owner=user)
            | Q(finding_action__finding__owner=user)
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


def can_download_evidence(user, evidence) -> bool:
    if is_audit_user(user):
        return scoped_evidence(user).filter(pk=evidence.pk).exists()
    if evidence.uploaded_by_id == user.pk:
        return True
    if evidence.assessment_id and user.pk in {
        evidence.assessment.executor_id,
        evidence.assessment.reviewer_id,
    }:
        return True
    if evidence.finding_action_id and user.pk in {
        evidence.finding_action.owner_id,
        evidence.finding_action.finding.owner_id,
    }:
        return True
    if can_view_program(user, evidence.program):
        return True
    if not evidence.shared_with_descendants or evidence.program.unit_id is not None:
        return False
    child_unit_ids = evidence.program.unit_programs.values_list("unit_id", flat=True)
    return has_capability(user, _read_capability(user)) and bool(
        set(str(value) for value in child_unit_ids)
        & permitted_unit_ids(user, capability=_read_capability(user))
    )
