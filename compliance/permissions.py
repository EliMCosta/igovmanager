from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from rest_framework.permissions import BasePermission

from core.models import Role, RoleAssignment
from core.permissions import globally_scoped, has_role, permitted_unit_ids

COMPLIANCE_ROLES = [Role.ADMIN, Role.GOVERNANCE_MANAGER, Role.COMPLIANCE_MANAGER, Role.VIEWER]


def is_audit_user(user) -> bool:
    if not user or not user.is_authenticated or user.is_superuser:
        return False
    cached = getattr(user, "_compliance_is_audit_user", None)
    if cached is None:
        cached = RoleAssignment.objects.filter(user=user, role=Role.AUDITOR).exists()
        user._compliance_is_audit_user = cached
    return cached


class ComplianceAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        return can_access_compliance(request.user)


def can_access_compliance(user, *, known_roles=None) -> bool:
    """Apply the same coarse access policy used by compliance web and API views."""
    if not user or not user.is_authenticated:
        return False
    if known_roles is not None:
        known_roles = set(known_roles)
        if Role.AUDITOR in known_roles and not user.is_superuser:
            return False
        if user.is_superuser or known_roles.intersection(COMPLIANCE_ROLES):
            return True
    elif is_audit_user(user):
        return False
    elif has_role(user, *COMPLIANCE_ROLES):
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


def scoped_programs(user, roles=None) -> QuerySet:
    from compliance.models import ComplianceProgram

    selected_roles = list(roles or COMPLIANCE_ROLES)
    queryset = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    if is_audit_user(user):
        return queryset.none()
    if globally_scoped(user, selected_roles):
        return queryset
    unit_ids = permitted_unit_ids(user, selected_roles)
    return queryset.filter(unit_id__in=unit_ids)


def can_view_program(user, program) -> bool:
    if not user.is_authenticated or is_audit_user(user):
        return False
    if program.unit_id is None:
        return globally_scoped(user, COMPLIANCE_ROLES)
    return has_role(user, *COMPLIANCE_ROLES, unit_id=str(program.unit_id))


def can_manage_program(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=unit_id)


def can_review_program(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(user, Role.ADMIN, Role.COMPLIANCE_MANAGER, unit_id=unit_id)


def can_coordinate_findings(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(
        user,
        Role.ADMIN,
        Role.GOVERNANCE_MANAGER,
        Role.COMPLIANCE_MANAGER,
        unit_id=unit_id,
    )


def can_register_external_report(user, program) -> bool:
    if is_audit_user(user):
        return False
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(user, Role.ADMIN, Role.COMPLIANCE_MANAGER, unit_id=unit_id)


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
    from compliance.models import FindingStatus

    return finding.status in {FindingStatus.OPEN, FindingStatus.REMEDIATING} and (
        finding.owner_id == user.pk or can_coordinate_findings(user, finding.program)
    )


def can_edit_finding(user, finding) -> bool:
    from compliance.models import FindingStatus

    return finding.status not in {
        FindingStatus.INTERNALLY_COMPLETED,
        FindingStatus.CLOSED,
    } and can_coordinate_findings(user, finding.program)


def can_handle_finding_action(user, action) -> bool:
    if is_audit_user(user):
        return False
    return user.pk in {action.owner_id, action.finding.owner_id} or can_coordinate_findings(
        user, action.finding.program
    )


def can_import_catalog(user) -> bool:
    if is_audit_user(user):
        return False
    return has_role(user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id="")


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
    if is_audit_user(user):
        return queryset.none()
    if globally_scoped(user, COMPLIANCE_ROLES):
        return queryset
    unit_ids = permitted_unit_ids(user, COMPLIANCE_ROLES)
    return queryset.filter(Q(campaign__program__unit_id__in=unit_ids) | Q(executor=user)).distinct()


def scoped_findings(user) -> QuerySet:
    from compliance.models import ComplianceFinding

    queryset = ComplianceFinding.objects.select_related(
        "program__unit",
        "assessment__program_control__control",
        "external_report",
        "owner",
    )
    if is_audit_user(user):
        return queryset.none()
    if globally_scoped(user, COMPLIANCE_ROLES):
        return queryset
    unit_ids = permitted_unit_ids(user, COMPLIANCE_ROLES)
    return queryset.filter(
        Q(program__unit_id__in=unit_ids) | Q(owner=user) | Q(actions__owner=user)
    ).distinct()


def scoped_external_audit_engagements(user) -> QuerySet:
    from compliance.models import ExternalAuditEngagement

    queryset = ExternalAuditEngagement.objects.select_related("program__unit", "registered_by")
    if is_audit_user(user):
        return queryset.none()
    if globally_scoped(user, COMPLIANCE_ROLES):
        return queryset
    programs = scoped_programs(user)
    return queryset.filter(
        Q(program__in=programs)
        | Q(diligences__owner=user)
        | Q(reports__findings__owner=user)
        | Q(reports__findings__actions__owner=user)
    ).distinct()


def scoped_external_audit_diligences(user) -> QuerySet:
    from compliance.models import ExternalAuditDiligence

    queryset = ExternalAuditDiligence.objects.select_related(
        "engagement__program__unit",
        "owner",
        "closed_by",
    )
    if is_audit_user(user):
        return queryset.none()
    if globally_scoped(user, COMPLIANCE_ROLES):
        return queryset
    programs = scoped_programs(user)
    return queryset.filter(Q(engagement__program__in=programs) | Q(owner=user)).distinct()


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
    if is_audit_user(user):
        return queryset.none()
    programs = scoped_programs(user)
    visible = (
        Q(program__in=programs)
        | Q(assessment__in=scoped_assessments(user))
        | Q(finding_action__owner=user)
        | Q(finding_action__finding__owner=user)
    )
    if not globally_scoped(user, COMPLIANCE_ROLES):
        unit_ids = permitted_unit_ids(user, COMPLIANCE_ROLES)
        visible |= Q(
            program__unit__isnull=True,
            program__unit_programs__unit_id__in=unit_ids,
            shared_with_descendants=True,
        )
    return queryset.filter(visible).distinct()


def can_download_evidence(user, evidence) -> bool:
    if is_audit_user(user):
        return False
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
    return has_role(user, *COMPLIANCE_ROLES) and bool(
        set(str(value) for value in child_unit_ids) & permitted_unit_ids(user, COMPLIANCE_ROLES)
    )
