from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from rest_framework.permissions import BasePermission

from core.models import Role
from core.permissions import globally_scoped, has_role, permitted_unit_ids

COMPLIANCE_ROLES = [Role.ADMIN, Role.GOVERNANCE_MANAGER, Role.AUDITOR, Role.VIEWER]


class ComplianceAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if has_role(user, *COMPLIANCE_ROLES):
            return True
        from compliance.models import ControlAssessment

        return ControlAssessment.objects.filter(Q(executor=user) | Q(reviewer=user)).exists()


def scoped_programs(user, roles=None) -> QuerySet:
    from compliance.models import ComplianceProgram

    selected_roles = list(roles or COMPLIANCE_ROLES)
    queryset = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    if globally_scoped(user, selected_roles):
        return queryset
    unit_ids = permitted_unit_ids(user, selected_roles)
    return queryset.filter(unit_id__in=unit_ids)


def can_view_program(user, program) -> bool:
    if not user.is_authenticated:
        return False
    if program.unit_id is None:
        return globally_scoped(user, COMPLIANCE_ROLES)
    return has_role(user, *COMPLIANCE_ROLES, unit_id=str(program.unit_id))


def can_manage_program(user, program) -> bool:
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=unit_id)


def can_review_program(user, program) -> bool:
    unit_id = "" if program.unit_id is None else str(program.unit_id)
    return has_role(user, Role.ADMIN, Role.AUDITOR, unit_id=unit_id)


def can_import_catalog(user) -> bool:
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
    if globally_scoped(user, COMPLIANCE_ROLES):
        return queryset
    unit_ids = permitted_unit_ids(user, COMPLIANCE_ROLES)
    return queryset.filter(Q(campaign__program__unit_id__in=unit_ids) | Q(executor=user)).distinct()


def scoped_evidence(user) -> QuerySet:
    from compliance.models import EvidenceArtifact

    queryset = EvidenceArtifact.objects.select_related(
        "program", "assessment__executor", "assessment__reviewer", "uploaded_by"
    )
    programs = scoped_programs(user)
    visible = Q(program__in=programs) | Q(assessment__in=scoped_assessments(user))
    if not globally_scoped(user, COMPLIANCE_ROLES):
        unit_ids = permitted_unit_ids(user, COMPLIANCE_ROLES)
        visible |= Q(
            program__unit__isnull=True,
            program__unit_programs__unit_id__in=unit_ids,
            shared_with_descendants=True,
        )
    return queryset.filter(visible).distinct()


def can_download_evidence(user, evidence) -> bool:
    if evidence.uploaded_by_id == user.pk:
        return True
    if evidence.assessment_id and user.pk in {
        evidence.assessment.executor_id,
        evidence.assessment.reviewer_id,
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
