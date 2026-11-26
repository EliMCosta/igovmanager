from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from rest_framework.permissions import BasePermission

from compliance.lifecycle import archived
from core.holders import held_by_q, holds, unassigned_q
from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    apply_active_unit_scope,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
)
from core.visibility import Visibility, visible_q

COMPLIANCE_CAPABILITY = CapabilityCode.COMPLIANCE_VIEW
COMPLIANCE_ASSURANCE_CAPABILITY = CapabilityCode.COMPLIANCE_ASSURANCE_READ


def active_role_user_ids(holder, *, cache: dict | None = None) -> set[int]:
    """Active user PKs holding ``holder.role`` in ``holder.unit`` (mirrors ``core.holders.holder_users``)."""
    if holder is None or not holder.role_id:
        return set()
    key = (holder.role_id, holder.unit_id)
    if cache is not None and key in cache:
        return cache[key]
    from core.models import RoleAssignment

    ids = set(
        RoleAssignment.objects.filter(
            user__is_active=True,
            role_id=holder.role_id,
            unit_id=holder.unit_id,
            role__active=True,
        ).values_list("user_id", flat=True)
    )
    if cache is not None:
        cache[key] = ids
    return ids


def excluded_assessment_reviewer_ids(executor_id, executor_holder, submitted_by_id, *, cache=None):
    """The current executor(s) and the person who submitted cannot decide the assessment."""
    return active_role_user_ids(executor_holder, cache=cache) | ({executor_id, submitted_by_id} - {None})


def same_or_overlapping_party(
    executor,
    executor_holder,
    reviewer,
    reviewer_holder,
    *,
    role_members_cache: dict | None = None,
    submitted_by_id=None,
) -> bool:
    uid_exec = getattr(executor, "pk", executor)
    uid_rev = getattr(reviewer, "pk", reviewer)
    if uid_exec is None and executor_holder is not None and executor_holder.position_id:
        from core.holders import resolved_user_id

        uid_exec = resolved_user_id(executor_holder)
    if uid_rev is None and reviewer_holder is not None and reviewer_holder.position_id:
        from core.holders import resolved_user_id

        uid_rev = resolved_user_id(reviewer_holder)
    if executor_holder is not None and reviewer_holder is not None:
        if executor_holder.pk is not None and executor_holder.pk == reviewer_holder.pk:
            return True
        if executor_holder.position_id and executor_holder.position_id == reviewer_holder.position_id:
            return True
        if (
            executor_holder.role_id
            and executor_holder.role_id == reviewer_holder.role_id
            and executor_holder.unit_id == reviewer_holder.unit_id
        ):
            return True
    if not uid_rev and not (reviewer_holder and reviewer_holder.role_id):
        return False
    excluded = excluded_assessment_reviewer_ids(
        uid_exec, executor_holder, submitted_by_id, cache=role_members_cache
    )
    if uid_rev in excluded:
        return True
    if reviewer_holder is not None and reviewer_holder.role_id:
        reviewers = active_role_user_ids(reviewer_holder, cache=role_members_cache)
        # Before submission, staffing/readiness checks handle an empty reviewer role separately.
        return (bool(reviewers) or submitted_by_id is not None) and reviewers.issubset(excluded)
    return False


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
        elif has_action_capability(user, _read_capability(user), "read"):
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


def scoped_campaigns(user, grants=None) -> QuerySet:
    """Campaigns the user reads: by their visibility (core.visibility), their team being the people who
    created them or answer for one of their assessments."""
    from compliance.models import AssessmentCampaign, ComplianceFinding, ControlAssessment, FindingAction

    answered = ControlAssessment.objects.filter(
        held_by_q(user, "executor") | held_by_q(user, "reviewer")
    ).values("campaign_id")
    # Who answers for a finding of the campaign, or for one of its actions, reads it too.
    finding_owner = ComplianceFinding.objects.filter(held_by_q(user, "owner")).values(
        "assessment__campaign_id"
    )
    action_owner = FindingAction.objects.filter(held_by_q(user, "owner")).values(
        "finding__assessment__campaign_id"
    )
    visible = visible_q(
        AssessmentCampaign,
        user,
        read=_read_capability(user),
        manage=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        unit_field="program__unit_id",
        assignees=Q(created_by=user) | Q(pk__in=answered) | Q(pk__in=finding_owner) | Q(pk__in=action_owner),
        grants=grants,
    )
    return apply_active_unit_scope(
        AssessmentCampaign.objects.filter(visible).select_related("program"), user, "program__unit_id"
    )


def authorized_campaigns(user, grants=None) -> QuerySet:
    from core.unit_scope import authorization_only

    with authorization_only(user):
        return scoped_campaigns(user, grants)


def hidden_campaigns(user, grants=None) -> QuerySet:
    """Restricted campaigns the user doesn't read: their assessments, findings and evidence stay hidden."""
    from compliance.models import AssessmentCampaign

    return AssessmentCampaign.objects.exclude(visibility=Visibility.UNIT).exclude(
        pk__in=authorized_campaigns(user, grants).values("pk")
    )


def can_view_campaign(user, campaign) -> bool:
    return authorized_campaigns(user).filter(pk=campaign.pk).exists()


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


def role_has_program_executor(holder, program, *, cache=None) -> bool:
    """An active member must be able to open and execute the program in its unit."""
    key = ("executor", holder.role_id, holder.unit_id, program.pk)
    if cache is not None and key in cache:
        return cache[key]
    members = get_user_model().objects.filter(
        is_active=True, pk__in=active_role_user_ids(holder, cache=cache)
    )
    eligible = any(can_execute_program(member, program) for member in members)
    if cache is not None:
        cache[key] = eligible
    return eligible


def can_execute_assessment(user, assessment) -> bool:
    from compliance.models import AssessmentState, CampaignStatus

    return (
        holds(user, assessment, "executor")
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
            holds(user, diligence, "owner")
            and can_coordinate_findings(user, diligence.engagement.program, action=action)
        )
        or can_manage_external_audit(user, diligence.engagement.program, action=action)
    )


def can_create_finding_action(user, finding) -> bool:
    return holds(user, finding, "owner") and can_coordinate_findings(
        user,
        finding.program,
        action="create",
    )


def can_edit_finding(user, finding) -> bool:
    return can_coordinate_findings(user, finding.program, action="update")


def can_handle_finding_action(user, action, *, permission_action: str = "update") -> bool:
    return (holds(user, action, "owner") or holds(user, action.finding, "owner")) and can_coordinate_findings(
        user,
        action.finding.program,
        action=permission_action,
    )


def can_view_catalog_imports(user) -> bool:
    return has_action_capability(user, CapabilityCode.SCF_CATALOG_IMPORT, "read", unit_id="")


def can_manage_catalog_imports(user) -> bool:
    return has_action_capability(user, CapabilityCode.SCF_CATALOG_IMPORT, "import", unit_id="")


def can_read_catalog_translations(user) -> bool:
    return can_access_compliance(user) or has_action_capability(
        user, CapabilityCode.SCF_CATALOG_TRANSLATIONS, "read", unit_id=""
    )


def can_manage_catalog_translations(user) -> bool:
    return has_action_capability(user, CapabilityCode.SCF_CATALOG_TRANSLATIONS, "update", unit_id="")


class CatalogTranslationAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return can_read_catalog_translations(request.user)
        return can_manage_catalog_translations(request.user)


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
        "executor_holder__position__unit",
        "executor_holder__position__career_position",
        "executor_holder__position__function",
        "executor_holder__role",
        "executor_holder__unit",
        "reviewer_holder__position__unit",
        "reviewer_holder__position__career_position",
        "reviewer_holder__position__function",
        "reviewer_holder__role",
        "reviewer_holder__unit",
    )
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, capability=read_capability)
        # A campaign shown outside its unit (core.visibility) brings its assessments along.
        authorized = queryset.filter(
            Q(campaign__program__unit_id__in=unit_ids) | Q(campaign__in=authorized_campaigns(user))
        )
    authorized = authorized.exclude(campaign__in=hidden_campaigns(user))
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
        .exclude(held_by_q(user, "executor"))
        .exclude(submitted_by=user)
        .filter(held_by_q(user, "reviewer") | unassigned_q("reviewer"))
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
        "owner_holder__position__unit",
        "owner_holder__position__career_position",
        "owner_holder__position__function",
        "owner_holder__role",
        "owner_holder__unit",
    )
    read_capability = _read_capability(user)
    if not has_action_capability(user, read_capability, "read"):
        return queryset.none()
    if globally_scoped(user, capability=read_capability):
        authorized = queryset
    else:
        # A campaign shown outside its unit (core.visibility) brings its findings along.
        authorized = queryset.filter(
            Q(program__in=authorized_programs(user, capability=read_capability))
            | Q(assessment__campaign__in=authorized_campaigns(user))
        )
    authorized = authorized.exclude(assessment__campaign__in=hidden_campaigns(user))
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
    hidden = hidden_campaigns(user)
    # Corrective-action evidence has no assessment of its own: it follows its finding's campaign.
    authorized = (
        queryset.filter(visible)
        .exclude(assessment__campaign__in=hidden)
        .exclude(finding_action__finding__assessment__campaign__in=hidden)
        .distinct()
    )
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
