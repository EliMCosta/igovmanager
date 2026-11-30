from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from functools import cache
from typing import Any
from urllib.parse import urlencode

from babel.numbers import get_currency_precision
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F, Max, OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.deletion import ProtectedError
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext, ngettext_lazy, override

from core.issues import Issue
from core.localization import localized_choice_label, localized_date, organization_settings, validate_money
from core.models import BackgroundJob, CapabilityCode, NotificationSeverity, OrganizationUnit
from core.pdf import render_pdf_from_html
from core.permissions import (
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    permitted_unit_ids,
)
from core.review import notify, record_transition, request_subject, settle_requests
from core.telemetry import timed_operation, timed_transaction
from governance.models import (
    Contract,
    GuidingDocumentRevisionState,
    GuidingDocumentVisibility,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanKind,
    ICTPlanOrigin,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorMeasurement,
    InstitutionalObjectiveVersion,
    MeasurementState,
    MonitoringCadence,
    PlanningAction,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningArtifactState,
    PlanningBudgetItem,
    PlanningCapabilityAssessment,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecision,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningFoundationSection,
    PlanningFoundationState,
    PlanningGate,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningIndicatorMeasurement,
    PlanningMaturityAssessment,
    PlanningMilestone,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningMonitoringState,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedDispositionState,
    PlanningNeedScore,
    PlanningNeedState,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPlanSection,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningResourceEnvelope,
    PlanningRisk,
    PlanningScope,
    PlanningSolution,
    PlanningStakeholder,
    PlanningStrategicReference,
    PlanningStrategicTheme,
    PlanningSWOTItem,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningVisibility,
    _add_months,
    planning_period_end,
    revision_lineage_map,
    successor_action_ids,
)
from governance.services import pdca, planning_assurance, planning_tactical
from governance.services.acquisitions import action_snapshot, clone_action_items, clone_need_items
from governance.services.files import inspect_safe_pdf
from governance.services.planning_access import (
    _has_cycle_capability,
    _has_cycle_contributor_capability,
    _has_planning_capability,
    _is_cycle_team_member,
    _planning_action,
    _planning_cycle_link,
    _visible,
    can_view_cycle,
    covered_needs,
    cycle_unit_ids,
    ensure_cycle_manager,
    ensure_need_campaign_collecting,
    ensure_need_contributor,
    visible_indicator_measurements,
)
from governance.services.planning_assurance import DIMENSIONS, assessment_definition, create_tactical_plan
from governance.services.planning_tactical import contract_budget_rows, decorate_snapshot
from governance.services.planning_value import (
    ensure_inventory_entry,
    lock_plan_demands,
    mark_plan_demands,
    plan_solution_choices,
    resource_position,
)
from work.project_services import lock_graph

AUTOMATIC_RANK_REASON = gettext_lazy("Classification calculated automatically.")


@cache
def automatic_rank_reasons() -> frozenset[str]:
    """Consolidation stores the marker in the active language, so recognize it in every language."""
    reasons = set()
    for code, _name in settings.LANGUAGES:
        with override(code):
            reasons.add(str(AUTOMATIC_RANK_REASON))
    return frozenset(reasons)


def _value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _hash(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_value
        ).encode()
    ).hexdigest()


def _json_ready(payload: Any) -> Any:
    return json.loads(json.dumps(payload, ensure_ascii=False, default=_value))


def _user_name(user) -> str:
    return user.get_full_name() or user.get_username()


def _need_disposition_payload(revision, *, public: bool, restricted: bool) -> list[dict]:
    decided = _visible(
        PlanningNeedDisposition.objects.filter(plan_revision=revision).exclude(
            state=PlanningNeedDispositionState.PENDING, need__in=covered_needs(revision)
        ),
        public=public,
        restricted=restricted,
    ).select_related("need")
    rows = [
        {
            "need": item.need.code,
            "state": item.state,
            "reason": item.reason,
            "visibility": item.need.visibility,
        }
        for item in decided
    ]
    # A need an action covers is included even without an explicit decision.
    implicit = _visible(
        PlanningNeed.objects.filter(pk__in=covered_needs(revision), state=PlanningNeedState.ACCEPTED).exclude(
            pk__in=PlanningNeedDisposition.objects.filter(plan_revision=revision)
            .exclude(state=PlanningNeedDispositionState.PENDING)
            .values("need_id")
        ),
        public=public,
        restricted=restricted,
    )
    rows += [
        {
            "need": need.code,
            "state": PlanningNeedDispositionState.INCLUDED,
            "reason": "",
            "visibility": need.visibility,
        }
        for need in implicit
    ]
    return rows


def _narrative(
    value: str,
    visibility: str,
    *,
    public: bool,
    restricted: bool = True,
) -> str | None:
    if public and visibility != PlanningVisibility.PUBLIC:
        return None
    if not public and not restricted and visibility == PlanningVisibility.RESTRICTED:
        return None
    return value


def _content_is_visible(
    visibility: str,
    *,
    public: bool,
    restricted: bool,
) -> bool:
    if public:
        return visibility == PlanningVisibility.PUBLIC
    return restricted or visibility != PlanningVisibility.RESTRICTED


def _redacted_item(*, sort_order: int | None = None) -> dict:
    payload = {
        "redacted": True,
        "marker": gettext("Non-public content omitted."),
    }
    if sort_order is not None:
        payload["sort_order"] = sort_order
    return payload


def _optional(payload: dict, **values) -> dict:
    """Add keys only when filled, so hashes of foundations recorded before them stay valid."""
    payload.update({key: value for key, value in values.items() if value not in (None, "", [])})
    return payload


def _preparation_hash(foundation: PlanningFoundationRevision) -> str:
    payload = deepcopy(preparation_payload(foundation))
    payload.pop("foundation_revision", None)
    for document in payload.get("guiding_documents", []):
        document.pop("semver", None)
    return _hash(payload)


def _diagnosis_hash(foundation: PlanningFoundationRevision) -> str:
    payload = deepcopy(diagnosis_payload(foundation))
    for need in payload["needs"]:
        need.pop("id", None)
        for acquisition in need.get("acquisition_items", []):
            acquisition.pop("id", None)
        if need.get("acquisition_items"):
            need["acquisition_items"].sort(key=lambda item: json.dumps(item, sort_keys=True))
    return _hash(payload)


def _plan_content_hash(revision: ICTPlanRevision, *, legacy: bool = False) -> str:
    """``legacy``: as hashed before links counted by identity and appropriations were hashed, for drafts
    submitted then."""
    payload = deepcopy(plan_payload(revision, live=False))
    if legacy:
        for item in payload.get("budget", []):
            item.pop("appropriation", None)
    payload.pop("renewals", None)
    payload.pop("expenditure_classes", None)
    payload["plan"].pop("revision_id", None)
    payload["plan"].pop("revision", None)
    payload["plan"].pop("semver", None)
    payload["plan"].pop("next_review", None)
    strategic = payload["plan"].get("strategic_plan")
    if strategic:
        strategic.pop("revision", None)
    preparation = payload.get("foundation", {}).get("preparation", {})
    preparation.pop("foundation_revision", None)
    for document in preparation.get("guiding_documents", []):
        document.pop("semver", None)
    for need in payload.get("foundation", {}).get("diagnosis", {}).get("needs", []):
        need.pop("id", None)
        for acquisition in need.get("acquisition_items", []):
            acquisition.pop("id", None)
        if need.get("acquisition_items"):
            need["acquisition_items"].sort(key=lambda item: json.dumps(item, sort_keys=True))
    if not legacy:
        _hash_by_identity(payload, revision)
    for action in payload.get("actions", []):
        action.pop("id", None)
        acquisition_items = action.get("acquisition_items", [])
        if not acquisition_items:
            action.pop("acquisition_items", None)
        else:
            for acquisition in acquisition_items:
                acquisition.pop("id", None)
            acquisition_items.sort(key=lambda item: json.dumps(item, sort_keys=True))
    # Database precision is wider now, but a BRL plan must retain the same
    # approval hash for 10.00 and 10.0000. Only normalize the copied money
    # values; stored snapshots and nonmonetary indicator precision stay intact.
    for collection, field in (("actions", "estimated_cost"), ("budget", "planned_amount")):
        for item in payload.get(collection, []):
            if field in item and item[field] is not None:
                amount = Decimal(str(item[field]))
                validate_money(amount)
                precision = get_currency_precision(organization_settings().currency)
                item[field] = amount.quantize(Decimal(1).scaleb(-precision))
    return _hash(payload)


ACTION_LINKS = ("services", "products", "applications", "configuration_items", "processes", "contracts")


def _hash_by_identity(payload, revision):
    """Hash what a copy keeps by its identity, as the revision comparison reads it, and set aside the rows a
    copy renews: solutions and their options count by code and content."""
    actions = PlanningAction.objects.filter(plan_revision=revision).prefetch_related(*ACTION_LINKS)
    links = {str(action.pk): action for action in actions}
    for row in payload.get("actions", []):
        row.pop("solution_id", None)
        action = links.get(row.get("id"))
        if action is not None and "owner" in row:
            # Full names repeat: the owner counts as the user, as the comparison reads it.
            row["owner"] = str(action.owner_id or "")
        for name in ACTION_LINKS:
            # Names and contract numbers repeat: the records themselves, which a copy shares.
            if action is not None and name in row:
                row[name] = sorted(str(record.pk) for record in getattr(action, name).all())
    # The position shows net capacity; both of its inputs are content.
    capacity = sorted(
        [str(unit_id), year, budget, available, operating]
        for unit_id, year, budget, available, operating in PlanningResourceEnvelope.objects.filter(
            plan_revision=revision
        ).values_list(
            "unit_id", "fiscal_year", "available_budget", "available_person_days", "operating_person_days"
        )
    )
    _optional(payload, capacity=capacity)
    assessments = payload.get("assurance", {}).get("assessments", [])
    if assessments:
        codes = {
            str(pk): code
            for pk, code in PlanningSolution.objects.filter(plan_revision=revision).values_list("pk", "code")
        }
        for assessment in assessments:
            assessment["solution"] = codes.get(assessment["solution"], assessment["solution"])
            evidence = assessment.get("evidence") or {}
            (evidence.get("solution") or {}).pop("option_id", None)
            # Alternatives and needs are listed by the row ids a copy renews.
            for key in ("alternatives", "needs"):
                if evidence.get(key):
                    for item in evidence[key]:
                        item.pop("id", None)
                    evidence[key].sort(key=lambda item: json.dumps(item, sort_keys=True, default=str))
        assessments.sort(key=lambda item: json.dumps(item, sort_keys=True, default=str))
    for choice in payload.get("solution_choices", []):
        choice.pop("id", None)
        (choice.get("choice") or {}).pop("option_id", None)


def overdue_monitoring_periods(today=None):
    """Follow-up reports of the plans in force still open or returned after their deadline."""
    return PlanningMonitoringPeriod.objects.filter(
        plan_revision__state=ICTPlanRevisionState.APPROVED,
        state__in=[PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED],
        due_date__lt=today or timezone.localdate(),
    )


def planning_cycles_in_attention(queryset, *, today=None):
    """Use the same review criteria in the cycle list and executive dashboard."""
    horizon = (today or timezone.localdate()) + timedelta(days=30)
    return queryset.filter(
        Q(
            foundation_revisions__state__in=[
                PlanningFoundationState.PREPARATION_REVIEW,
                PlanningFoundationState.PREPARATION_RETURNED,
                PlanningFoundationState.INVENTORY_REVIEW,
                PlanningFoundationState.INVENTORY_RETURNED,
            ]
        )
        | Q(
            plans__revisions__state__in=[
                ICTPlanRevisionState.APPRAISAL,
                ICTPlanRevisionState.REVIEW,
                ICTPlanRevisionState.RETURNED,
            ]
        )
        | Q(plans__current_revision__next_review__lte=horizon)
        | Q(pk__in=overdue_monitoring_periods(today).values("plan_revision__plan__cycle_id"))
    ).distinct()


def reusable_indicator_measurements(queryset, commitment):
    """Apply the same source visibility rules as an explicit monitoring measurement link."""
    visibility = [PlanningVisibility.PUBLIC]
    if commitment.visibility in {PlanningVisibility.INTERNAL, PlanningVisibility.RESTRICTED}:
        visibility.append(PlanningVisibility.INTERNAL)
    if commitment.visibility == PlanningVisibility.RESTRICTED:
        visibility.append(PlanningVisibility.RESTRICTED)
    return queryset.filter(
        Q(source_monitoring_period__isnull=True)
        | (
            Q(
                source_monitoring_period__state=PlanningMonitoringState.APPROVED,
                planning_links__period_id=F("source_monitoring_period_id"),
            )
            & (
                Q(planning_links__commitment__visibility=PlanningVisibility.PUBLIC)
                | Q(
                    source_monitoring_period__plan_revision__plan__cycle_id=commitment.plan_revision.plan.cycle_id,
                    planning_links__commitment__visibility__in=visibility,
                )
            )
        )
    ).distinct()


def _has_requested_cycle_scope(
    user,
    scope: str,
    unit_ids: set[str],
    *,
    action: str = "update",
) -> bool:
    if not user.is_authenticated:
        return False
    if scope == PlanningScope.INSTITUTIONAL:
        return _has_planning_capability(
            user,
            CapabilityCode.PLANNING_MANAGE,
            unit_id="",
            action=action,
        )
    return bool(unit_ids) and all(
        _has_planning_capability(
            user,
            CapabilityCode.PLANNING_MANAGE,
            unit_id=unit_id,
            action=action,
        )
        for unit_id in unit_ids
    )


def ensure_cycle_update_scope(
    actor,
    cycle: PlanningCycle,
    *,
    requested_scope: str,
    requested_units,
    requested_owner,
) -> None:
    """Authorize both the persisted cycle and its complete requested scope."""
    ensure_cycle_manager(actor, cycle)
    unit_ids = {str(unit.pk) for unit in requested_units}
    if requested_scope == PlanningScope.SELECTED_UNITS and not unit_ids:
        raise ValidationError(gettext("Select at least one unit for the cycle."))
    if requested_scope == PlanningScope.INSTITUTIONAL and unit_ids:
        raise ValidationError(gettext("An organizational cycle should not limit units."))
    if not _has_requested_cycle_scope(actor, requested_scope, unit_ids, action="update"):
        raise PermissionDenied(gettext("You can't move planning to this scope."))
    if not requested_owner.is_active or not _has_requested_cycle_scope(
        requested_owner, requested_scope, unit_ids
    ):
        raise ValidationError(
            {"owner": gettext("The responsible person must have planning permission throughout the scope.")}
        )


def ensure_cycle_monitor(user, cycle: PlanningCycle, *, action: str = "update") -> None:
    if not _has_cycle_capability(
        user,
        cycle,
        CapabilityCode.PLANNING_MONITOR,
        action=action,
    ):
        raise PermissionDenied(gettext("You cannot consolidate the monitoring of this plan."))
    if user.pk != cycle.owner_id and not _is_cycle_team_member(user, cycle):
        raise PermissionDenied(gettext("You're not part of the team of this cycle."))


def ensure_monitor_contributor(
    user,
    cycle: PlanningCycle,
    *,
    owner_id=None,
    action: str = "update",
) -> None:
    can_monitor = _has_cycle_capability(
        user,
        cycle,
        CapabilityCode.PLANNING_MONITOR,
        action=action,
    )
    can_contribute = bool(
        user.pk == owner_id and _has_cycle_contributor_capability(user, cycle, action=action)
    )
    if not can_monitor and not can_contribute:
        raise PermissionDenied(gettext("You cannot update the follow-up in this scope."))
    if user.pk != owner_id and user.pk != cycle.owner_id and not _is_cycle_team_member(user, cycle):
        raise PermissionDenied(gettext("Only the person responsible or the formal team can update the item."))


def can_update_monitoring_item(user, cycle: PlanningCycle, *, owner_id=None, action="update") -> bool:
    try:
        ensure_monitor_contributor(user, cycle, owner_id=owner_id, action=action)
    except PermissionDenied:
        return False
    return True


def need_contributor_units(user, campaign: PlanningNeedCampaign):
    units = OrganizationUnit.objects.filter(active=True)
    if not user.is_authenticated:
        return units.none()
    cycle = campaign.foundation.cycle
    if cycle.scope == PlanningScope.SELECTED_UNITS:
        units = units.filter(pk__in=cycle.covered_units.values("pk"))
    memberships = cycle.team_memberships.filter(
        user=user,
        active=True,
        role__in={PlanningTeamRole.COORDINATOR, PlanningTeamRole.COLLABORATOR},
    )
    if not memberships.filter(unit__isnull=True).exists():
        units = units.filter(pk__in=memberships.filter(unit__isnull=False).values("unit_id"))
    if _has_planning_capability(user, CapabilityCode.PLANNING_CONTRIBUTE, unit_id=""):
        return units
    return units.filter(
        pk__in=permitted_unit_ids(
            user,
            action_capability_candidates(
                CapabilityCode.PLANNING_CONTRIBUTE, _planning_action(CapabilityCode.PLANNING_CONTRIBUTE)
            ),
        )
    )


def ensure_need_alignment_editor(user, need):
    cycle = need.campaign.foundation.cycle
    if need.state == PlanningNeedState.SUBMITTED:
        ensure_cycle_manager(user, cycle)
        if need.campaign.state not in {PlanningNeedCampaignState.OPEN, PlanningNeedCampaignState.CLOSED}:
            raise ValidationError(gettext("The campaign does not allow complementing alignment."))
    else:
        ensure_need_contributor(user, need.campaign, need.unit)
        if need.requester_id != user.pk or need.state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise PermissionDenied(gettext("The alignment is not editable for you."))
        ensure_need_campaign_collecting(need.campaign, need=need)
    if need.visibility == PlanningVisibility.RESTRICTED and not can_view_cycle(user, cycle, restricted=True):
        raise PermissionDenied(gettext("The need is restricted."))


def _validate_cycle_scope(cycle: PlanningCycle) -> None:
    selected = cycle.covered_units.filter(active=True).count()
    if cycle.scope == PlanningScope.SELECTED_UNITS and not selected:
        raise ValidationError(gettext("Select at least one active unit for the cycle."))
    if cycle.scope == PlanningScope.INSTITUTIONAL and cycle.covered_units.exists():
        raise ValidationError(gettext("An organizational cycle should not limit units."))


def _validate_decision_recorder(recorder, actor, cycle: PlanningCycle, body) -> None:
    if recorder is None or not recorder.is_active:
        raise ValidationError(gettext("Select an active decision recorder."))
    if recorder.pk == actor.pk:
        raise ValidationError(gettext("The decision recorder must differ from the submitter."))
    if cycle.external_decisions:
        if not _has_cycle_capability(recorder, cycle, CapabilityCode.PLANNING_MANAGE):
            raise ValidationError(
                gettext(
                    "The external decision recorder must have planning management permission in this scope."
                )
            )
        return
    if not _has_cycle_capability(recorder, cycle, CapabilityCode.PLANNING_APPROVE):
        raise ValidationError(gettext("The decision recorder lacks approval permission in this scope."))
    if recorder.pk != body.chair_id and not body.members.filter(pk=recorder.pk).exists():
        raise ValidationError(gettext("The decision recorder must belong to the selected governance body."))


@transaction.atomic
def initialize_cycle(cycle: PlanningCycle, actor) -> PlanningCycle:
    cycle = PlanningCycle.objects.select_for_update(of=("self",)).get(pk=cycle.pk)
    if cycle.created_by_id != actor.pk:
        raise PermissionDenied
    _validate_cycle_scope(cycle)
    # Its creator runs the cycle next: a create-only grant (planning contribution) would leave
    # a cycle its author cannot edit, as for procurements.
    if not all(
        _has_cycle_capability(actor, cycle, CapabilityCode.PLANNING_MANAGE, action=action)
        for action in ("create", "update")
    ):
        # A form error keeps what was typed; the scope is chosen in that same form.
        raise ValidationError(gettext("Creation requires planning permission throughout the scope."))
    if not _has_cycle_capability(
        cycle.owner,
        cycle,
        CapabilityCode.PLANNING_MANAGE,
        action="update",
    ):
        raise ValidationError(
            {"owner": gettext("The responsible person must have planning permission throughout the scope.")}
        )
    PlanningTeamMember.objects.get_or_create(
        cycle=cycle,
        user=cycle.owner,
        defaults={"role": PlanningTeamRole.COORDINATOR, "active": True},
    )
    _initialize_cycle_plans(cycle)
    record_transition(cycle, actor, "PLANNING_CYCLE_INITIALIZE")
    return cycle


def _initialize_cycle_plans(cycle: PlanningCycle) -> None:
    if cycle.mode == PlanningMode.SEPARATE:
        allowed = {ICTPlanKind.STRATEGIC, ICTPlanKind.TACTICAL}
        expected = [(ICTPlanKind.STRATEGIC, "STRAT", None, f"{cycle.title} — {ICTPlanKind.STRATEGIC.label}")]
        # One tactical plan per covered unit; organization-wide cycles add them per unit later.
        if cycle.scope == PlanningScope.SELECTED_UNITS:
            expected += [
                (
                    ICTPlanKind.TACTICAL,
                    f"TACT-{unit.code}",
                    unit,
                    f"{cycle.title} — {ICTPlanKind.TACTICAL.label} — {unit.name}",
                )
                for unit in cycle.covered_units.filter(active=True)
            ]
    else:
        allowed = {ICTPlanKind.CONSOLIDATED}
        expected = [(ICTPlanKind.CONSOLIDATED, "STRAT-TACT", None, cycle.title)]
    for kind, suffix, unit, title in expected:
        if not ICTPlan.objects.filter(cycle=cycle, kind=kind, unit=unit).exists():
            ICTPlan.objects.create(
                cycle=cycle,
                kind=kind,
                unit=unit,
                code=f"{cycle.code}-{suffix}"[:60],
                title=title[:255],
                # The cycle's final-draft body approves its plans unless one is configured otherwise.
                approval_body_id=cycle.final_body_id,
            )
    if ICTPlan.objects.filter(cycle=cycle).exclude(kind__in=allowed).exists():
        raise ValidationError(gettext("The cycle has types of plan incompatible with the modality."))


def lock_cycle_for_edit(pk) -> PlanningCycle:
    """The cycle row of an edit, after the canonical locks: the edit can save its plans (I1)."""
    from governance.services import architecture

    architecture.lock()
    lock_graph()
    return PlanningCycle.objects.select_for_update(of=("self",)).get(pk=pk)


def apply_cycle_edit(cycle: PlanningCycle, previous: PlanningCycle) -> None:
    """What a saved cycle edit changes beyond the cycle row, from the screen and the API alike."""
    for plan in cycle.plans.filter(approval_body_customized=False):
        follow_cycle_final_body(plan)
    # Only the cycle owner holds the coordination tasks: a new owner takes them once the save commits.
    if cycle.owner_id != previous.owner_id:
        member = PlanningTeamMember.objects.filter(cycle=cycle, user=cycle.owner).first()
        if member is None:
            member = PlanningTeamMember(
                cycle=cycle, user=cycle.owner, role=PlanningTeamRole.COORDINATOR, active=True
            )
            member.full_clean()
            super(PlanningTeamMember, member).save()
        elif member.role != PlanningTeamRole.COORDINATOR or not member.active:
            member.role = PlanningTeamRole.COORDINATOR
            member.active = True
            member.full_clean()
            PlanningTeamMember.objects.filter(pk=member.pk).update(
                role=PlanningTeamRole.COORDINATOR, active=True, updated_at=timezone.now()
            )
        from work.reconciliation import reconcile_after_commit

        reconcile_after_commit({previous.owner_id, cycle.owner_id})


def follow_cycle_final_body(plan: ICTPlan) -> None:
    """A plan approves with its cycle's final-draft body unless its authority page chose another one.

    While a revision is in deliberation the plan keeps the body the draft was submitted to; it catches
    up when the cycle is edited again, when that deliberation closes or when the next draft is submitted.
    """
    if (
        plan.approval_body_customized
        or plan.approval_body_id == plan.cycle.final_body_id
        or plan.revisions.filter(
            state__in=[ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW]
        ).exists()
    ):
        return
    plan.approval_body = plan.cycle.final_body
    plan.save(update_fields=["approval_body", "updated_at"])


CYCLE_BODY_FIELDS = ("preparation_body", "inventory_body", "appraisal_body", "final_body")


def unstaffed_cycle_bodies(cycle: PlanningCycle, names=CYCLE_BODY_FIELDS) -> dict:
    """The cycle's bodies in which no one could record their stage's decision, by field (R3-PLAN-02)."""
    staffed = staffed_bodies(cycle, {getattr(cycle, name) for name in names} - {None})
    return {
        name: gettext("No one in %(body)s can record this decision.") % {"body": body}
        for name in names
        if (body := getattr(cycle, name)) is not None and body not in staffed
    }


def staffed_bodies(cycle, bodies) -> list:
    """The bodies in which someone other than the cycle owner could record a decision (R4-PLAN-01).

    ``cycle`` may be a stand-in for an unsaved one: recorders() reads only its owner, scope, covered
    units and external flag.
    """
    from governance.services.planning_workspace import recorders

    # External acts are recorded by planning managers, whatever the body.
    return [body for body in bodies if cycle.external_decisions or recorders(cycle.owner, cycle, body)]


def staffed_bodies_message(cycle, bodies) -> str:
    """Why a body was refused and which ones would do, said once for every refused field."""
    names = ", ".join(str(body) for body in staffed_bodies(cycle, bodies))
    if not names:
        return gettext(
            "A decision needs an active member or chair with approval permission in the cycle's units, "
            "other than the coordinator, and no body has one: ask the access administrators to update a "
            "body's members."
        )
    return gettext(
        "A decision needs an active member or chair with approval permission in the cycle's units, other "
        "than the coordinator. Bodies with an eligible recorder: %(bodies)s."
    ) % {"bodies": names}


def final_stage_recorder(revision: ICTPlanRevision, submitter, appraisal_recorder):
    """Who records a plan's final approval once the committee appraised it, or None if no one can.

    The appraisal's recorder when the same body takes both decisions or the acts are external;
    otherwise the final body's chair, or else one of its eligible members.
    """
    from governance.services.planning_workspace import recorders

    plan, cycle = revision.plan, revision.plan.cycle
    if cycle.external_decisions or plan.approval_body_id == cycle.appraisal_body_id:
        return appraisal_recorder
    if not plan.approval_body_id:
        return None
    eligible = recorders(submitter, cycle, plan.approval_body)
    return next((p for p in eligible if p.pk == plan.approval_body.chair_id), next(iter(eligible), None))


def final_body_message(plan: ICTPlan) -> str:
    return gettext(
        "No one in %(body)s can record the plan's final approval: it needs an active member or chair with "
        "approval permission in the cycle's units, other than the submitter. Change the final approving "
        "authority or the body's members."
    ) % {"body": plan.approval_body}


@transaction.atomic
def configure_plan_organization(cycle: PlanningCycle, actor, mode: str) -> PlanningCycle:
    cycle = PlanningCycle.objects.select_for_update(of=("self",)).get(pk=cycle.pk)
    ensure_cycle_manager(actor, cycle, action="update")
    if mode not in PlanningMode.values:
        raise ValidationError(gettext("Select a valid plan organization."))
    if mode == cycle.mode:
        return cycle
    plans = cycle.plans.select_for_update(of=("self",))
    list(plans)
    if plans.filter(revisions__isnull=False).exists():
        raise ValidationError(
            gettext("Plan organization cannot change after revisions or portfolio links exist.")
        )
    previous_mode = cycle.mode
    try:
        plans.delete()
    except ProtectedError as exc:
        raise ValidationError(
            gettext("Plan organization cannot change after revisions or portfolio links exist.")
        ) from exc
    cycle.mode = mode
    cycle.save(update_fields=["mode", "updated_at"])
    _initialize_cycle_plans(cycle)
    record_transition(
        cycle,
        actor,
        "PLANNING_PLAN_ORGANIZATION_CHANGE",
        metadata={
            "previous_mode": previous_mode,
            "mode": mode,
        },
    )
    return cycle


def guiding_documents_payload(
    foundation: PlanningFoundationRevision,
    *,
    public: bool = False,
    restricted: bool = True,
) -> list[dict]:
    sources = (
        PlanningGuidingDocument.objects.filter(foundation=foundation)
        .select_related("document_revision__document")
        .order_by("sort_order", "document_revision__document__code")
    )
    payload = []
    for source in sources:
        revision = source.document_revision
        document = revision.document
        source_is_visible = _content_is_visible(
            source.visibility,
            public=public,
            restricted=restricted,
        ) and (not public or document.visibility == GuidingDocumentVisibility.PUBLISHABLE)
        if not source_is_visible:
            payload.append(_redacted_item(sort_order=source.sort_order))
            continue
        objectives = []
        for item in revision.institutional_objective_versions.select_related("objective").order_by(
            "sort_order", "objective__code"
        ):
            if _content_is_visible(
                item.visibility,
                public=public,
                restricted=restricted,
            ):
                objectives.append(
                    {
                        "id": str(item.pk),
                        "identity_id": str(item.objective_id),
                        "code": item.objective.code,
                        "title": item.title,
                        "description": item.description,
                        "expected_outcome": item.expected_outcome,
                        "sort_order": item.sort_order,
                        "visibility": item.visibility,
                    }
                )
            else:
                objectives.append(_redacted_item(sort_order=item.sort_order))
        payload.append(
            {
                "document_id": str(document.pk),
                "revision_id": str(revision.pk),
                "code": document.code,
                "kind": document.kind,
                "title": revision.title,
                "revision": revision.revision,
                "semver": revision.semver,
                "reference": revision.reference,
                "effective_from": revision.effective_from,
                "effective_to": revision.effective_to,
                "content_hash": revision.content_hash,
                "visibility": source.visibility,
                "sort_order": source.sort_order,
                "institutional_objectives": objectives,
            }
        )
    return payload


def preparation_payload(
    foundation: PlanningFoundationRevision,
    *,
    public: bool = False,
    restricted: bool = True,
) -> dict:
    cycle = foundation.cycle
    references = _visible(
        PlanningReferenceDocument.objects.filter(foundation=foundation).order_by("sort_order", "code"),
        public=public,
        restricted=restricted,
    )
    principles = _visible(
        PlanningPrinciple.objects.filter(foundation=foundation).order_by("sort_order", "code"),
        public=public,
        restricted=restricted,
    )
    sections = _visible(
        PlanningFoundationSection.objects.filter(foundation=foundation, phase="PREPARATION").order_by(
            "sort_order", "title"
        ),
        public=public,
        restricted=restricted,
    )
    stakeholders = _visible(
        PlanningStakeholder.objects.filter(foundation=foundation).order_by("sort_order", "name"),
        public=public,
        restricted=restricted,
    )
    all_team = (
        cycle.team_memberships.filter(active=True)
        .select_related("user", "unit")
        .order_by("role", "user__username")
    )
    team = list(_visible(all_team, public=public, restricted=restricted))
    payload = {
        "cycle": {
            "id": str(cycle.pk),
            "code": cycle.code,
            "title": cycle.title,
            "mode": cycle.mode,
            "scope": cycle.scope,
            "units": list(cycle.covered_units.order_by("code").values("code", "name")),
            "template": cycle.template.code,
        },
        "foundation_revision": foundation.revision,
        "methodology": _narrative(
            foundation.methodology,
            foundation.preparation_visibility,
            public=public,
            restricted=restricted,
        ),
        "organizational_strategies": _narrative(
            foundation.organizational_strategies,
            foundation.preparation_visibility,
            public=public,
            restricted=restricted,
        ),
        "work_plan": _narrative(
            foundation.work_plan,
            foundation.preparation_visibility,
            public=public,
            restricted=restricted,
        ),
        "content_omitted": bool(
            (public and foundation.preparation_visibility != PlanningVisibility.PUBLIC)
            or (
                not public
                and not restricted
                and foundation.preparation_visibility == PlanningVisibility.RESTRICTED
            )
        ),
        "work_start": foundation.work_start,
        "work_end": foundation.work_end,
        "team": [
            {
                "user_id": member.user_id,
                "name": _user_name(member.user),
                "role": member.role,
                "unit": member.unit.code if member.unit_id else "",
            }
            for member in team
        ],
        "team_omitted": all_team.count() != len(team),
        "references": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "url": item.url,
                "visibility": item.visibility,
            }
            for item in references
        ],
        "guiding_documents": guiding_documents_payload(
            foundation,
            public=public,
            restricted=restricted,
        ),
        "principles": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "source": item.source,
                "visibility": item.visibility,
            }
            for item in principles
        ],
        "sections": [
            {"title": item.title, "body": item.body, "visibility": item.visibility} for item in sections
        ],
    }
    narrative = {
        name: _narrative(
            getattr(foundation, name), foundation.preparation_visibility, public=public, restricted=restricted
        )
        for name in ("ict_mission", "ict_vision", "value_chain")
    }
    return _optional(
        payload,
        **narrative,
        stakeholders=[
            {
                "name": item.name,
                "category": item.category,
                "influence": item.influence,
                "interest": item.interest,
                "expectations": item.expectations,
                "engagement": item.engagement,
                "visibility": item.visibility,
            }
            for item in stakeholders
        ],
    )


def _need_alignments_payload(
    need: PlanningNeed,
    *,
    public: bool,
    restricted: bool,
) -> list[dict]:
    payload = []
    alignments = need.institutional_alignments.select_related(
        "institutional_objective_version__objective",
        "institutional_objective_version__document_revision__document",
    ).order_by("institutional_objective_version__sort_order")
    for alignment in alignments:
        objective = alignment.institutional_objective_version
        source = PlanningGuidingDocument.objects.filter(
            foundation=need.campaign.foundation,
            document_revision=objective.document_revision,
        ).first()
        visible = (
            source is not None
            and _content_is_visible(
                source.visibility,
                public=public,
                restricted=restricted,
            )
            and _content_is_visible(
                alignment.visibility,
                public=public,
                restricted=restricted,
            )
            and _content_is_visible(
                objective.visibility,
                public=public,
                restricted=restricted,
            )
            and (
                not public
                or objective.document_revision.document.visibility == GuidingDocumentVisibility.PUBLISHABLE
            )
        )
        if not visible:
            payload.append(_redacted_item(sort_order=objective.sort_order))
            continue
        payload.append(
            {
                "institutional_objective_version_id": str(objective.pk),
                "code": objective.objective.code,
                "title": objective.title,
                "document": objective.document_revision.document.code,
                "document_revision": objective.document_revision.revision,
                "rationale": alignment.rationale,
                "visibility": alignment.visibility,
            }
        )
    return payload


def diagnosis_payload(
    foundation: PlanningFoundationRevision,
    *,
    public: bool = False,
    restricted: bool = True,
) -> dict:
    campaign = getattr(foundation, "need_campaign", None)
    swot = _visible(
        PlanningSWOTItem.objects.filter(foundation=foundation).order_by("kind", "sort_order"),
        public=public,
        restricted=restricted,
    )
    sections = _visible(
        PlanningFoundationSection.objects.filter(foundation=foundation, phase="DIAGNOSIS").order_by(
            "sort_order", "title"
        ),
        public=public,
        restricted=restricted,
    )
    maturity = _visible(
        PlanningMaturityAssessment.objects.filter(foundation=foundation)
        .select_related("compliance_program")
        .order_by("sort_order", "dimension"),
        public=public,
        restricted=restricted,
    )
    capabilities = _visible(
        PlanningCapabilityAssessment.objects.filter(foundation=foundation)
        .select_related("business_capability")
        .prefetch_related(
            *(
                Prefetch(
                    field,
                    queryset=PlanningCapabilityAssessment._meta.get_field(field)
                    .related_model.objects.order_by(order)
                    .only("pk", order),
                )
                for field, order in (
                    ("services", "name"),
                    ("value_streams", "title"),
                    ("products", "name"),
                    ("applications", "name"),
                    ("configuration_items", "name"),
                    ("governance_risks", "code"),
                )
            )
        )
        .order_by("sort_order", "title"),
        public=public,
        restricted=restricted,
    )

    needs = PlanningNeed.objects.none()
    if campaign:
        needs = (
            PlanningNeed.objects.filter(campaign=campaign, state=PlanningNeedState.ACCEPTED)
            .select_related("unit", "requester")
            .prefetch_related(
                "institutional_alignments__institutional_objective_version__objective",
                ("institutional_alignments__institutional_objective_version__document_revision__document"),
            )
        )
        if public:
            needs = needs.filter(visibility=PlanningVisibility.PUBLIC)
        elif not restricted:
            needs = needs.exclude(visibility=PlanningVisibility.RESTRICTED)
    all_criteria = PlanningPriorityCriterion.objects.filter(foundation=foundation).order_by(
        "sort_order", "code"
    )
    criteria = list(_visible(all_criteria, public=public, restricted=restricted))
    ranked = ranked_needs(needs)
    payload = {
        "previous_plan_results": _narrative(
            foundation.previous_plan_results,
            foundation.diagnosis_visibility,
            public=public,
            restricted=restricted,
        ),
        "ict_organization": _narrative(
            foundation.ict_organization,
            foundation.diagnosis_visibility,
            public=public,
            restricted=restricted,
        ),
        "execution_capacity": _narrative(
            foundation.execution_capacity,
            foundation.diagnosis_visibility,
            public=public,
            restricted=restricted,
        ),
        "content_omitted": bool(
            (public and foundation.diagnosis_visibility != PlanningVisibility.PUBLIC)
            or (
                not public
                and not restricted
                and foundation.diagnosis_visibility == PlanningVisibility.RESTRICTED
            )
        ),
        "swot": [
            {"kind": item.kind, "description": item.description, "visibility": item.visibility}
            for item in swot
        ],
        "criteria": [
            {
                "code": item.code,
                "name": item.name,
                "description": item.description,
                "weight": item.weight,
                "visibility": item.visibility,
            }
            for item in criteria
        ],
        "criteria_omitted": all_criteria.count() != len(criteria),
        "needs": [
            {
                "id": str(item.pk),
                "code": item.code,
                "unit": item.unit.code,
                "category": item.category,
                "title": item.title,
                "description": item.description,
                "justification": item.justification,
                "expected_outcome": item.expected_outcome,
                "alignment_rationale": item.alignment_rationale,
                "inventory_id": str(item.inventory_item_id or ""),
                "solution": item.solution_snapshot,
                **({"acquisition_items": action_snapshot(item)} if item.acquisition_items.exists() else {}),
                "institutional_alignments": _need_alignments_payload(
                    item,
                    public=public,
                    restricted=restricted,
                ),
                "score": item.weighted_score,
                "rank": item.manual_rank,
                "visibility": item.visibility,
                "services": list(item.services.order_by("name").values_list("name", flat=True)),
                **(
                    {
                        field: list(getattr(item, field).order_by("name").values_list("name", flat=True))
                        for field in ("products", "applications", "configuration_items")
                    }
                    if not public
                    else {}
                ),
                "processes": list(item.processes.order_by("code").values_list("code", flat=True)),
                "contracts": list(item.contracts.order_by("number", "year").values_list("number", flat=True)),
            }
            for item in ranked
        ],
        "sections": [
            {"title": item.title, "body": item.body, "visibility": item.visibility} for item in sections
        ],
    }
    return _optional(
        payload,
        maturity=[
            {
                "dimension": item.dimension,
                "framework": item.framework,
                "compliance_program": item.compliance_program.code if item.compliance_program_id else "",
                "current_level": _value(item.current_level),
                "target_level": _value(item.target_level),
                "assessed_on": _value(item.assessed_on),
                "evidence": item.evidence,
                "visibility": item.visibility,
            }
            for item in maturity
        ],
        capabilities=[
            {
                "title": item.title,
                "category": item.category,
                "business_capability": item.business_capability.code if item.business_capability_id else "",
                "condition": item.condition,
                "assessment": item.assessment,
                "constraints": item.constraints,
                "visibility": item.visibility,
                "services": [row.name for row in item.services.all()],
                "value_streams": [row.title for row in item.value_streams.all()],
                **(
                    {
                        field: [row.name for row in getattr(item, field).all()]
                        for field in ("products", "applications", "configuration_items")
                    }
                    | {"risks": [row.code for row in item.governance_risks.all()]}
                    if not public
                    else {}
                ),
            }
            for item in capabilities
        ],
    )


def foundation_snapshot(
    foundation: PlanningFoundationRevision,
    *,
    public: bool = False,
    restricted: bool = True,
) -> dict:
    return {
        "preparation": preparation_payload(
            foundation,
            public=public,
            restricted=restricted,
        ),
        "diagnosis": diagnosis_payload(
            foundation,
            public=public,
            restricted=restricted,
        ),
    }


def _ict_alignments_payload(
    objective: ICTStrategicObjectiveVersion,
    foundation: PlanningFoundationRevision | None,
    *,
    public: bool,
    restricted: bool,
) -> list[dict]:
    payload = []
    alignments = objective.institutional_alignments.select_related(
        "institutional_objective_version__objective",
        "institutional_objective_version__document_revision__document",
    ).order_by("sort_order", "institutional_objective_version__sort_order")
    for alignment in alignments:
        institutional = alignment.institutional_objective_version
        source = (
            PlanningGuidingDocument.objects.filter(
                foundation=foundation,
                document_revision=institutional.document_revision,
            ).first()
            if foundation
            else None
        )
        visible = (
            source is not None
            and _content_is_visible(
                source.visibility,
                public=public,
                restricted=restricted,
            )
            and _content_is_visible(
                alignment.visibility,
                public=public,
                restricted=restricted,
            )
            and _content_is_visible(
                institutional.visibility,
                public=public,
                restricted=restricted,
            )
            and (
                not public
                or institutional.document_revision.document.visibility
                == GuidingDocumentVisibility.PUBLISHABLE
            )
        )
        if not visible:
            payload.append(_redacted_item(sort_order=alignment.sort_order))
            continue
        payload.append(
            {
                "institutional_objective_version_id": str(institutional.pk),
                "institutional_objective": institutional.objective.code,
                "institutional_objective_title": institutional.title,
                "document": institutional.document_revision.document.code,
                "document_revision": institutional.document_revision.revision,
                "contribution": alignment.contribution,
                "visibility": alignment.visibility,
                "sort_order": alignment.sort_order,
            }
        )
    return payload


def plan_payload(
    revision: ICTPlanRevision,
    *,
    public: bool = False,
    restricted: bool = True,
    live: bool = True,
) -> dict:
    from governance.acquisition_models import AcquisitionItem
    from governance.services.action_alignment import alignment_payload

    if revision.state in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW} and revision.snapshot:
        if _hash(revision.snapshot) != revision.snapshot_sha256:
            raise ValidationError(gettext("The submitted contents of the plan failed to check integrity."))
        return deepcopy(revision.snapshot["public" if public else "restricted" if restricted else "internal"])
    themes = _visible(
        PlanningStrategicTheme.objects.filter(plan_revision=revision),
        public=public,
        restricted=restricted,
    )
    objective_revision = (
        revision.strategic_plan_revision if revision.plan.kind == ICTPlanKind.TACTICAL else revision
    )
    objectives = list(
        _visible(
            ICTStrategicObjectiveVersion.objects.filter(plan_revision=objective_revision)
            .select_related("objective__unit", "theme", "owner")
            .prefetch_related(
                "services",
                "processes",
                "institutional_alignments__institutional_objective_version__objective",
                ("institutional_alignments__institutional_objective_version__document_revision__document"),
            ),
            public=public,
            restricted=restricted,
        )
    )
    objective_alignments = {
        item.pk: _ict_alignments_payload(
            item,
            revision.foundation,
            public=public,
            restricted=restricted,
        )
        for item in objectives
    }
    indicators = _visible(
        applicable_indicator_commitments(revision).select_related(
            "objective__objective",
            "tactical_objective",
            "operational_objective",
            "indicator__owner",
            "indicator__unit_of_measure",
        ),
        public=public,
        restricted=restricted,
    )
    if public:
        indicators = indicators.none()
    tactical_objectives = _visible(
        PlanningTacticalObjective.objects.filter(plan_revision=revision)
        .select_related("strategic_objective__objective", "owner")
        .prefetch_related("programs"),
        public=public,
        restricted=restricted,
    )
    operational_objectives = _visible(
        PlanningOperationalObjective.objects.filter(plan_revision=revision).select_related(
            "tactical_objective", "program", "owner"
        ),
        public=public,
        restricted=restricted,
    )
    goals = _visible(
        PlanningGoal.objects.filter(plan_revision=revision).select_related(
            "strategic_objective__objective", "tactical_objective", "operational_objective", "owner"
        ),
        public=public,
        restricted=restricted,
    )
    actions = _visible(
        PlanningAction.objects.filter(plan_revision=revision)
        .select_related("goal", "operational_objective", "owner", "annex", "initiative_type")
        .prefetch_related(
            "needs",
            "services",
            "processes",
            "contracts",
            "governance_risks",
            "linked_indicators",
            Prefetch(
                "acquisition_items",
                queryset=AcquisitionItem.objects.select_related("original_item__version__catalog").order_by(
                    "pk"
                ),
            ),
        ),
        public=public,
        restricted=restricted,
    )
    milestones = _visible(
        PlanningMilestone.objects.filter(plan_revision=revision).select_related("action"),
        public=public,
        restricted=restricted,
    )
    personnel = _visible(
        PlanningPersonnelAction.objects.filter(plan_revision=revision).select_related(
            "owner", "training_track", "unit", "capability"
        ),
        public=public,
        restricted=restricted,
    )
    budgets = _visible(
        PlanningBudgetItem.objects.filter(plan_revision=revision).select_related("action", "appropriation"),
        public=public,
        restricted=restricted,
    )
    factors = _visible(
        PlanningCriticalSuccessFactor.objects.filter(plan_revision=revision),
        public=public,
        restricted=restricted,
    )
    risks = _visible(
        PlanningRisk.objects.filter(plan_revision=revision).select_related("action", "owner"),
        public=public,
        restricted=restricted,
    )
    sections = _visible(
        PlanningPlanSection.objects.filter(plan_revision=revision).order_by("sort_order", "title"),
        public=public,
        restricted=restricted,
    )
    foundation = (
        foundation_snapshot(
            revision.foundation,
            public=public,
            restricted=restricted,
        )
        if revision.foundation_id
        else {}
    )

    solution_choices = plan_solution_choices(revision, public=public, restricted=restricted)
    visible_solution_ids = {row["id"] for row in solution_choices}

    references = _visible(
        PlanningStrategicReference.objects.filter(plan_revision=revision).select_related(
            "document_revision__document", "goal"
        ),
        public=public,
        restricted=restricted,
    )
    if public:
        references = references.filter(document_revision__document__visibility="PUBLISHABLE")

    # Live contract data and expenditure classes: frozen in the snapshot for the PDF but kept out of
    # the content hash (live=False), so later catalog or contract changes do not invalidate submissions.
    live_data = {}
    if live:
        live_data["expenditure_classes"] = planning_tactical.class_snapshot()
        if restricted and not public and revision.plan.kind != ICTPlanKind.STRATEGIC:
            live_data["renewals"] = planning_tactical.renewal_snapshot(
                planning_tactical.renewal_schedule(revision, Contract.objects.all())
            )
    return live_data | {
        "assurance": planning_assurance.payload(revision, public=public, restricted=restricted),
        "solution_choices": solution_choices,
        "resource_position": resource_position(revision, public=public, restricted=restricted),
        "strategic_references": [
            {
                "instrument": item.instrument,
                "reference": item.reference,
                "document": str(item.document_revision),
                "contribution": item.contribution,
                "goal": item.goal.code
                if item.goal_id
                and _narrative(item.goal.code, item.goal.visibility, public=public, restricted=restricted)
                else "",
            }
            for item in references
        ],
        "plan": {
            "id": str(revision.plan_id),
            "revision_id": str(revision.pk),
            "code": revision.plan.code,
            "title": revision.plan.title,
            "unit": revision.plan.unit.name if revision.plan.unit_id else None,
            "kind": revision.plan.kind,
            "revision": revision.revision,
            "semver": revision.semver,
            "origin": revision.origin,
            "start_date": revision.start_date,
            "end_date": revision.end_date,
            "next_review": revision.next_review,
            "presentation": _narrative(
                revision.presentation,
                revision.narrative_visibility,
                public=public,
                restricted=restricted,
            ),
            "introduction": _narrative(
                revision.introduction,
                revision.narrative_visibility,
                public=public,
                restricted=restricted,
            ),
            "terms_and_abbreviations": _narrative(
                revision.terms_and_abbreviations,
                revision.narrative_visibility,
                public=public,
                restricted=restricted,
            ),
            "content_omitted": bool(
                (public and revision.narrative_visibility != PlanningVisibility.PUBLIC)
                or (
                    not public
                    and not restricted
                    and revision.narrative_visibility == PlanningVisibility.RESTRICTED
                )
            ),
            "strategic_plan": (
                {
                    "code": revision.strategic_plan_revision.plan.code,
                    "revision": revision.strategic_plan_revision.revision,
                    "content_hash": revision.strategic_plan_revision.content_hash,
                }
                if revision.strategic_plan_revision_id
                else None
            ),
        },
        "foundation": foundation,
        "themes": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "visibility": item.visibility,
            }
            for item in themes
        ],
        "objectives": [
            {
                "id": str(item.objective_id),
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "target_description": item.target_description,
                "start_date": item.start_date,
                "target_date": item.target_date,
                "unit": item.objective.unit.code if item.objective.unit_id else "",
                "theme": item.theme.code if item.theme_id else "",
                "owner": _user_name(item.owner),
                "services": list(item.services.order_by("name").values_list("name", flat=True)),
                **(
                    {
                        field: list(getattr(item, field).order_by("name").values_list("name", flat=True))
                        for field in ("products", "applications", "configuration_items")
                    }
                    if not public
                    else {}
                ),
                "processes": list(item.processes.order_by("code").values_list("code", flat=True)),
                "visibility": item.visibility,
                "institutional_alignments": objective_alignments[item.pk],
            }
            for item in objectives
        ],
        "alignment_matrix": [
            {
                "ict_objective": item.code,
                "ict_objective_title": item.title,
                **alignment,
            }
            for item in objectives
            for alignment in objective_alignments[item.pk]
        ],
        "indicators": [
            {
                "indicator_id": str(item.indicator_id),
                "code": item.definition_snapshot["code"],
                "name": item.definition_snapshot["name"],
                "description": item.definition_snapshot["description"],
                "level": item.level,
                "objective": item.parent.code,
                "calculation_method": item.definition_snapshot["calculation_method"],
                "unit": item.definition_snapshot["unit_of_measure"]["label"],
                "direction": item.definition_snapshot["direction"],
                "periodicity": item.definition_snapshot["periodicity"],
                "management_level": item.definition_snapshot["management_level"],
                "nature": item.definition_snapshot["nature"],
                "baseline": item.baseline_value,
                "target": item.target_value,
                "target_date": item.target_date,
                "ambition": item.ambition,
                "owner": item.definition_snapshot["owner"],
                "definition_hash": item.definition_hash,
                "visibility": item.visibility,
            }
            for item in indicators
        ],
        "tactical_objectives": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "owner": _user_name(item.owner),
                "strategic_objective": item.strategic_objective.code,
                "programs": sorted(program.code for program in item.programs.all()),
                "visibility": item.visibility,
            }
            for item in tactical_objectives
        ],
        "operational_objectives": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "owner": _user_name(item.owner),
                "tactical_objective": item.tactical_objective.code,
                "program": item.program.code if item.program_id else "",
                "visibility": item.visibility,
            }
            for item in operational_objectives
        ],
        "goals": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "target_description": item.target_description,
                "target_date": item.target_date,
                "owner": _user_name(item.owner),
                "level": item.level,
                "objective": item.parent.code,
                "indicators": [
                    {
                        "code": commitment.definition_snapshot["code"],
                        "target": commitment.target_value,
                        "unit": commitment.definition_snapshot["unit_of_measure"]["label"],
                        "deadline": commitment.target_date,
                    }
                    for commitment in (
                        _visible(
                            item.indicator_commitments.order_by("indicator__code"),
                            public=public,
                            restricted=restricted,
                        )
                    )
                ],
                "visibility": item.visibility,
            }
            for item in goals
        ],
        "actions": [
            {
                **alignment_payload(item, public=public, restricted=restricted),
                "id": str(item.pk),
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "operational_objective": (
                    item.operational_objective.code if item.operational_objective_id else ""
                ),
                "goal": item.goal.code if item.goal_id else "",
                **(
                    {
                        "solution": item.solution.code,
                        "solution_id": str(item.solution_id),
                        "execution_scope": item.execution_scope,
                        "contributing_goals": list(
                            _visible(
                                item.contributing_goals.all(), public=public, restricted=restricted
                            ).values_list("code", flat=True)
                        ),
                    }
                    if str(item.solution_id) in visible_solution_ids
                    else {}
                ),
                "execution_unit": item.execution_unit.code if item.execution_unit_id else "",
                "requesting_units": sorted(
                    set(
                        _visible(item.needs.all(), public=public, restricted=restricted).values_list(
                            "unit__code", flat=True
                        )
                    )
                ),
                "annex_id": str(item.annex_id or ""),
                "annex": item.annex.title if item.annex_id else "",
                "owner": _user_name(item.owner),
                "planned_start": item.planned_start,
                "planned_end": item.planned_end,
                "acquisition_items": action_snapshot(item),
                "baseline_status": item.baseline_status,
                "baseline_progress_percent": item.baseline_progress_percent,
                "estimated_cost": item.estimated_cost,
                "estimated_person_days": item.estimated_person_days,
                "needs": list(
                    _visible(item.needs.order_by("code"), public=public, restricted=restricted).values_list(
                        "code", flat=True
                    )
                ),
                "services": list(item.services.order_by("name").values_list("name", flat=True)),
                **(
                    {
                        field: list(getattr(item, field).order_by("name").values_list("name", flat=True))
                        for field in ("products", "applications", "configuration_items")
                    }
                    if not public
                    else {}
                ),
                "processes": list(item.processes.order_by("code").values_list("code", flat=True)),
                "contracts": list(item.contracts.order_by("number").values_list("number", flat=True)),
                "risk_ids": sorted(str(pk) for pk in item.governance_risks.values_list("pk", flat=True)),
                "indicator_ids": sorted(str(pk) for pk in item.linked_indicators.values_list("pk", flat=True))
                if not public
                else [],
                "visibility": item.visibility,
            }
            | _optional({}, initiative_type=item.initiative_type.code if item.initiative_type_id else "")
            for item in actions
        ],
        "milestones": [
            {
                "action": item.action.code,
                "title": item.title,
                "due_date": item.due_date,
                "acceptance_criteria": item.acceptance_criteria,
                "visibility": item.visibility,
            }
            for item in milestones
        ],
        "personnel": [
            {
                "code": item.code,
                "title": item.title,
                "competency_gap": item.competency_gap,
                "response": item.planned_response,
                "owner": _user_name(item.owner),
                "due_date": item.due_date,
                "estimated_people": item.estimated_people,
                "visibility": item.visibility,
            }
            | _optional(
                {},
                kind=item.kind,
                training_track=item.training_track.code if item.training_track_id else "",
                unit=item.unit.code if item.unit_id else "",
                capability=item.capability.title
                if item.capability_id
                and _content_is_visible(item.capability.visibility, public=public, restricted=restricted)
                else "",
                needs=list(
                    _visible(item.needs.order_by("code"), public=public, restricted=restricted).values_list(
                        "code", flat=True
                    )
                ),
            )
            for item in personnel
        ],
        "budget": [
            {
                # A budget line names its action only where the action itself is shown.
                "action": item.action.code
                if item.action_id
                and _content_is_visible(item.action.visibility, public=public, restricted=restricted)
                else "",
                "fiscal_year": item.fiscal_year,
                "category": item.category,
                "funding_source": item.funding_source,
                "planned_amount": item.planned_amount,
                "notes": item.notes,
                "visibility": item.visibility,
            }
            | _optional(
                {},
                expense_nature=item.expense_nature,
                appropriation=item.appropriation.code if item.appropriation_id else "",
            )
            for item in budgets
        ],
        "critical_success_factors": [
            {"title": item.title, "description": item.description, "visibility": item.visibility}
            for item in factors
        ],
        "risks": [
            {
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "action": item.action.code if item.action_id else "",
                "probability": item.probability,
                "impact": item.impact,
                "score": item.score,
                "response": item.response,
                "treatment": item.treatment,
                "owner": _user_name(item.owner),
                "due_date": item.due_date,
                "baseline_status": item.baseline_status,
                "linked_risk_id": str(item.linked_risk_id or ""),
                "risk_register_justification": item.risk_register_justification,
                "visibility": item.visibility,
            }
            | _optional({}, trigger=item.trigger, contingency=item.contingency)
            for item in risks
        ],
        "resource_declarations": {
            "personnel": _narrative(
                revision.no_personnel_reason,
                revision.narrative_visibility,
                public=public,
                restricted=restricted,
            ),
            "budget": _narrative(
                revision.no_budget_reason, revision.narrative_visibility, public=public, restricted=restricted
            ),
        },
        "need_dispositions": _need_disposition_payload(revision, public=public, restricted=restricted),
        "sections": [
            {"title": item.title, "body": item.body, "visibility": item.visibility} for item in sections
        ],
        "management": pdca.management_payload(revision, public=public, restricted=restricted),
    }


def monitoring_payload(
    period: PlanningMonitoringPeriod,
    *,
    restricted: bool = True,
) -> dict:
    objective_updates = period.objective_updates.select_related("objective_version__objective", "updated_by")
    action_updates = period.action_updates.select_related("action", "updated_by")
    personnel_updates = period.personnel_updates.select_related("personnel_action", "updated_by")
    indicator_updates = period.indicator_measurements.select_related(
        "commitment__indicator", "measurement", "updated_by"
    )
    budget_updates = period.budget_updates.select_related("budget_item")
    risk_updates = period.risk_updates.select_related("risk")
    if not restricted:
        objective_updates = objective_updates.exclude(
            objective_version__visibility=PlanningVisibility.RESTRICTED
        )
        action_updates = action_updates.exclude(action__visibility=PlanningVisibility.RESTRICTED)
        personnel_updates = personnel_updates.exclude(
            personnel_action__visibility=PlanningVisibility.RESTRICTED
        )
        indicator_updates = indicator_updates.exclude(commitment__visibility=PlanningVisibility.RESTRICTED)
        budget_updates = budget_updates.exclude(budget_item__visibility=PlanningVisibility.RESTRICTED)
        risk_updates = risk_updates.exclude(risk__visibility=PlanningVisibility.RESTRICTED)
    submitted = period.state in {PlanningMonitoringState.REVIEW, PlanningMonitoringState.APPROVED}
    if submitted:
        if _hash(period.snapshot["restricted"]) != period.content_hash:
            raise ValidationError(gettext("The submitted report failed to check integrity."))
        snapshot = period.snapshot["restricted" if restricted else "internal"]
        evidence = snapshot.get("management_evidence", [])
    else:
        evidence = pdca.monitoring_evidence(period, restricted=restricted)
    payload = {
        "management_reviews": pdca.review_payload(period, restricted=restricted),
        "management_evidence": evidence,
        "plan_revision_id": str(period.plan_revision_id),
        "period_start": period.period_start,
        "period_end": period.period_end,
        "objectives": [
            {
                "id": str(item.objective_version.objective_id),
                "code": item.objective_version.code,
                "status": item.status,
                "progress_percent": item.progress_percent,
                "computed_progress_percent": item.computed_progress_percent,
                "deviation_reason": item.deviation_reason,
                "narrative": item.narrative,
                "evidence_url": item.evidence_url,
                "updated_by": _user_name(item.updated_by),
            }
            for item in objective_updates.order_by("objective_version__objective__code")
        ],
        "actions": [
            {
                "code": item.action.code,
                "status": item.status,
                "progress_percent": item.progress_percent,
                "narrative": item.narrative,
                "evidence_url": item.evidence_url,
                "updated_by": _user_name(item.updated_by),
            }
            for item in action_updates.order_by("action__code")
        ],
        "indicators": [
            {
                "indicator_id": str(item.commitment.indicator_id),
                "code": item.commitment.definition_snapshot["code"],
                "actual_value": item.measurement.actual_value,
                "target_value": item.commitment.target_value,
                "result": item.result,
                "narrative": item.narrative,
                "evidence_url": item.measurement.evidence_url,
                "updated_by": _user_name(item.updated_by),
            }
            for item in indicator_updates.order_by(
                "commitment__sort_order",
                "commitment__created_at",
                "commitment_id",
            )
        ],
        "budget": [
            {
                "fiscal_year": item.budget_item.fiscal_year,
                "category": item.budget_item.category,
                "committed_amount": item.committed_amount,
                "executed_amount": item.executed_amount,
                "narrative": item.narrative,
                "evidence_url": item.evidence_url,
            }
            for item in budget_updates.order_by("budget_item__fiscal_year", "budget_item__category")
        ],
        "risks": [
            {
                "code": item.risk.code,
                "linked_risk_id": str(item.linked_risk_id or item.risk.linked_risk_id or ""),
                "status": item.status,
                "probability": item.probability,
                "impact": item.impact,
                "narrative": item.narrative,
                "evidence_url": item.evidence_url,
            }
            for item in risk_updates.order_by("risk__code")
        ],
    }
    # Keep the schema of submitted reports; older final snapshots lack these keys.
    # Read live lessons for newer reports so changes still fail the integrity check.
    if period.is_final and (not submitted or "final" in snapshot):
        payload.update(final=True, lessons_learned=period.lessons_learned)
    # Only reports with staff updates carry the key, keeping earlier submitted hashes valid.
    personnel = [
        {
            "code": item.personnel_action.code,
            "status": item.status,
            "progress_percent": item.progress_percent,
            "people_reached": item.people_reached,
            "narrative": item.narrative,
            "evidence_url": item.evidence_url,
            "updated_by": _user_name(item.updated_by),
        }
        for item in personnel_updates.order_by("personnel_action__code")
    ]
    if personnel:
        payload["personnel"] = personnel
    # Contract amounts charged to the plan budget, cumulative to the period end, frozen on submission.
    contract_budget = (
        snapshot.get("contract_budget", [])
        if submitted
        else contract_budget_rows(period, restricted=restricted)
    )
    if contract_budget:
        payload["contract_budget"] = contract_budget
    if submitted:
        # Directory display names are external to the report. Keep checking the
        # live report fields, including narratives and measurements, for changes.
        for group, key in (
            ("objectives", "id"),
            ("actions", "code"),
            ("personnel", "code"),
            ("indicators", "indicator_id"),
        ):
            names = {item[key]: item["updated_by"] for item in snapshot.get(group, [])}
            for item in payload.get(group, []):
                if item[key] in names:
                    item["updated_by"] = names[item[key]]
    return payload


def apply_deliberation_evidence(target: Any, *, upload=None, url: str = "") -> None:
    """Store PDF-or-URL evidence on ``target`` (fields: evidence, evidence_name, evidence_sha256, evidence_url).

    Shared by every deliberation-style record (planning decisions, urgent execution
    authorizations) so the hashing and the exactly-one-piece-of-evidence rule stay
    in one place.
    """
    if upload and not url:
        name, _size, _mime, digest = inspect_safe_pdf(upload, document_label=gettext("act of deliberation"))
        target.evidence = upload
        target.evidence_name = name
        target.evidence_sha256 = digest
    elif url and not upload:
        target.evidence_url = url
        target.evidence_sha256 = hashlib.sha256(url.encode()).hexdigest()
    else:
        raise ValidationError(gettext("Provide exactly one PDF of the minutes or an evidence URL."))


def _decision_evidence(decision: PlanningDecision, *, upload=None, url: str = "") -> None:
    apply_deliberation_evidence(decision, upload=upload, url=url)


def _create_decision(
    *,
    gate: str,
    target,
    body,
    outcome: str,
    reference: str,
    decided_on,
    opinion: str,
    submitted_by,
    recorded_by,
    snapshot_hash: str,
    upload=None,
    evidence_url: str = "",
) -> PlanningDecision:
    if outcome not in PlanningDecisionOutcome.values:
        raise ValidationError(gettext("Invalid deliberation result."))
    if not reference.strip() or not opinion.strip():
        raise ValidationError(gettext("Enter the reference and the opinion of the deliberation."))
    if decided_on and decided_on > timezone.localdate():
        raise ValidationError({"decided_on": gettext("The decision date cannot be in the future.")})
    kwargs = {
        "foundation": target if isinstance(target, PlanningFoundationRevision) else None,
        "plan_revision": target if isinstance(target, ICTPlanRevision) else None,
        "monitoring_period": target if isinstance(target, PlanningMonitoringPeriod) else None,
    }
    cycle = (
        target.cycle
        if isinstance(target, PlanningFoundationRevision)
        else (target.plan.cycle if isinstance(target, ICTPlanRevision) else target.plan_revision.plan.cycle)
    )
    if cycle.external_decisions and (not upload or evidence_url):
        raise ValidationError(gettext("External deliberation requires attached PDF document."))
    decision = PlanningDecision(
        external=cycle.external_decisions,
        gate=gate,
        body=body,
        outcome=outcome,
        reference=reference,
        decided_on=decided_on,
        opinion=opinion,
        submitted_by=submitted_by,
        recorded_by=recorded_by,
        snapshot_hash=snapshot_hash,
        **kwargs,
    )
    _decision_evidence(decision, upload=upload, url=evidence_url)
    decision.save()
    # Recorded: the request to deliberate is answered (a return notifies the submitter afterwards).
    settle_requests(request_subject(target))
    return decision


def _validate_current_guiding_documents(
    foundation: PlanningFoundationRevision,
) -> set:
    sources = list(
        PlanningGuidingDocument.objects.filter(foundation=foundation).select_related(
            "document_revision__document"
        )
    )
    if not sources:
        raise ValidationError(
            gettext("Select at least one approved organizational plan, in force or starting later.")
        )
    today = timezone.localdate()
    stale = [
        source
        for source in sources
        if source.document_revision.state != GuidingDocumentRevisionState.APPROVED
        or source.document_revision.document.current_revision_id != source.document_revision_id
        or not source.document_revision.effective_from
        or (source.document_revision.effective_to and source.document_revision.effective_to < today)
    ]
    if stale:
        codes = ", ".join(sorted({item.document_revision.document.code for item in stale}))
        raise ValidationError(
            gettext(
                "Strategic realignment pending. Select the current organizational review to: {value0}."
            ).format(value0=f"{codes}")
        )
    return {source.document_revision_id for source in sources}


def _validate_inventory_alignments(
    foundation: PlanningFoundationRevision,
    source_revision_ids: set,
) -> None:
    campaign = getattr(foundation, "need_campaign", None)
    if not campaign:
        return
    accepted = PlanningNeed.objects.filter(
        campaign=campaign,
        state=PlanningNeedState.ACCEPTED,
    )
    for need in accepted:
        alignments = PlanningNeedAlignment.objects.filter(need=need).select_related(
            "institutional_objective_version"
        )
        if not alignments.exists():
            raise ValidationError(
                gettext(
                    "The need for {value0} must be linked to at least one organizational objective."
                ).format(value0=f"{need.code}")
            )
        if any(
            item.institutional_objective_version.document_revision_id not in source_revision_ids
            or not item.rationale.strip()
            for item in alignments
        ):
            raise ValidationError(
                gettext(
                    "The need {value0} has external alignment to the cycle or without justification."
                ).format(value0=f"{need.code}")
            )


def preparation_issues(foundation):
    errors = []
    for validate in (
        lambda: _validate_cycle_scope(foundation.cycle),
        lambda: _validate_current_guiding_documents(foundation),
    ):
        try:
            validate()
        except ValidationError as exc:
            errors.extend(exc.messages)
    if not foundation.cycle.team_memberships.filter(active=True, role=PlanningTeamRole.COORDINATOR).exists():
        errors.append(gettext("Set at least one coordination for the elaboration team."))
    if not PlanningPrinciple.objects.filter(foundation=foundation).exists():
        errors.append(gettext("Register at least one principle or guideline."))
    if not foundation.ict_mission.strip() or not foundation.ict_vision.strip():
        errors.append(gettext("Record the IT mission and vision."))
    return errors


def _validate_foundation_preparation(foundation):
    errors = preparation_issues(foundation)
    if errors:
        raise ValidationError(errors)


def inventory_issues(foundation):
    errors = []
    campaign = getattr(foundation, "need_campaign", None)
    if not campaign or campaign.state != PlanningNeedCampaignState.CONSOLIDATED:
        errors.append(gettext("Consolidate the inventory of needs before submission."))
    try:
        source_ids = _validate_current_guiding_documents(foundation)
        _validate_inventory_alignments(foundation, source_ids)
    except ValidationError as exc:
        errors.extend(exc.messages)
    try:
        _validate_criteria(foundation)
    except ValidationError as exc:
        errors.extend(exc.messages)
    return errors


@transaction.atomic
def submit_work_plan(foundation: PlanningFoundationRevision, actor, recorder) -> PlanningFoundationRevision:
    lock_graph()
    foundation = (
        PlanningFoundationRevision.objects.select_for_update(of=("self",))
        .select_related("cycle__template", "cycle__preparation_body")
        .get(pk=foundation.pk)
    )
    ensure_cycle_manager(actor, foundation.cycle, action="publish")
    if foundation.state not in {
        PlanningFoundationState.PREPARATION_DRAFT,
        PlanningFoundationState.PREPARATION_RETURNED,
    }:
        raise ValidationError(gettext("The work plan is not editable."))
    _validate_foundation_preparation(foundation)
    # Resubmitting answers a return.
    settle_requests(request_subject(foundation))
    payload_hash = _preparation_hash(foundation)
    if foundation.predecessor_id and foundation.predecessor.preparation_hash == payload_hash:
        previous = (
            foundation.predecessor.decisions.filter(
                gate=PlanningGate.WORK_PLAN, outcome=PlanningDecisionOutcome.APPROVED
            )
            .order_by("-created_at")
            .first()
            # A predecessor that reused its own predecessor's decision passes it on (R13-PLAN-04).
            or foundation.predecessor.preparation_carried_from
        )
        if previous and previous.snapshot_hash == payload_hash:
            foundation.preparation_hash = payload_hash
            foundation.preparation_carried_from = previous
            foundation.state = PlanningFoundationState.DIAGNOSIS_DRAFT
            foundation.save(
                update_fields=[
                    "preparation_hash",
                    "preparation_carried_from",
                    "state",
                    "updated_at",
                ]
            )
            record_transition(foundation, actor, "PLANNING_WORK_PLAN_CARRY")
            return foundation
    _validate_decision_recorder(recorder, actor, foundation.cycle, foundation.cycle.preparation_body)
    foundation.preparation_hash = payload_hash
    foundation.state = PlanningFoundationState.PREPARATION_REVIEW
    foundation.submitted_by = actor
    foundation.submitted_at = timezone.now()
    foundation.decision_recorder = recorder
    foundation.save(
        update_fields=[
            "preparation_hash",
            "state",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "updated_at",
        ]
    )
    notify(
        recorder,
        key=f"planning-work-plan:{foundation.pk}:{foundation.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Work plan awaiting deliberation: {value0}"), value0=f"{foundation.cycle.code}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted the work plan."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=_planning_cycle_link(foundation.cycle_id, "preparation", foundation=foundation),
        about=foundation,
    )
    record_transition(foundation, actor, "PLANNING_WORK_PLAN_SUBMIT", metadata={"recorder_id": recorder.pk})
    return foundation


@transaction.atomic
def decide_work_plan(
    foundation: PlanningFoundationRevision,
    actor,
    *,
    outcome: str,
    reference: str,
    decided_on,
    opinion: str,
    upload=None,
    evidence_url: str = "",
) -> PlanningFoundationRevision:
    lock_graph()
    foundation = (
        PlanningFoundationRevision.objects.select_for_update(of=("self",))
        .select_related("cycle__preparation_body", "submitted_by", "decision_recorder")
        .get(pk=foundation.pk)
    )
    if foundation.state != PlanningFoundationState.PREPARATION_REVIEW:
        raise ValidationError(gettext("The work plan is not in deliberation."))
    if actor.pk != foundation.decision_recorder_id:
        raise ValidationError(gettext("Only the assigned decision recorder may record the deliberation."))
    _validate_decision_recorder(
        actor, foundation.submitted_by, foundation.cycle, foundation.cycle.preparation_body
    )
    current_hash = _preparation_hash(foundation)
    if current_hash != foundation.preparation_hash:
        raise ValidationError(gettext("The work plan was changed after submission."))
    decision = _create_decision(
        gate=PlanningGate.WORK_PLAN,
        target=foundation,
        body=foundation.cycle.preparation_body,
        outcome=outcome,
        reference=reference,
        decided_on=decided_on,
        opinion=opinion,
        submitted_by=foundation.submitted_by,
        recorded_by=actor,
        snapshot_hash=current_hash,
        upload=upload,
        evidence_url=evidence_url,
    )
    foundation.state = (
        PlanningFoundationState.DIAGNOSIS_DRAFT
        if outcome == PlanningDecisionOutcome.APPROVED
        else PlanningFoundationState.PREPARATION_RETURNED
    )
    foundation.save(update_fields=["state", "updated_at"])
    notify(
        foundation.submitted_by,
        key=f"planning-work-plan-decision:{decision.pk}",
        # One message per outcome: the participle agrees with the subject in every language.
        title=format_lazy(
            gettext_lazy("Work plan approved: {value0}")
            if outcome == PlanningDecisionOutcome.APPROVED
            else gettext_lazy("Work plan returned: {value0}"),
            value0=f"{foundation.cycle.code}",
        ),
        message=opinion,
        link=_planning_cycle_link(foundation.cycle_id, "preparation", foundation=foundation),
        severity=(
            NotificationSeverity.INFO
            if outcome == PlanningDecisionOutcome.APPROVED
            else NotificationSeverity.WARNING
        ),
        about=None if outcome == PlanningDecisionOutcome.APPROVED else foundation,
    )
    record_transition(
        foundation, actor, f"PLANNING_WORK_PLAN_{outcome}", metadata={"decision_id": decision.pk}
    )
    return foundation


def ranked_needs(needs) -> list:
    """Accepted needs in inventory order: manual position first, then weighted score, then code."""
    return sorted(
        needs,
        key=lambda item: (
            item.manual_rank if item.manual_rank is not None else 10**9,
            -item.weighted_score,
            item.code,
        ),
    )


def campaign_open_issue(campaign: PlanningNeedCampaign) -> str:
    """Why the collection cannot open now, or "" when it can."""
    # Local import: planning_workspace imports this module.
    from governance.services.planning_workspace import cycle_url

    foundation = campaign.foundation
    allowed_campaign_states = {PlanningNeedCampaignState.DRAFT}
    if foundation.state == PlanningFoundationState.INVENTORY_RETURNED:
        # Rework after a return: let the manager reopen collection from a closed or
        # already-consolidated campaign, not just a fresh draft.
        allowed_campaign_states |= {PlanningNeedCampaignState.CLOSED, PlanningNeedCampaignState.CONSOLIDATED}
    if foundation.state in {
        PlanningFoundationState.PREPARATION_DRAFT,
        PlanningFoundationState.PREPARATION_RETURNED,
        PlanningFoundationState.PREPARATION_REVIEW,
    }:
        return Issue(
            gettext("Submit the work plan and have it approved before opening the collection."),
            url=cycle_url(foundation.cycle, "preparation", foundation=foundation) + "#work-plan-approval",
        )
    if (
        foundation.state
        not in {
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_RETURNED,
        }
        or campaign.state not in allowed_campaign_states
    ):
        return gettext("The campaign cannot be opened in this state.")
    today = timezone.localdate()
    if today < campaign.starts_on or today > campaign.ends_on:
        return gettext("The campaign can only be opened within the collection period.")
    return ""


@transaction.atomic
def open_need_campaign(campaign: PlanningNeedCampaign, actor) -> PlanningNeedCampaign:
    lock_graph()
    campaign = (
        PlanningNeedCampaign.objects.select_for_update(of=("self",))
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    ensure_cycle_manager(actor, campaign.foundation.cycle, action="execute")
    if issue := campaign_open_issue(campaign):
        raise ValidationError(issue)
    campaign.state = PlanningNeedCampaignState.OPEN
    campaign.opened_at = timezone.now()
    campaign.save(update_fields=["state", "opened_at", "updated_at"])
    record_transition(campaign, actor, "PLANNING_NEEDS_OPEN")
    from governance.services.planning_value import return_deferred_demands

    return_deferred_demands(campaign, actor)
    for contributor in need_campaign_contributors(campaign):
        notify(
            contributor,
            key=f"planning-campaign-open:{campaign.pk}:{campaign.opened_at.isoformat()}:{contributor.pk}",
            actor=actor,
            title=format_lazy(gettext_lazy("Need collection open: {value0}"), value0=campaign.title),
            message=format_lazy(
                gettext_lazy("Submit your unit's ICT needs by {value0}."),
                value0=localized_date(campaign.ends_on),
            ),
            link=_planning_cycle_link(campaign.foundation.cycle_id, "needs", foundation=campaign.foundation),
            # A request: it settles when they submit a need here, or for all when the collection closes
            # (R5-XCUT-03).
            about=campaign,
        )
    return campaign


def need_campaign_contributors(campaign: PlanningNeedCampaign) -> list:
    """Active coordinators and collaborators of the cycle who may submit needs for some unit."""
    members = (
        get_user_model()
        .objects.filter(
            is_active=True,
            planning_team_memberships__cycle=campaign.foundation.cycle,
            planning_team_memberships__active=True,
            planning_team_memberships__role__in=[PlanningTeamRole.COORDINATOR, PlanningTeamRole.COLLABORATOR],
        )
        .distinct()
    )
    return [user for user in members if need_contributor_units(user, campaign).exists()]


@transaction.atomic
def extend_need_campaign(
    campaign: PlanningNeedCampaign, actor, *, ends_on, reason: str
) -> PlanningNeedCampaign:
    """Push the collection deadline of an open campaign, with a recorded justification."""
    lock_graph()
    campaign = (
        PlanningNeedCampaign.objects.select_for_update(of=("self",))
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    ensure_cycle_manager(actor, campaign.foundation.cycle, action="execute")
    if campaign.state != PlanningNeedCampaignState.OPEN:
        raise ValidationError(gettext("Only an open campaign can be extended."))
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError(gettext("Justify the extension."))
    if ends_on is None or ends_on <= campaign.ends_on or ends_on < timezone.localdate():
        raise ValidationError(gettext("The new end must be later than the current end and not in the past."))
    previous = campaign.ends_on
    campaign.ends_on = ends_on
    campaign._extension_allowed = True
    campaign.save(update_fields=["ends_on", "updated_at"])  # save() consumes the flag
    record_transition(
        campaign,
        actor,
        "PLANNING_NEEDS_EXTEND",
        metadata={"previous_end": previous.isoformat(), "ends_on": ends_on.isoformat(), "reason": reason},
    )
    for contributor in need_campaign_contributors(campaign):
        notify(
            contributor,
            key=f"planning-campaign-extended:{campaign.pk}:{ends_on}:{contributor.pk}",
            actor=actor,
            title=format_lazy(gettext_lazy("Need collection extended: {value0}"), value0=campaign.title),
            message=format_lazy(
                gettext_lazy("New deadline {value0}. {value1}"), value0=localized_date(ends_on), value1=reason
            ),
            link=_planning_cycle_link(campaign.foundation.cycle_id, "needs", foundation=campaign.foundation),
        )
    return campaign


def coordinator_units(actor, cycle) -> set | None:
    """Units the actor coordinates in the cycle: None for every unit, an empty set for none."""
    rows = list(
        cycle.team_memberships.filter(user=actor, active=True, role=PlanningTeamRole.COORDINATOR).values_list(
            "unit_id", flat=True
        )
    )
    if any(unit_id is None for unit_id in rows):
        return None
    return set(rows)


def can_submit_need_for(actor, need: PlanningNeed, *, coordinated=False) -> bool:
    """The requester, or a cycle coordinator for the need's unit submitting on their behalf.

    Callers checking many needs pass ``coordinated`` from ``coordinator_units`` once.
    """
    if actor.pk == need.requester_id:
        return True
    units = coordinator_units(actor, need.campaign.foundation.cycle) if coordinated is False else coordinated
    return units is None or need.unit_id in units


@transaction.atomic
def close_need_campaign(campaign: PlanningNeedCampaign, actor) -> PlanningNeedCampaign:
    lock_graph()
    campaign = (
        PlanningNeedCampaign.objects.select_for_update(of=("self",))
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    ensure_cycle_manager(actor, campaign.foundation.cycle, action="execute")
    if campaign.state != PlanningNeedCampaignState.OPEN:
        raise ValidationError(gettext("Only an open campaign can be closed."))
    campaign.state = PlanningNeedCampaignState.CLOSED
    campaign.closed_at = timezone.now()
    campaign.save(update_fields=["state", "closed_at", "updated_at"])
    record_transition(campaign, actor, "PLANNING_NEEDS_CLOSE")
    # They were told to submit by the planned end; closing (maybe earlier) ends that, and its requests.
    settle_requests(request_subject(campaign))
    for contributor in need_campaign_contributors(campaign):
        notify(
            contributor,
            key=f"planning-campaign-close:{campaign.pk}:{campaign.closed_at.isoformat()}:{contributor.pk}",
            actor=actor,
            title=format_lazy(gettext_lazy("Need collection closed: {value0}"), value0=campaign.title),
            message=format_lazy(
                gettext_lazy("No more needs are accepted. The planned end was {value0}."),
                value0=localized_date(campaign.ends_on),
            ),
            link=_planning_cycle_link(campaign.foundation.cycle_id, "needs", foundation=campaign.foundation),
        )
    return campaign


@transaction.atomic
def submit_need(need: PlanningNeed, actor) -> PlanningNeed:
    lock_graph()
    campaign_id = PlanningNeed.objects.values_list("campaign_id", flat=True).get(pk=need.pk)
    PlanningNeedCampaign.objects.select_for_update().get(pk=campaign_id)
    need = (
        PlanningNeed.objects.select_for_update(of=("self",))
        .select_related("campaign__foundation__cycle", "unit", "requester")
        .get(pk=need.pk)
    )
    ensure_need_contributor(actor, need.campaign, need.unit)
    if not can_submit_need_for(actor, need):
        raise PermissionDenied(gettext("Only the requester or a cycle coordinator can submit the need."))
    ensure_need_campaign_collecting(need.campaign, need=need)
    if need.state not in {PlanningNeedState.DRAFT, PlanningNeedState.RETURNED}:
        raise ValidationError(gettext("The need is not editable."))
    # Acceptance requires it too: ask for the alignment now instead of at triage.
    sources = PlanningGuidingDocument.objects.filter(foundation=need.campaign.foundation)
    alignments = need.institutional_alignments.all()
    if (
        not alignments.exists()
        or alignments.exclude(
            institutional_objective_version__document_revision_id__in=sources.values("document_revision_id")
        ).exists()
    ):
        raise ValidationError(
            gettext("Link the need to an organizational objective of this cycle before sending it.")
        )
    ensure_inventory_entry(need)
    need.state = PlanningNeedState.SUBMITTED
    submission_time = timezone.now()
    need.submitted_at = need.submitted_at or submission_time
    need.decision_reason = ""
    need.save(update_fields=["state", "submitted_at", "decision_reason", "updated_at"])
    # Resubmitting answers a return; a need sent to the campaign answers its collection request
    # (R5-XCUT-03), for whoever sent it and whose need it is.
    settle_requests(request_subject(need))
    settle_requests(request_subject(need.campaign), recipient_ids={actor.pk, need.requester_id})
    # The coordinator submitting a need is not told of it; the cycle tells apart needs coded alike (R4-PLAN-06).
    notify(
        need.campaign.foundation.cycle.owner,
        key=f"planning-need-submitted:{need.pk}:{submission_time.isoformat()}",
        title=format_lazy(
            gettext_lazy("Need submitted: {value0}"),
            value0=f"{need.code} · {need.campaign.foundation.cycle.code}",
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted a need for {value1}."),
            value0=actor.get_full_name() or actor.get_username(),
            value1=f"{need.unit.code}",
        ),
        link=_planning_cycle_link(
            need.campaign.foundation.cycle_id, "needs", foundation=need.campaign.foundation
        ),
        about=need,
        actor=actor,
    )
    record_transition(
        need,
        actor,
        "PLANNING_NEED_SUBMIT",
        metadata={"on_behalf_of": need.requester_id} if actor.pk != need.requester_id else None,
    )
    if actor.pk != need.requester_id:
        notify(
            need.requester,
            key=f"planning-need-submitted-for:{need.pk}:{submission_time.isoformat()}",
            title=format_lazy(
                gettext_lazy("Your need was submitted: {value0}"),
                value0=f"{need.code} · {need.campaign.foundation.cycle.code}",
            ),
            message=format_lazy(gettext_lazy("Submitted on your behalf by {value0}."), value0=f"{actor}"),
            link=_planning_cycle_link(
                need.campaign.foundation.cycle_id, "needs", foundation=need.campaign.foundation
            ),
        )
    return need


@transaction.atomic
def triage_need(
    need: PlanningNeed,
    actor,
    *,
    outcome: str,
    reason: str = "",
    merged_into: PlanningNeed | None = None,
) -> PlanningNeed:
    lock_graph()
    campaign_id = PlanningNeed.objects.values_list("campaign_id", flat=True).get(pk=need.pk)
    PlanningNeedCampaign.objects.select_for_update().get(pk=campaign_id)
    need = (
        PlanningNeed.objects.select_for_update(of=("self",))
        .select_related("campaign__foundation__cycle", "requester")
        .get(pk=need.pk)
    )
    ensure_cycle_manager(actor, need.campaign.foundation.cycle, action="execute")
    # Rework after a return: the manager may re-decide needs already triaged, and the
    # campaign may already be back at CONSOLIDATED if it was re-consolidated meanwhile.
    retriage = need.campaign.foundation.state == PlanningFoundationState.INVENTORY_RETURNED
    allowed_campaign_states = {PlanningNeedCampaignState.OPEN, PlanningNeedCampaignState.CLOSED}
    if retriage:
        allowed_campaign_states.add(PlanningNeedCampaignState.CONSOLIDATED)
    if need.campaign.state not in allowed_campaign_states:
        raise ValidationError(gettext("The campaign doesn't allow triage in this state."))
    allowed_need_states = {PlanningNeedState.SUBMITTED}
    if retriage:
        allowed_need_states |= {
            PlanningNeedState.ACCEPTED,
            PlanningNeedState.REJECTED,
            PlanningNeedState.MERGED,
        }
    if need.state not in allowed_need_states:
        raise ValidationError(gettext("Only submitted needs can be screened."))
    allowed = {
        PlanningNeedState.RETURNED,
        PlanningNeedState.ACCEPTED,
        PlanningNeedState.MERGED,
        PlanningNeedState.REJECTED,
    }
    if outcome not in allowed:
        raise ValidationError(gettext("Invalid triage result."))
    leaving_accepted = need.state == PlanningNeedState.ACCEPTED and outcome != PlanningNeedState.ACCEPTED
    if leaving_accepted and need.merged_needs.exists():
        raise ValidationError(
            gettext("The need cannot leave accepted status while other needs are merged into it.")
        )
    if outcome == PlanningNeedState.ACCEPTED:
        source_revision_ids = _validate_current_guiding_documents(need.campaign.foundation)
        alignments = need.institutional_alignments.select_related("institutional_objective_version")
        if not alignments.exists() or any(
            item.institutional_objective_version.document_revision_id not in source_revision_ids
            for item in alignments
        ):
            raise ValidationError(
                gettext("The need can only be accepted with valid alignment to an organizational goal.")
            )
    reason = reason.strip()
    if (
        outcome in {PlanningNeedState.RETURNED, PlanningNeedState.MERGED, PlanningNeedState.REJECTED}
        and not reason
    ):
        raise ValidationError(gettext("Please state the justification for triage."))
    if outcome == PlanningNeedState.MERGED:
        if merged_into is None or merged_into.campaign_id != need.campaign_id or merged_into.pk == need.pk:
            raise ValidationError(gettext("Select a valid need from the same campaign for the merger."))
        if merged_into.state != PlanningNeedState.ACCEPTED:
            raise ValidationError(gettext("The need for destiny must be accepted."))
    elif merged_into is not None:
        raise ValidationError(gettext("The need for destination only applies to the merger."))
    if leaving_accepted and need.rank_override_reason in automatic_rank_reasons():
        # The rank was only a placeholder from consolidation; the next one recomputes it.
        need.manual_rank = None
        need.rank_override_reason = ""
    need.state = outcome
    need.decision_reason = reason
    need.merged_into = merged_into
    need.decided_by = actor
    need.decided_at = timezone.now()
    need.save(
        update_fields=[
            "state",
            "decision_reason",
            "merged_into",
            "decided_by",
            "decided_at",
            "manual_rank",
            "rank_override_reason",
            "updated_at",
        ]
    )
    need.campaign.invalidate_consolidation()
    settle_requests(request_subject(need))
    notify(
        need.requester,
        key=f"planning-need-triage:{need.pk}:{need.decided_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Need {value0}: {value1}"),
            value0=localized_choice_label(need, "state", lower=True),
            value1=f"{need.code} · {need.campaign.foundation.cycle.code}",
        ),
        message=reason or gettext_lazy("The need was accepted in the inventory."),
        link=_planning_cycle_link(
            need.campaign.foundation.cycle_id, "needs", foundation=need.campaign.foundation
        ),
        severity=(
            NotificationSeverity.INFO
            if outcome == PlanningNeedState.ACCEPTED
            else NotificationSeverity.WARNING
        ),
        # A return asks the requester to adjust and resubmit (submit_need settles it).
        about=need if outcome == PlanningNeedState.RETURNED else None,
        actor=actor,
    )
    record_transition(need, actor, f"PLANNING_NEED_{outcome}", metadata={"reason": reason})
    return need


def _validate_criteria(foundation: PlanningFoundationRevision) -> list[PlanningPriorityCriterion]:
    criteria = list(foundation.priority_criteria.order_by("sort_order", "code"))
    if not criteria:
        raise ValidationError(gettext("List at least one prioritization criterion."))
    total = sum((item.weight for item in criteria), Decimal("0"))
    if total != Decimal("100"):
        raise ValidationError(
            gettext("The weights of the criteria must be 100; current total: {value0}.").format(
                value0=f"{total}"
            )
        )
    return criteria


# GUT matrix (Gravity, Urgency, Tendency): a common prioritization when a cycle has none.
DEFAULT_PRIORITY_CRITERIA = (
    (
        "G",
        gettext_lazy("Gravity"),
        gettext_lazy("Impact on the organization if the need is not met (0 none – 5 extremely serious)."),
        Decimal("34"),
    ),
    (
        "U",
        gettext_lazy("Urgency"),
        gettext_lazy("How soon it must be met (0 can wait – 5 immediate)."),
        Decimal("33"),
    ),
    (
        "T",
        gettext_lazy("Tendency"),
        gettext_lazy("How the problem evolves if nothing is done (0 stays – 5 worsens quickly)."),
        Decimal("33"),
    ),
)


@transaction.atomic
def add_default_priority_criteria(foundation: PlanningFoundationRevision, actor) -> list:
    lock_graph()
    foundation = (
        PlanningFoundationRevision.objects.select_for_update(of=("self",))
        .select_related("cycle")
        .get(pk=foundation.pk)
    )
    ensure_cycle_manager(actor, foundation.cycle, action="create")
    if foundation.state not in {
        PlanningFoundationState.DIAGNOSIS_DRAFT,
        PlanningFoundationState.INVENTORY_RETURNED,
    }:
        raise ValidationError(gettext("The diagnosis is not editable."))
    if foundation.priority_criteria.exists():
        raise ValidationError(gettext("The cycle already has prioritization criteria."))
    created = [
        PlanningPriorityCriterion.objects.create(
            foundation=foundation,
            code=code,
            name=str(name),
            description=str(description),
            weight=weight,
            sort_order=index,
        )
        for index, (code, name, description, weight) in enumerate(DEFAULT_PRIORITY_CRITERIA, start=1)
    ]
    record_transition(foundation, actor, "PLANNING_DEFAULT_CRITERIA")
    return created


@transaction.atomic
def score_need(need: PlanningNeed, actor, scores: dict[str, tuple[int, str]]) -> PlanningNeed:
    need = (
        PlanningNeed.objects.select_for_update(of=("self",))
        .select_related("campaign__foundation__cycle")
        .get(pk=need.pk)
    )
    ensure_cycle_manager(actor, need.campaign.foundation.cycle, action="execute")
    if need.state != PlanningNeedState.ACCEPTED:
        raise ValidationError(gettext("Only accepted needs can be scored."))
    if need.campaign.foundation.state not in {
        PlanningFoundationState.DIAGNOSIS_DRAFT,
        PlanningFoundationState.INVENTORY_RETURNED,
    }:
        raise ValidationError(gettext("The approved inventory notes are immutable."))
    if need.campaign.state not in {PlanningNeedCampaignState.CLOSED, PlanningNeedCampaignState.CONSOLIDATED}:
        raise ValidationError(gettext("Close the campaign before the score."))
    criteria = _validate_criteria(need.campaign.foundation)
    by_code = {item.code: item for item in criteria}
    if set(scores) != set(by_code):
        raise ValidationError(gettext("Please provide a score for all cycle criteria."))
    for code, (value, rationale) in scores.items():
        if not 0 <= int(value) <= 5:
            raise ValidationError(
                gettext("Enter a score from 0 to 5 for {value0}.").format(value0=by_code[code].name)
            )
        PlanningNeedScore.objects.update_or_create(
            need=need,
            criterion=by_code[code],
            defaults={"value": value, "rationale": rationale, "scored_by": actor},
        )
    need.campaign.invalidate_consolidation()
    record_transition(need, actor, "PLANNING_NEED_SCORE")
    return need


@transaction.atomic
def override_need_rank(
    need: PlanningNeed,
    actor,
    *,
    rank: int,
    reason: str,
) -> PlanningNeed:
    need = (
        PlanningNeed.objects.select_for_update(of=("self",))
        .select_related("campaign__foundation__cycle")
        .get(pk=need.pk)
    )
    ensure_cycle_manager(actor, need.campaign.foundation.cycle, action="execute")
    if need.state != PlanningNeedState.ACCEPTED:
        raise ValidationError(gettext("Only accepted needs can have the order adjusted."))
    if need.campaign.foundation.state not in {
        PlanningFoundationState.DIAGNOSIS_DRAFT,
        PlanningFoundationState.INVENTORY_RETURNED,
    }:
        raise ValidationError(gettext("The classification of the approved inventory is unchangeable."))
    reason = reason.strip()
    if rank < 1 or not reason:
        raise ValidationError(gettext("Report a positive position and justification for the adjustment."))
    conflict = need.campaign.needs.filter(
        state=PlanningNeedState.ACCEPTED,
        manual_rank=rank,
    ).exclude(pk=need.pk)
    if conflict.exclude(rank_override_reason__in=automatic_rank_reasons()).exists():
        raise ValidationError(gettext("That position is already taken."))
    conflict.filter(rank_override_reason__in=automatic_rank_reasons()).update(
        manual_rank=None,
        rank_override_reason="",
        updated_at=timezone.now(),
    )
    need.manual_rank = rank
    need.rank_override_reason = reason
    need.save(update_fields=["manual_rank", "rank_override_reason", "updated_at"])
    # The displaced automatic rank is gone: consolidation must place the other needs again.
    need.campaign.invalidate_consolidation()
    record_transition(
        need,
        actor,
        "PLANNING_NEED_RANK_OVERRIDE",
        metadata={"rank": rank, "reason": reason},
    )
    return need


@timed_transaction("planning.consolidation")
def consolidate_need_campaign(campaign: PlanningNeedCampaign, actor) -> PlanningNeedCampaign:
    lock_graph()
    campaign = (
        PlanningNeedCampaign.objects.select_for_update(of=("self",))
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    ensure_cycle_manager(actor, campaign.foundation.cycle, action="execute")
    if campaign.state != PlanningNeedCampaignState.CLOSED:
        raise ValidationError(gettext("The campaign must be closed before consolidation."))
    if campaign.needs.filter(state__in=[PlanningNeedState.SUBMITTED, PlanningNeedState.RETURNED]).exists():
        raise ValidationError(gettext("Solve all outstanding needs before consolidating."))
    criteria = _validate_criteria(campaign.foundation)
    accepted = list(
        campaign.needs.filter(state=PlanningNeedState.ACCEPTED).prefetch_related(
            Prefetch("scores", queryset=PlanningNeedScore.objects.select_related("criterion"))
        )
    )
    if not accepted:
        raise ValidationError(gettext("The inventory needs to have at least one accepted need."))
    unscored = sorted(need.code for need in accepted if len(need.scores.all()) != len(criteria))
    if unscored:
        raise ValidationError(
            gettext("These needs don't have all their scores yet: {value0}.").format(
                value0=", ".join(unscored)
            )
        )
    ordered = sorted(accepted, key=lambda item: (-item.weighted_score, item.code))
    manually_ranked = [
        need
        for need in ordered
        if need.manual_rank is not None and need.rank_override_reason not in automatic_rank_reasons()
    ]
    used_ranks = {need.manual_rank for need in manually_ranked}
    if len(used_ranks) != len(manually_ranked):
        raise ValidationError(gettext("Manual classification cannot repeat positions."))

    next_rank = 1
    for need in ordered:
        if need in manually_ranked:
            continue
        while next_rank in used_ranks:
            next_rank += 1
        need.manual_rank = next_rank
        need.rank_override_reason = AUTOMATIC_RANK_REASON
        need.save(update_fields=["manual_rank", "rank_override_reason", "updated_at"])
        used_ranks.add(next_rank)
        next_rank += 1
    campaign.state = PlanningNeedCampaignState.CONSOLIDATED
    campaign.save(update_fields=["state", "updated_at"])
    record_transition(campaign, actor, "PLANNING_NEEDS_CONSOLIDATE")
    return campaign


@transaction.atomic
def submit_inventory(foundation: PlanningFoundationRevision, actor, recorder) -> PlanningFoundationRevision:
    lock_graph()
    foundation = (
        PlanningFoundationRevision.objects.select_for_update(of=("self",))
        .select_related("cycle__inventory_body", "predecessor")
        .get(pk=foundation.pk)
    )
    ensure_cycle_manager(actor, foundation.cycle, action="publish")
    if foundation.state not in {
        PlanningFoundationState.DIAGNOSIS_DRAFT,
        PlanningFoundationState.INVENTORY_RETURNED,
    }:
        raise ValidationError(gettext("The diagnosis is not editable."))
    errors = inventory_issues(foundation)
    if errors:
        raise ValidationError(errors)
    # Resubmitting answers a return.
    settle_requests(request_subject(foundation))
    diagnosis_hash = _diagnosis_hash(foundation)
    if (
        foundation.predecessor_id
        and foundation.predecessor.preparation_hash == foundation.preparation_hash
        and foundation.predecessor.diagnosis_hash == diagnosis_hash
    ):
        previous = (
            foundation.predecessor.decisions.filter(
                gate=PlanningGate.NEEDS_INVENTORY, outcome=PlanningDecisionOutcome.APPROVED
            )
            .order_by("-created_at")
            .first()
            or foundation.predecessor.inventory_carried_from
        )
        if previous and previous.snapshot_hash == diagnosis_hash:
            foundation.diagnosis_hash = diagnosis_hash
            foundation.inventory_carried_from = previous
            foundation.state = PlanningFoundationState.READY
            foundation.save(update_fields=["diagnosis_hash", "inventory_carried_from", "state", "updated_at"])
            foundation.cycle.current_foundation = foundation
            foundation.cycle.save(update_fields=["current_foundation", "updated_at"])
            record_transition(foundation, actor, "PLANNING_INVENTORY_CARRY")
            return foundation
    _validate_decision_recorder(recorder, actor, foundation.cycle, foundation.cycle.inventory_body)
    foundation.diagnosis_hash = diagnosis_hash
    foundation.state = PlanningFoundationState.INVENTORY_REVIEW
    foundation.submitted_by = actor
    foundation.submitted_at = timezone.now()
    foundation.decision_recorder = recorder
    foundation.save(
        update_fields=[
            "diagnosis_hash",
            "state",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "updated_at",
        ]
    )
    notify(
        recorder,
        key=f"planning-inventory:{foundation.pk}:{foundation.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Inventory awaiting deliberation: {value0}"), value0=f"{foundation.cycle.code}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted the consolidated inventory."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=_planning_cycle_link(foundation.cycle_id, "needs", foundation=foundation),
        about=foundation,
    )
    record_transition(foundation, actor, "PLANNING_INVENTORY_SUBMIT", metadata={"recorder_id": recorder.pk})
    return foundation


@transaction.atomic
def decide_inventory(
    foundation: PlanningFoundationRevision,
    actor,
    *,
    outcome: str,
    reference: str,
    decided_on,
    opinion: str,
    upload=None,
    evidence_url: str = "",
) -> PlanningFoundationRevision:
    lock_graph()
    foundation = (
        PlanningFoundationRevision.objects.select_for_update(of=("self",))
        .select_related("cycle__inventory_body", "submitted_by", "decision_recorder")
        .get(pk=foundation.pk)
    )
    if foundation.state != PlanningFoundationState.INVENTORY_REVIEW:
        raise ValidationError(gettext("The inventory is not in deliberation."))
    if actor.pk != foundation.decision_recorder_id:
        raise ValidationError(gettext("Only the assigned decision recorder may record the deliberation."))
    _validate_decision_recorder(
        actor, foundation.submitted_by, foundation.cycle, foundation.cycle.inventory_body
    )
    current_hash = _diagnosis_hash(foundation)
    if current_hash != foundation.diagnosis_hash:
        raise ValidationError(gettext("The inventory was changed after submission."))
    decision = _create_decision(
        gate=PlanningGate.NEEDS_INVENTORY,
        target=foundation,
        body=foundation.cycle.inventory_body,
        outcome=outcome,
        reference=reference,
        decided_on=decided_on,
        opinion=opinion,
        submitted_by=foundation.submitted_by,
        recorded_by=actor,
        snapshot_hash=current_hash,
        upload=upload,
        evidence_url=evidence_url,
    )
    if outcome == PlanningDecisionOutcome.APPROVED:
        foundation.state = PlanningFoundationState.READY
        foundation.save(update_fields=["state", "updated_at"])
        foundation.cycle.current_foundation = foundation
        foundation.cycle.save(update_fields=["current_foundation", "updated_at"])
    else:
        foundation.state = PlanningFoundationState.INVENTORY_RETURNED
        foundation.save(update_fields=["state", "updated_at"])
        campaign = foundation.need_campaign
        campaign.state = PlanningNeedCampaignState.CLOSED
        campaign.save(update_fields=["state", "updated_at"])
    # Approved, the strategic plan's draft is what comes next (R9-PLAN-03).
    draft = (
        ICTPlanRevision.objects.filter(
            plan__cycle=foundation.cycle,
            plan__kind__in=[ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED],
            state__in=[ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED],
        ).first()
        if outcome == PlanningDecisionOutcome.APPROVED
        else None
    )
    notify(
        foundation.submitted_by,
        key=f"planning-inventory-decision:{decision.pk}",
        # One message per outcome: the participle agrees with the subject in every language.
        title=format_lazy(
            gettext_lazy("Inventory approved: {value0}")
            if outcome == PlanningDecisionOutcome.APPROVED
            else gettext_lazy("Inventory returned: {value0}"),
            value0=f"{foundation.cycle.code}",
        ),
        message=opinion,
        link=_planning_cycle_link(foundation.cycle_id, "overview", revision=draft)
        if draft
        else _planning_cycle_link(foundation.cycle_id, "needs", foundation=foundation),
        severity=(
            NotificationSeverity.INFO
            if outcome == PlanningDecisionOutcome.APPROVED
            else NotificationSeverity.WARNING
        ),
        about=None if outcome == PlanningDecisionOutcome.APPROVED else foundation,
    )
    record_transition(
        foundation, actor, f"PLANNING_INVENTORY_{outcome}", metadata={"decision_id": decision.pk}
    )
    return foundation


def _superseded_reference_issues(revision):
    errors = []
    for reference in PlanningStrategicReference.objects.filter(plan_revision=revision).select_related(
        "document_revision__document"
    ):
        if reference.document_revision.document.current_revision_id != reference.document_revision_id:
            errors.append(
                Issue(
                    gettext("Review the superseded strategic instrument %(reference)s.")
                    % {"reference": reference.reference},
                    section="strategy",
                )
            )
    return errors


def resource_limits_apply(revision):
    """Whether the revision assesses budget and capacity limits: its template requires them or it set some."""
    return (
        revision.plan.cycle.template.require_resource_envelopes or revision.planningresourceenvelopes.exists()
    )


def action_resource_issues(action):
    """What the resource limits require of one action, when its revision assesses them."""
    if not resource_limits_apply(action.plan_revision):
        return []
    issues = _action_limit_issues(action)
    if not action.execution_unit_id:
        # No unit, no limit to match; the revision's list asks for it in _action_issues, the action page here.
        issues.append(
            Issue(
                gettext("Select the executing unit for action %(code)s.") % {"code": action.code},
                url=reverse(
                    "management:planning-content-edit", args=["action", action.plan_revision_id, action.pk]
                ),
            )
        )
    return issues


def _action_limit_issues(action):
    revision = action.plan_revision
    errors = []
    if action.estimated_person_days is None:
        errors.append(
            Issue(
                gettext("Estimate the person-days required by action %(code)s.") % {"code": action.code},
                url=reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
            )
        )
    if not action.execution_unit_id:
        return errors  # _action_issues asks for the executing unit first
    years = {action.planned_start.year, *action.budget_items.values_list("fiscal_year", flat=True)}
    defined = set(
        PlanningResourceEnvelope.objects.filter(
            plan_revision=revision, unit_id=action.execution_unit_id, fiscal_year__in=years
        ).values_list("fiscal_year", flat=True)
    )
    # Each missing unit and year, linked to its limits form already filled in (R5-PLAN-02).
    for year in sorted(years - defined):
        errors.append(
            Issue(
                gettext("Define budget and capacity limits for %(unit)s · %(year)s (action %(code)s).")
                % {"unit": action.execution_unit, "year": year, "code": action.code},
                section="resources",
                url=reverse("management:planning-content-create", args=["resource-envelope", revision.pk])
                + "?"
                + urlencode({"unit": action.execution_unit_id, "fiscal_year": year}),
            )
        )
    return errors


def _resource_year_issues(revision):
    """Budget items and capacity envelopes checked again: an edit of the plan period may leave them outside."""
    errors = []
    rows = (
        *PlanningBudgetItem.objects.filter(plan_revision=revision).select_related("action", "appropriation"),
        *PlanningResourceEnvelope.objects.filter(plan_revision=revision).select_related("unit"),
    )
    for row in rows:
        row.plan_revision = revision
        try:
            row.clean()
        except ValidationError as exc:
            errors.extend(Issue(f"{row}: {message}", section="resources") for message in exc.messages)
    return errors


def _resource_limit_issues(revision):
    errors = []
    if resource_limits_apply(revision):
        if PlanningBudgetItem.objects.filter(plan_revision=revision, action__isnull=True).exists():
            errors.append(
                Issue(
                    gettext("Allocate every budget item to an action before assessing resource limits."),
                    section="resources",
                )
            )
        for action in revision.planningactions.all():
            errors += _action_limit_issues(action)
        if any(row["overcommitted"] for row in resource_position(revision)):
            errors.append(
                Issue(
                    gettext("Resolve budget or capacity overcommitments before approval."),
                    section="resources",
                    anchor="resource-position",
                )
            )
    return errors


def _stale_commitment_issues(revision):
    errors = []
    stale_commitments = PlanningIndicatorCommitment.objects.filter(plan_revision=revision).exclude(
        definition_hash=F("indicator__definition_hash")
    )
    if stale_commitments.exists():
        codes = ", ".join(
            stale_commitments.order_by("indicator__code").values_list("indicator__code", flat=True)
        )
        errors.append(
            Issue(
                gettext(
                    "Accept the current definition of the indicators before submitting the plan: {value0}."
                ).format(value0=f"{codes}"),
                section="strategy",
            )
        )
    return errors


def _source_document_issues(revision):
    errors = []
    try:
        source_revision_ids = _validate_current_guiding_documents(revision.foundation)
    except ValidationError as exc:
        errors.extend(Issue(message, section="preparation") for message in exc.messages)
        source_revision_ids = set(
            PlanningGuidingDocument.objects.filter(foundation=revision.foundation).values_list(
                "document_revision_id", flat=True
            )
        )
    try:
        _validate_inventory_alignments(revision.foundation, source_revision_ids)
    except ValidationError as exc:
        errors.extend(Issue(message, section="needs") for message in exc.messages)
    return errors, source_revision_ids


def _strategic_objective_issues(revision, source_revision_ids, *, lock_objectives):
    errors = []
    objectives = ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision)
    if not objectives.exists():
        errors.append(
            Issue(
                gettext("List at least one strategic IT objective."),
                section="strategy",
            )
        )
    for objective in objectives:
        alignments = ICTObjectiveAlignment.objects.filter(ict_objective_version=objective).select_related(
            "institutional_objective_version"
        )
        if not alignments.exists():
            errors.append(
                Issue(
                    gettext(
                        "The IT strategic objective {value0} shall be derived from at least one organizational objective."
                    ).format(value0=f"{objective.code}"),
                    section="strategy",
                )
            )
        if any(
            item.institutional_objective_version.document_revision_id not in source_revision_ids
            or not item.contribution.strip()
            for item in alignments
        ):
            errors.append(
                Issue(
                    gettext(
                        "The IT strategic objective {value0} has external alignment to the cycle or no contribution."
                    ).format(value0=f"{objective.code}"),
                    section="strategy",
                )
            )
    without_indicator = objectives.exclude(
        pk__in=PlanningIndicatorCommitment.objects.filter(plan_revision=revision).values("objective_id")
    )
    if without_indicator.exists():
        errors.append(
            Issue(
                gettext("Each IT strategic objective shall have at least one indicator."),
                section="strategy",
            )
        )
    try:
        _validate_objective_version_overlaps(revision, lock=lock_objectives)
    except ValidationError as exc:
        errors.extend(Issue(message, section="strategy") for message in exc.messages)
    return errors


def _baseline_issues(revision):
    errors = []
    for item in PlanningIndicatorCommitment.objects.filter(
        plan_revision=revision, baseline_value__isnull=True
    ).select_related("indicator"):
        errors.append(
            Issue(
                gettext("Record the reference value of indicator %(code)s to measure progress.")
                % {"code": item.indicator.code},
                section="strategy",
            )
        )
    return errors


def _tactical_objective_issues(revision):
    errors = []
    tactical_objectives = PlanningTacticalObjective.objects.filter(plan_revision=revision).select_related(
        "strategic_objective"
    )
    strategic_revision_id = revision.strategic_plan_revision_id or revision.pk
    for objective in tactical_objectives:
        if objective.strategic_objective.plan_revision_id != strategic_revision_id:
            errors.append(
                Issue(
                    gettext("Tactical objective %(code)s refers to an invalid IT strategic objective.")
                    % {"code": objective.code},
                    section="strategy",
                )
            )
    for objective in PlanningOperationalObjective.objects.filter(plan_revision=revision).select_related(
        "tactical_objective"
    ):
        if (
            objective.program_id
            and not objective.tactical_objective.programs.filter(pk=objective.program_id).exists()
        ):
            errors.append(
                Issue(
                    gettext(
                        "The program of operational objective %(code)s must be one of its tactical objective's."
                    )
                    % {"code": objective.code},
                    section="strategy",
                )
            )
    return errors


def _goal_issues(revision):
    errors = []
    for goal in PlanningGoal.objects.filter(plan_revision=revision):
        if not goal.indicator_commitments.exists():
            errors.append(
                Issue(
                    gettext("Link an indicator, target value and deadline to goal %(code)s.")
                    % {"code": goal.code},
                    section="actions",
                    url=reverse("management:planning-content-edit", args=["goal", revision.pk, goal.pk]),
                )
            )
        elif goal.indicator_commitments.exclude(**goal.commitment_parent).exists():
            errors.append(
                Issue(
                    gettext("Goal %(code)s must use indicators of its own objective.") % {"code": goal.code},
                    section="actions",
                )
            )
    return errors


def _action_issues(revision):
    errors = []
    actions = PlanningAction.objects.filter(plan_revision=revision)
    covered_need_ids = set()
    for action in actions:
        try:
            action.clean()
        except ValidationError as exc:
            errors.extend(Issue(message, section="actions") for message in exc.messages)
        if not action.execution_unit_id:
            errors.append(
                Issue(
                    gettext("Select the executing unit for action %(code)s.") % {"code": action.code},
                    section="actions",
                )
            )
        if not action.needs.exists():
            errors.append(
                Issue(
                    gettext("Action {value0} is not linked to a need.").format(value0=f"{action.code}"),
                    section="actions",
                )
            )
        invalid_need = action.needs.exclude(
            campaign__foundation=revision.foundation, state=PlanningNeedState.ACCEPTED
        )
        if invalid_need.exists():
            errors.append(
                Issue(
                    gettext("The action {value0} refers to an invalid need.").format(value0=f"{action.code}"),
                    section="actions",
                )
            )
        strategic_objective = action.strategic_objective
        objective_oei_ids = (
            set(
                strategic_objective.institutional_alignments.values_list(
                    "institutional_objective_version_id", flat=True
                )
            )
            if strategic_objective
            else set()
        )
        for goal in action.contributing_goals.all():
            source = (
                goal.strategic_objective
                if goal.strategic_objective_id
                else goal.tactical_objective.strategic_objective
                if goal.tactical_objective_id
                else goal.operational_objective.tactical_objective.strategic_objective
            )
            objective_oei_ids.update(
                source.institutional_alignments.values_list("institutional_objective_version_id", flat=True)
            )
        aligned_need_found = action.needs.exists()
        for need in action.needs.all():
            covered_need_ids.add(need.pk)
            need_oei_ids = set(
                need.institutional_alignments.values_list("institutional_objective_version_id", flat=True)
            )
            aligned_need_found = aligned_need_found and bool(objective_oei_ids & need_oei_ids)
        if not aligned_need_found:
            errors.append(
                Issue(
                    gettext(
                        "The {value0} action needs to cover a need with a common organizational goal with its IT strategic goal."
                    ).format(value0=f"{action.code}"),
                    section="actions",
                )
            )
    return errors, covered_need_ids


def _personnel_issues(revision, covered_need_ids):
    errors = []
    for personnel_action in PlanningPersonnelAction.objects.filter(plan_revision=revision):
        linked = personnel_action.needs.all()
        covered_need_ids.update(linked.values_list("pk", flat=True))
        if linked.exclude(
            campaign__foundation=revision.foundation,
            state=PlanningNeedState.ACCEPTED,
            category=PlanningNeedCategory.PERSONNEL,
        ).exists():
            errors.append(
                Issue(
                    gettext(
                        "The personnel action {value0} must only meet accepted IT staff needs of this plan."
                    ).format(value0=f"{personnel_action.code}"),
                    section="resources",
                )
            )
    return errors


def _need_disposition_issues(revision, covered_need_ids):
    errors = []
    accepted_need_ids = set(
        PlanningNeed.objects.filter(
            campaign__foundation=revision.foundation,
            state=PlanningNeedState.ACCEPTED,
        ).values_list("pk", flat=True)
    )
    dispositions = {
        item.need_id: item for item in PlanningNeedDisposition.objects.filter(plan_revision=revision)
    }
    # Needs of a solution the strategic plan chose and this tactical draft may detail (derivable_solutions):
    # detailing it there is the way to include them (R7-PLAN-05).
    derivable = set()
    if revision.plan.kind == ICTPlanKind.TACTICAL and revision.strategic_plan_revision_id:
        derivable = set(
            PlanningSolution.objects.filter(
                plan_revision=revision.strategic_plan_revision_id, state="SELECTED"
            )
            .exclude(code__in=PlanningSolution.objects.filter(plan_revision=revision).values("code"))
            .values_list("needs__unit_id", "needs__code")
        )
    for need in PlanningNeed.objects.filter(pk__in=accepted_need_ids):
        decision = dispositions.get(need.pk)
        pending = decision is None or decision.state == PlanningNeedDispositionState.PENDING
        if pending and need.pk in covered_need_ids:
            # Covering a need with an action includes it; only uncovered needs need a decision.
            continue
        if pending:
            detail = (need.unit_id, need.code) in derivable
            errors.append(
                Issue(
                    gettext("Define the destination of the need {value0}: include or postpone.").format(
                        value0=f"{need.code}"
                    ),
                    section="solutions" if detail else "actions",
                    anchor="strategic-solutions" if detail else None,
                )
            )
        elif decision.state == PlanningNeedDispositionState.INCLUDED and need.pk not in covered_need_ids:
            errors.append(
                Issue(
                    gettext("The need included {value0} must be covered by at least one action.").format(
                        value0=f"{need.code}"
                    ),
                    section="actions",
                )
            )
        elif decision.state == PlanningNeedDispositionState.DEFERRED:
            if not decision.reason.strip():
                errors.append(
                    Issue(
                        gettext("Justify the delay of {value0}.").format(value0=f"{need.code}"),
                        section="actions",
                    )
                )
            if need.pk in covered_need_ids:
                errors.append(
                    Issue(
                        gettext(
                            "The need postponed {value0} is linked to an action; include it in the plan or remove the link."
                        ).format(value0=f"{need.code}"),
                        section="actions",
                    )
                )
    return errors


def _resource_declaration_issues(revision):
    errors = []
    for model, reason, label in (
        (PlanningPersonnelAction, revision.no_personnel_reason, gettext("personnel")),
        (PlanningBudgetItem, revision.no_budget_reason, gettext("budget")),
    ):
        has_items = model.objects.filter(plan_revision=revision).exists()
        if not has_items and not reason.strip():
            errors.append(
                Issue(
                    gettext("Fill out the {value0} plan or justify the lack of additional forecast.").format(
                        value0=f"{label}"
                    ),
                    section="resources",
                )
            )
        if has_items and reason.strip():
            errors.append(
                Issue(
                    gettext("Remove the declaration of absence of {value0} or conflicting items.").format(
                        value0=f"{label}"
                    ),
                    section="resources",
                )
            )
    unclassified = sorted(
        f"{item.action.code if item.action_id else item.category} ({item.fiscal_year})"
        for item in PlanningBudgetItem.objects.filter(
            plan_revision=revision, expense_nature=""
        ).select_related("action")
    )
    if unclassified:
        errors.append(
            Issue(
                gettext("Enter the expense category of the budget items: {value0}.").format(
                    value0=", ".join(unclassified)
                ),
                section="resources",
            )
        )
    required = (
        (PlanningCriticalSuccessFactor, gettext("Add at least one critical success factor.")),
        (PlanningRisk, gettext("Add at least one risk to the risk plan.")),
    )
    for model, message in required:
        if not model.objects.filter(plan_revision=revision).exists():
            errors.append(Issue(message, section="resources"))
    return errors


def _tactical_issues(revision):
    errors = _tactical_objective_issues(revision)
    if not PlanningAction.objects.filter(plan_revision=revision).exists():
        errors.append(Issue(gettext("List at least one aligned action."), section="actions"))
    errors += _goal_issues(revision)
    action_errors, covered_need_ids = _action_issues(revision)
    errors += action_errors
    # Personnel actions also cover needs; the dispositions check sees both.
    errors += _personnel_issues(revision, covered_need_ids)
    errors += _need_disposition_issues(revision, covered_need_ids)
    errors += _resource_declaration_issues(revision)
    errors += _strategic_window_issues(revision)
    return errors


def strategic_window_overruns(start, end, macro) -> list[str]:
    """The dates of a tactical action outside the window of the strategic action authorizing it (R5-PLAN-03)."""
    return [
        name
        for name, outside in (
            ("planned_start", start is not None and start < macro.planned_start),
            ("planned_end", end is not None and end > macro.planned_end),
        )
        if outside
    ]


def strategic_draft(plan):
    """The revision of the strategic ``plan`` in preparation, if any (R7-PLAN-05)."""
    return (
        plan.revisions.filter(state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"])
        .order_by("-revision")
        .first()
    )


def strategic_draft_copy(macro):
    """The strategic revision in preparation and its copy of ``macro`` (the same lineage), each None when
    absent: approving that draft moves the window a tactical action is held to (R11-PLAN-01)."""
    draft = strategic_draft(macro.plan_revision.plan)
    if draft is None:
        return None, None
    return draft, PlanningAction.objects.filter(
        plan_revision=draft, pk__in=successor_action_ids({macro.pk})
    ).first()


def _strategic_window_issues(revision):
    """A tactical action runs within the window of the strategic action that authorizes it (R5-PLAN-03)."""
    errors = []
    awaits_draft = False
    for action in PlanningAction.objects.filter(
        plan_revision=revision, strategic_action__isnull=False
    ).select_related("strategic_action"):
        macro = action.strategic_action
        url = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
        values = {"code": action.code, "strategic": macro.code}
        overruns = strategic_window_overruns(action.planned_start, action.planned_end, macro)
        if overruns:
            _, copy = strategic_draft_copy(macro)
            if copy is not None and not strategic_window_overruns(
                action.planned_start, action.planned_end, copy
            ):
                # The strategic draft moves the window to fit, as the form accepted: approving it is all that
                # is left, not adjusting the dates (R12-PLAN-02).
                awaits_draft = True
                continue
        if "planned_start" in overruns:
            errors.append(
                Issue(
                    gettext(
                        "%(code)s starts before the strategic action %(strategic)s (%(date)s): "
                        "revise the strategic plan or adjust the dates."
                    )
                    % {**values, "date": localized_date(macro.planned_start)},
                    url=url,
                )
            )
        if "planned_end" in overruns:
            errors.append(
                Issue(
                    gettext(
                        "%(code)s ends after the strategic action %(strategic)s (%(date)s): "
                        "revise the strategic plan or adjust the dates."
                    )
                    % {**values, "date": localized_date(macro.planned_end)},
                    url=url,
                )
            )
    if errors or awaits_draft:
        from governance.services.planning_workspace import cycle_url

        # Widening a strategic window takes a revision of the strategic plan: lead there too (R6-PLAN-04),
        # or to the one already in progress (R7-PLAN-05).
        strategic_plan = revision.strategic_plan_revision.plan
        draft = strategic_draft(strategic_plan)
        errors.append(
            Issue(
                gettext("Approve strategic revision %(n)s in preparation first.") % {"n": draft.revision},
                url=cycle_url(strategic_plan.cycle, "overview", revision=draft),
            )
            if draft
            else Issue(
                gettext("To move a strategic action's window, revise the strategic plan %(plan)s first.")
                % {"plan": strategic_plan.code},
                url=cycle_url(strategic_plan.cycle, "overview", plan=strategic_plan),
            )
        )
    return errors


def plan_content_issues(
    revision: ICTPlanRevision,
    *,
    lock_objectives: bool = False,
) -> list[str]:
    errors = pdca.planning_issues(revision) + planning_assurance.plan_issues(revision)
    errors += _superseded_reference_issues(revision)
    errors += _resource_limit_issues(revision)
    errors += _resource_year_issues(revision)
    kind = revision.plan.kind
    if revision.origin == ICTPlanOrigin.LEGACY:
        return errors
    if revision.foundation.state != PlanningFoundationState.READY:
        errors.append(Issue(gettext("The planning base should be approved."), section="approvals"))
    errors += _stale_commitment_issues(revision)
    document_errors, source_revision_ids = _source_document_issues(revision)
    errors += document_errors
    if kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}:
        errors += _strategic_objective_issues(revision, source_revision_ids, lock_objectives=lock_objectives)
    errors += _baseline_issues(revision)
    if kind in {ICTPlanKind.TACTICAL, ICTPlanKind.CONSOLIDATED}:
        errors += _tactical_issues(revision)
    # One entry per problem, the first (linked) one kept: a goal's solution and its plan both ask for it.
    return list(dict.fromkeys(errors))


def _validate_plan_content(revision, *, lock_objectives=False):
    errors = plan_content_issues(revision, lock_objectives=lock_objectives)
    if errors:
        raise ValidationError(errors)


def _validate_objective_version_overlaps(
    revision: ICTPlanRevision,
    *,
    lock: bool = False,
) -> None:
    versions = list(
        ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision).select_related("objective")
    )
    objective_ids = [item.objective_id for item in versions]
    if lock and objective_ids:
        list(
            ICTStrategicObjective.objects.select_for_update()
            .filter(pk__in=objective_ids)
            .values_list("pk", flat=True)
        )
    for version in versions:
        conflict = (
            ICTStrategicObjectiveVersion.objects.filter(
                objective_id=version.objective_id,
                plan_revision__state__in=[
                    ICTPlanRevisionState.APPROVED,
                    ICTPlanRevisionState.SUPERSEDED,
                ],
                start_date__lte=version.target_date,
                target_date__gte=version.start_date,
            )
            .exclude(plan_revision__plan_id=revision.plan_id)
            .select_related("plan_revision__plan")
            .first()
        )
        if conflict:
            raise ValidationError(
                gettext("The target {value0} already has overlapping definition in plan {value1}.").format(
                    value0=f"{version.objective.code}", value1=f"{conflict.plan_revision.plan.code}"
                )
            )


def _queue_plan_artifacts(revision: ICTPlanRevision) -> None:
    for kind in [PlanningArtifactKind.GENERATED_INTERNAL, PlanningArtifactKind.GENERATED_PUBLIC]:
        PlanningArtifact.objects.get_or_create(
            plan_revision=revision,
            kind=kind,
            defaults={"state": PlanningArtifactState.PENDING},
        )
    BackgroundJob.enqueue(
        "planning.generate_artifacts",
        {"plan_revision_id": str(revision.pk)},
        unique_key=f"planning-artifacts:{revision.pk}:{revision.content_hash}",
        priority=55,
    )


def _supersede_approved_plan_revisions(plan: ICTPlan) -> None:
    revisions = ICTPlanRevision.objects.filter(
        plan=plan,
        state=ICTPlanRevisionState.APPROVED,
    )
    revision_ids = list(revisions.values_list("pk", flat=True))
    if not revision_ids:
        return
    cancelled_period_ids = list(
        PlanningMonitoringPeriod.objects.filter(
            plan_revision_id__in=revision_ids,
            state__in=[
                PlanningMonitoringState.OPEN,
                PlanningMonitoringState.REVIEW,
                PlanningMonitoringState.RETURNED,
            ],
        ).values_list("pk", flat=True)
    )
    PlanningMonitoringPeriod.objects.filter(
        pk__in=cancelled_period_ids,
    ).update(
        state=PlanningMonitoringState.CANCELLED,
        updated_at=timezone.now(),
    )
    IndicatorMeasurement.objects.filter(
        source_monitoring_period_id__in=cancelled_period_ids,
        state__in=[
            MeasurementState.DRAFT,
            MeasurementState.REVIEW,
            MeasurementState.RETURNED,
        ],
    ).update(state=MeasurementState.CANCELLED, updated_at=timezone.now())
    revisions.update(
        state=ICTPlanRevisionState.SUPERSEDED,
        updated_at=timezone.now(),
    )
    # The bulk .update() calls above skip signals, so tasks derived from the
    # superseded periods/measurements can go stale; enqueue the existing periodic
    # reconciliation job so they catch up without waiting for the daily schedule.
    BackgroundJob.enqueue(
        "work.reconcile",
        # Keyed per superseded revision: the daily key may already be spent.
        unique_key=f"work-reconcile:supersede:{revision_ids[0]}",
        priority=44,
    )


def _lineage_actions(revision):
    """Each action of ``revision`` keyed by itself and by every earlier version of it."""
    actions = {action.pk: action for action in PlanningAction.objects.filter(plan_revision=revision)}
    return {pk: actions[current] for pk, current in revision_lineage_map(revision).items()}


def strategy_match(revision):
    """Lookups from an earlier revision of the strategic plan into ``revision``: objectives by lineage,
    macro-actions by any earlier version of them, goals (no lineage) by the objective's lineage plus the code."""
    return (
        {
            item.objective_id: item
            for item in ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision)
        },
        _lineage_actions(revision),
        {
            (goal.strategic_objective.objective_id, goal.code): goal
            for goal in PlanningGoal.objects.filter(
                plan_revision=revision, strategic_objective__isnull=False
            ).select_related("strategic_objective")
        },
    )


def _strategy_links(tactical_revision, match):
    """What ``tactical_revision`` takes from the strategic revision it follows, led by the codes of those
    without a counterpart in ``match`` (``strategy_match``)."""
    objective_by_id, macro_actions, strategic_goals = match
    source_id = tactical_revision.strategic_plan_revision_id
    tactical_objectives = [
        item
        for item in PlanningTacticalObjective.objects.filter(plan_revision=tactical_revision).select_related(
            "strategic_objective__objective"
        )
        if item.strategic_objective.plan_revision_id == source_id
    ]
    missing = {
        item.strategic_objective.code
        for item in tactical_objectives
        if item.strategic_objective.objective_id not in objective_by_id
    }
    actions = list(
        PlanningAction.objects.filter(
            plan_revision=tactical_revision, strategic_action__isnull=False
        ).select_related("strategic_action")
    )
    direct_actions = list(
        PlanningAction.objects.filter(
            plan_revision=tactical_revision, objective__isnull=False
        ).select_related("objective", "goal")
    )
    missing |= {
        action.objective.code
        for action in direct_actions
        if action.objective.objective_id not in objective_by_id
    }
    missing |= {
        action.goal.code
        for action in direct_actions
        if action.goal_id and (action.objective.objective_id, action.goal.code) not in strategic_goals
    }
    # Solutions and additional goals may name the strategic revision's goals too: the revision copy
    # maps them by the same key, so the draft keeps its choices (R6-PLAN-01).
    goal_links = [
        (manager, list(manager.select_related("strategic_objective")))
        for manager in [
            *(item.goals for item in PlanningSolution.objects.filter(plan_revision=tactical_revision)),
            *(
                item.contributing_goals
                for item in PlanningAction.objects.filter(plan_revision=tactical_revision)
            ),
        ]
    ]
    missing |= {
        goal.code
        for _, goals in goal_links
        for goal in goals
        if goal.plan_revision_id == source_id
        and (goal.strategic_objective.objective_id, goal.code) not in strategic_goals
    }
    missing |= {
        action.strategic_action.code for action in actions if action.strategic_action_id not in macro_actions
    }
    return missing, actions, direct_actions, tactical_objectives, goal_links


def tactical_holds(tactical_revision, revision, match=None):
    """Whether the in-force ``tactical_revision`` stays in force once the strategic ``revision`` is approved,
    until its own successor is: the new strategy keeps its period and every objective, goal and macro-action
    it names, each of its actions within the macro-action's window and its allocations within the
    macro-action's budget per year (user decision, 2026-10-13). ``match`` is ``strategy_match(revision)``."""
    if not (
        revision.start_date <= tactical_revision.start_date
        and tactical_revision.end_date <= revision.end_date
    ):
        return False
    match = match or strategy_match(revision)
    macro_actions = match[1]
    missing, actions, *_ = _strategy_links(tactical_revision, match)
    if missing or any(
        strategic_window_overruns(
            action.planned_start, action.planned_end, macro_actions[action.strategic_action_id]
        )
        for action in actions
    ):
        return False
    # ponytail: its own allocations only; other tactical plans drawing on the same macro-action are checked when
    # their next revision is submitted (strategic_budget_issues).
    allocated = {}
    for item in PlanningBudgetItem.objects.filter(
        plan_revision=tactical_revision, action__strategic_action__isnull=False
    ).select_related("action"):
        key = (macro_actions[item.action.strategic_action_id].pk, item.fiscal_year)
        allocated[key] = allocated.get(key, Decimal(0)) + item.planned_amount
    authorized = {
        (row["action_id"], row["fiscal_year"]): row["total"]
        for row in PlanningBudgetItem.objects.filter(plan_revision=revision, action__isnull=False)
        .values("action_id", "fiscal_year")
        .annotate(total=Sum("planned_amount"))
    }
    return all(amount <= authorized.get(key, Decimal(0)) for key, amount in allocated.items())


def _retarget_dependent_tactical(
    revision: ICTPlanRevision,
    actor,
    *,
    carry_unchanged: bool = False,
) -> None:
    if revision.plan.kind != ICTPlanKind.STRATEGIC or not revision.predecessor_id:
        return
    lock_graph()
    submitted_tactical_revisions = list(
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan", "submitted_by")
        .filter(
            plan__cycle=revision.plan.cycle,
            plan__kind=ICTPlanKind.TACTICAL,
            strategic_plan_revision=revision.predecessor,
            state__in=[ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW],
        )
    )
    if submitted_tactical_revisions:
        returned_at = timezone.now()
        ICTPlanRevision.objects.filter(pk__in=[item.pk for item in submitted_tactical_revisions]).update(
            state=ICTPlanRevisionState.RETURNED,
            updated_at=returned_at,
        )
        for tactical_revision in submitted_tactical_revisions:
            tactical_revision.state = ICTPlanRevisionState.RETURNED
            # Its deliberation is off: only the realignment remains, asked below.
            settle_requests(request_subject(tactical_revision))
            notify(
                tactical_revision.submitted_by or revision.plan.cycle.owner,
                key=f"planning-tactical-returned-for-strategic:{tactical_revision.pk}:{revision.pk}",
                title=format_lazy(
                    gettext_lazy("Tactical IT plan returned for realignment: {value0}"),
                    value0=f"{tactical_revision.plan.code}",
                ),
                message=(
                    gettext_lazy(
                        "A new review of the IT strategic plan has been approved. Review the strategic alignment and re-submit the draft of the IT tactical plan."
                    )
                ),
                link=_planning_cycle_link(revision.plan.cycle_id, "actions", revision=tactical_revision),
                severity=NotificationSeverity.WARNING,
                about=tactical_revision,
            )
            record_transition(
                tactical_revision,
                actor,
                "PLANNING_TACTICAL_RETURN_FOR_STRATEGIC_REVISION",
                metadata={"strategic_revision_id": str(revision.pk)},
            )
    open_tactical_revisions = list(
        ICTPlanRevision.objects.filter(
            plan__cycle=revision.plan.cycle,
            plan__kind=ICTPlanKind.TACTICAL,
            strategic_plan_revision=revision.predecessor,
            state__in=[ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED],
            start_date__gte=revision.start_date,
            end_date__lte=revision.end_date,
        )
    )
    match = strategy_match(revision)
    objective_by_id, macro_actions, strategic_goals = match
    retargeted_tactical_revisions = []
    for tactical_revision in open_tactical_revisions:
        missing, actions, direct_actions, tactical_objectives, goal_links = _strategy_links(
            tactical_revision, match
        )
        if missing:
            missing_codes = ", ".join(sorted(missing))
            notify(
                revision.plan.cycle.owner,
                key=f"planning-tactical-retarget-failed:{tactical_revision.pk}:{revision.pk}",
                title=format_lazy(
                    gettext_lazy("Tactical IT plan requires alignment correction: {value0}"),
                    value0=f"{tactical_revision.plan.code}",
                ),
                message=(
                    format_lazy(
                        gettext_lazy(
                            "The new revision of the IT strategic plan has no correspondence for: {value0}."
                        ),
                        value0=f"{missing_codes}",
                    )
                ),
                link=_planning_cycle_link(revision.plan.cycle_id, "strategy", revision=revision),
                severity=NotificationSeverity.WARNING,
                about=tactical_revision,
            )
            continue
        tactical_revision.strategic_plan_revision = revision
        tactical_revision.save(update_fields=["strategic_plan_revision", "updated_at"])
        for action in actions:
            replacement = macro_actions[action.strategic_action_id]
            PlanningAction.objects.filter(pk=action.pk).update(strategic_action=replacement)
        for direct_action in direct_actions:
            PlanningAction.objects.filter(pk=direct_action.pk).update(
                objective=objective_by_id[direct_action.objective.objective_id],
                goal=(
                    strategic_goals[(direct_action.objective.objective_id, direct_action.goal.code)]
                    if direct_action.goal_id
                    else None
                ),
                updated_at=timezone.now(),
            )
        for item in tactical_objectives:
            PlanningTacticalObjective.objects.filter(pk=item.pk).update(
                strategic_objective=objective_by_id[item.strategic_objective.objective_id],
                updated_at=timezone.now(),
            )
        for manager, goals in goal_links:
            if any(goal.plan_revision_id == revision.predecessor_id for goal in goals):
                manager.set(
                    strategic_goals[(goal.strategic_objective.objective_id, goal.code)]
                    if goal.plan_revision_id == revision.predecessor_id
                    else goal
                    for goal in goals
                )
        retargeted_tactical_revisions.append(tactical_revision)

    invalidated_plan_ids: list = []
    dependent_plans = (
        ICTPlan.objects.filter(
            cycle=revision.plan.cycle,
            kind=ICTPlanKind.TACTICAL,
            current_revision__strategic_plan_revision__plan=revision.plan,
        )
        .exclude(current_revision__strategic_plan_revision=revision)
        .select_related("current_revision")
    )
    for tactical_plan in dependent_plans:
        if tactical_holds(tactical_plan.current_revision, revision, match):
            continue
        _supersede_approved_plan_revisions(tactical_plan)
        tactical_plan.current_revision = None
        tactical_plan.save(update_fields=["current_revision", "updated_at"])
        invalidated_plan_ids.append(tactical_plan.pk)

    if carry_unchanged:
        for tactical_revision in retargeted_tactical_revisions:
            if (
                tactical_revision.predecessor_id
                and tactical_revision.predecessor.content_hash == _plan_content_hash(tactical_revision)
                and _approval_reuse_decisions(tactical_revision.predecessor)
                # As on submission: what the hash leaves out (appropriation balances, indicator freshness)
                # still has to hold.
                and not plan_content_issues(tactical_revision, lock_objectives=True)
            ):
                _carry_plan_approval(tactical_revision, actor)

    for tactical_plan in ICTPlan.objects.filter(pk__in=invalidated_plan_ids, current_revision__isnull=True):
        notify(
            revision.plan.cycle.owner,
            key=f"planning-tactical-invalidated:{tactical_plan.pk}:{revision.pk}",
            title=format_lazy(
                gettext_lazy("Tactical IT plan requires review: {value0}"), value0=f"{tactical_plan.code}"
            ),
            message=(
                gettext_lazy(
                    "The approval of a new revision of the IT strategic plan has invalidated the alignment of the current IT tactical plan."
                )
            ),
            link=reverse("management:planning-tactical-detail", args=[tactical_plan.pk]),
            severity=NotificationSeverity.WARNING,
            about=tactical_plan,
        )


def _approval_reuse_decisions(predecessor):
    carried = (
        predecessor.approval_carried_from
        or predecessor.decisions.filter(
            gate=PlanningGate.FINAL_DRAFT,
            outcome=PlanningDecisionOutcome.APPROVED,
        )
        .order_by("-created_at")
        .first()
    )
    if carried is None:
        return None
    committee = predecessor.decisions.filter(
        gate=PlanningGate.COMMITTEE_APPRAISAL,
        outcome=PlanningDecisionOutcome.APPROVED,
        snapshot_hash=predecessor.content_hash,
    ).first()
    if not committee or carried.snapshot_hash != predecessor.content_hash:
        return None
    return committee, carried


def _carry_plan_approval(revision: ICTPlanRevision, actor) -> ICTPlanRevision:
    predecessor = revision.predecessor
    decisions = _approval_reuse_decisions(predecessor)
    if decisions is None:
        raise ValidationError(gettext("Both equivalent deliberations must be proven before reuse."))
    committee, carried = decisions
    for decision in (committee, carried):
        _clone_row(decision, plan_revision_id=revision.pk)
    _validate_objective_version_overlaps(revision, lock=True)
    restricted_payload = plan_payload(revision)
    internal = plan_payload(revision, restricted=False)
    public = plan_payload(revision, public=True)
    revision.snapshot = _json_ready(
        {
            "restricted": restricted_payload,
            "internal": internal,
            "public": public,
        }
    )
    revision.content_hash = _plan_content_hash(revision)
    revision.snapshot_sha256 = _hash(revision.snapshot)
    revision.approval_carried_from = carried
    revision.state = ICTPlanRevisionState.APPROVED
    revision.approved_by = predecessor.approved_by
    revision.approved_at = timezone.now()
    _supersede_approved_plan_revisions(revision.plan)
    revision.save(
        update_fields=[
            "snapshot",
            "content_hash",
            "snapshot_sha256",
            "approval_carried_from",
            "state",
            "approved_by",
            "approved_at",
            "updated_at",
        ]
    )
    revision.plan.current_revision = revision
    revision.plan.save(update_fields=["current_revision", "updated_at"])
    _retarget_dependent_tactical(revision, actor, carry_unchanged=True)
    _queue_plan_artifacts(revision)
    create_monitoring_periods(revision)
    mark_plan_demands(revision)
    # What an approval answers, a reused one answers too.
    _announce_action_windows(revision)
    from governance.services.risk_planning import settle_coverage_requests

    settle_coverage_requests()
    record_transition(
        revision,
        actor,
        "PLANNING_PLAN_APPROVAL_CARRY",
        metadata={"decision_id": str(carried.pk)},
    )
    return revision


@transaction.atomic
def submit_plan_revision(revision: ICTPlanRevision, actor, recorder) -> ICTPlanRevision:
    from governance.services import architecture

    architecture.lock()
    lock_graph()
    revision = (
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan__cycle__final_body", "foundation", "predecessor")
        .get(pk=revision.pk)
    )
    ensure_cycle_manager(actor, revision.plan.cycle, action="publish")
    if revision.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
        raise ValidationError(gettext("The revision of the plan is not editable."))
    # Nothing of this plan is in deliberation: a plan a race left on an old body catches up before
    # the draft is asked to be decided by it.
    follow_cycle_final_body(revision.plan)
    pdca.lock_management_definitions(revision)
    lock_plan_demands(revision)
    _validate_plan_content(revision, lock_objectives=True)
    # Resubmitting answers a return, and a tactical plan's request to review its alignment.
    settle_requests(request_subject(revision))
    settle_requests(request_subject(revision.plan))
    current_hash = _plan_content_hash(revision)
    if (
        revision.predecessor_id
        and revision.predecessor.content_hash == current_hash
        and _approval_reuse_decisions(revision.predecessor)
    ):
        return _carry_plan_approval(revision, actor)
    _validate_decision_recorder(recorder, actor, revision.plan.cycle, revision.plan.cycle.appraisal_body)
    # Both stages need someone to decide: refuse now rather than after the committee appraised it.
    if final_stage_recorder(revision, actor, recorder) is None:
        raise ValidationError(final_body_message(revision.plan))
    revision.snapshot = _json_ready(
        {
            "restricted": plan_payload(revision),
            "internal": plan_payload(revision, restricted=False),
            "public": plan_payload(revision, public=True),
        }
    )
    revision.snapshot_sha256 = _hash(revision.snapshot)
    revision.content_hash = current_hash
    revision.state = ICTPlanRevisionState.APPRAISAL
    revision.submitted_by = actor
    revision.submitted_at = timezone.now()
    revision.decision_recorder = recorder
    revision.save(
        update_fields=[
            "content_hash",
            "snapshot",
            "snapshot_sha256",
            "state",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "updated_at",
        ]
    )
    notify(
        recorder,
        key=f"planning-plan-submit:{revision.pk}:{revision.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Draft awaiting deliberation: {value0}"),
            value0=format_lazy("{} · {}", revision.plan.code, PlanningGate.COMMITTEE_APPRAISAL.label),
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted revision {value1}."),
            value0=actor.get_full_name() or actor.get_username(),
            value1=f"{revision.revision}",
        ),
        link=_planning_cycle_link(revision.plan.cycle_id, "approvals", revision=revision),
        about=revision,
    )
    record_transition(revision, actor, "PLANNING_PLAN_SUBMIT", metadata={"recorder_id": recorder.pk})
    return revision


def _announce_action_windows(revision: ICTPlanRevision) -> None:
    """The managers of projects linked to an action whose window this approval moved hear it (R3-PLAN-06)."""
    from work.models import PlanningActionProjectLink, ProjectStatus

    today = timezone.localdate()
    for action in revision.planningactions.filter(predecessor_action__isnull=False).select_related(
        "predecessor_action"
    ):
        before = action.predecessor_action
        # A request to bring the start forward is answered by the approved revision, moved or not.
        settle_requests(request_subject(before))
        if (before.planned_start, before.planned_end) == (action.planned_start, action.planned_end):
            continue
        projects = {
            link.project
            for link in PlanningActionProjectLink.objects.filter(action__in=[action, before]).select_related(
                "project__manager"
            )
        }
        for project in projects:
            startable = project.status == ProjectStatus.PLANNED and (
                action.planned_start <= today <= action.planned_end
            )
            notify(
                project.manager,
                key=f"planning-action-window:{action.pk}:{project.pk}",
                title=format_lazy(
                    gettext_lazy("{action} now runs from {start} to {end} — you can start {project}")
                    if startable
                    else gettext_lazy("{action} now runs from {start} to {end}"),
                    action=action.code,
                    start=localized_date(action.planned_start),
                    end=localized_date(action.planned_end),
                    project=project.code,
                ),
                message=format_lazy(
                    gettext_lazy(
                        "Revision {revision} of {plan} changed the window of the action {project} executes."
                    ),
                    revision=revision.revision,
                    plan=revision.plan.code,
                    project=project.code,
                ),
                link=reverse("management:project-detail", args=[project.pk]),
            )


@timed_transaction("planning.approval")
def decide_plan_revision(
    revision: ICTPlanRevision,
    actor,
    *,
    outcome: str,
    reference: str,
    decided_on,
    opinion: str,
    upload=None,
    evidence_url: str = "",
    expected_state: str | None = None,
) -> ICTPlanRevision:
    from governance.services import architecture

    # Architecture lock first, as in submit/withdraw (their source saves take the graph lock later);
    # an approval settles coverage requests, so the graph lock precedes every row and the audit lock.
    with timed_operation("planning.approval.lock.architecture"):
        architecture.lock()
    with timed_operation("planning.approval.lock.graph"):
        lock_graph()
    revision = (
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related(
            "plan__cycle__final_body",
            "plan__cycle__owner",
            "submitted_by",
            "decision_recorder",
            "predecessor",
        )
        .get(pk=revision.pk)
    )
    if revision.state not in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}:
        raise ValidationError(gettext("The draft is not in deliberation."))
    if expected_state is not None and revision.state != expected_state:
        raise ValidationError(
            gettext("The deliberation stage changed. Reload the revision before recording another decision.")
        )
    appraisal = revision.state == ICTPlanRevisionState.APPRAISAL
    body = revision.plan.cycle.appraisal_body if appraisal else revision.plan.approval_body
    if actor.pk != revision.decision_recorder_id:
        raise ValidationError(gettext("Only the assigned decision recorder may record the deliberation."))
    _validate_decision_recorder(actor, revision.submitted_by, revision.plan.cycle, body)
    pdca.lock_management_definitions(revision)
    lock_plan_demands(revision)
    if outcome == PlanningDecisionOutcome.APPROVED:
        _validate_plan_content(revision, lock_objectives=True)
    current_hash = revision.content_hash
    if outcome == PlanningDecisionOutcome.APPROVED:
        if planning_assurance.payload(revision) != revision.snapshot.get("restricted", {}).get("assurance"):
            raise ValidationError(
                gettext(
                    "The technical evidence or decision authority changed; return the draft for new appraisal."
                )
            )
    if (
        outcome == PlanningDecisionOutcome.APPROVED
        and _plan_content_hash(revision) != current_hash
        and _plan_content_hash(revision, legacy=True) != current_hash
    ):
        raise ValidationError(gettext("The draft was changed after submission; return it to new submission."))
    if (
        not appraisal
        and outcome == PlanningDecisionOutcome.APPROVED
        and not revision.decisions.filter(
            gate=PlanningGate.COMMITTEE_APPRAISAL,
            outcome=PlanningDecisionOutcome.APPROVED,
            snapshot_hash=current_hash,
        ).exists()
    ):
        raise ValidationError(
            gettext("The committee must appraise this exact revision before final approval.")
        )
    decision = _create_decision(
        gate=PlanningGate.COMMITTEE_APPRAISAL if appraisal else PlanningGate.FINAL_DRAFT,
        target=revision,
        body=body,
        outcome=outcome,
        reference=reference,
        decided_on=decided_on,
        opinion=opinion,
        submitted_by=revision.submitted_by,
        recorded_by=actor,
        snapshot_hash=current_hash,
        upload=upload,
        evidence_url=evidence_url,
    )
    if outcome == PlanningDecisionOutcome.RETURNED:
        revision.state = ICTPlanRevisionState.RETURNED
        revision.save(update_fields=["state", "updated_at"])
    elif appraisal:
        if not revision.plan.cycle.external_decisions:
            final_recorder = final_stage_recorder(revision, revision.submitted_by, revision.decision_recorder)
            if final_recorder is None:
                raise ValidationError(final_body_message(revision.plan))
            _validate_decision_recorder(
                final_recorder, revision.submitted_by, revision.plan.cycle, revision.plan.approval_body
            )
            revision.decision_recorder = final_recorder
        revision.state = ICTPlanRevisionState.REVIEW
        revision.save(update_fields=["state", "decision_recorder", "updated_at"])
        # The final approval is a separate deliberation, often days later: tell its recorder,
        # even when the same person recorded the appraisal.
        notify(
            revision.decision_recorder,
            key=(
                f"planning-plan-stage:{revision.pk}:{revision.state}:"
                f"{revision.decision_recorder_id}:{decision.pk}"
            ),
            title=format_lazy(
                gettext_lazy("Draft awaiting deliberation: {value0}"),
                value0=format_lazy("{} · {}", revision.plan.code, PlanningGate.FINAL_DRAFT.label),
            ),
            message=localized_choice_label(revision, "state"),
            link=_planning_cycle_link(revision.plan.cycle_id, "approvals", revision=revision),
            about=revision,
        )
    else:
        restricted_payload = plan_payload(revision)
        internal = plan_payload(revision, restricted=False)
        public = plan_payload(revision, public=True)
        _supersede_approved_plan_revisions(revision.plan)
        revision.snapshot = _json_ready(
            {
                "restricted": restricted_payload,
                "internal": internal,
                "public": public,
            }
        )
        revision.content_hash = current_hash
        revision.snapshot_sha256 = _hash(revision.snapshot)
        revision.state = ICTPlanRevisionState.APPROVED
        revision.approved_by = actor
        revision.approved_at = timezone.now()
        revision.save(
            update_fields=[
                "snapshot",
                "content_hash",
                "snapshot_sha256",
                "state",
                "approved_by",
                "approved_at",
                "updated_at",
            ]
        )
        revision.plan.current_revision = revision
        revision.plan.save(update_fields=["current_revision", "updated_at"])
        _queue_plan_artifacts(revision)
        with timed_operation("planning.approval.monitoring_periods"):
            create_monitoring_periods(revision)
        with timed_operation("planning.approval.demands"):
            mark_plan_demands(revision)
        _announce_action_windows(revision)
        _retarget_dependent_tactical(revision, actor)
        from governance.services.risk_planning import settle_coverage_requests

        settle_coverage_requests()
    if revision.state != ICTPlanRevisionState.REVIEW:
        follow_cycle_final_body(revision.plan)
    notify(
        revision.submitted_by,
        key=f"planning-plan-decision:{decision.pk}",
        # One message per outcome: the participle agrees with the subject in every language.
        title=format_lazy(
            gettext_lazy("Draft returned: {value0}")
            if outcome == PlanningDecisionOutcome.RETURNED
            # The appraisal is not the approval: the final deliberation still follows.
            else gettext_lazy("Draft appraised — awaiting final approval: {value0}")
            if appraisal
            else gettext_lazy("Draft approved: {value0}"),
            value0=f"{revision.plan.code}",
        ),
        message=opinion,
        link=_planning_cycle_link(revision.plan.cycle_id, "approvals", revision=revision),
        severity=(
            NotificationSeverity.INFO
            if outcome == PlanningDecisionOutcome.APPROVED
            else NotificationSeverity.WARNING
        ),
        about=None if outcome == PlanningDecisionOutcome.APPROVED else revision,
    )
    record_transition(revision, actor, f"PLANNING_PLAN_{outcome}", metadata={"decision_id": decision.pk})
    return revision


@transaction.atomic
def withdraw_plan_revision(revision: ICTPlanRevision, actor, *, reason: str) -> ICTPlanRevision:
    from governance.services import architecture

    architecture.lock()
    lock_graph()
    revision = (
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan__cycle", "decision_recorder")
        .get(pk=revision.pk)
    )
    ensure_cycle_manager(actor, revision.plan.cycle, action="publish")
    if revision.state not in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}:
        raise ValidationError(gettext("The draft is not in deliberation."))
    if actor.pk != revision.submitted_by_id:
        raise ValidationError(gettext("Only the submitter may withdraw the draft."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Please state the justification for the withdrawal."))
    recorder, previous_state = revision.decision_recorder, revision.state
    revision.state = ICTPlanRevisionState.DRAFT
    # The next submission designates a recorder; clearing it drops the current one's task.
    revision.decision_recorder = None
    revision.save(update_fields=["state", "decision_recorder", "updated_at"])
    follow_cycle_final_body(revision.plan)
    settle_requests(request_subject(revision))
    if recorder != actor:
        notify(
            recorder,
            key=f"planning-plan-withdraw:{revision.pk}:{revision.updated_at.isoformat()}",
            title=format_lazy(
                gettext_lazy("Draft withdrawn from deliberation: {value0}"), value0=f"{revision.plan.code}"
            ),
            message=reason,
            link=_planning_cycle_link(revision.plan.cycle_id, "approvals", revision=revision),
        )
    record_transition(
        revision,
        actor,
        "PLANNING_PLAN_WITHDRAW",
        metadata={
            "previous_state": previous_state,
            "recorder_id": recorder.pk if recorder else None,
            "reason": reason,
        },
    )
    return revision


@transaction.atomic
def discard_plan_revision(revision: ICTPlanRevision, actor) -> ICTPlanRevision:
    """Retire a draft that will not be approved, so the plan can open another revision.

    The draft stays as evidence: its content and decided urgent starts are protected.
    """
    from governance.models import PlanningExecutionAuthorization
    from governance.services.grc_work import finish_task

    lock_graph()
    revision = (
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan__cycle")
        .get(pk=revision.pk)
    )
    ensure_cycle_manager(actor, revision.plan.cycle, action="delete")
    if revision.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
        raise ValidationError(gettext("Withdraw it from deliberation first."))
    authorizations = PlanningExecutionAuthorization.objects.filter(action__plan_revision=revision)
    pending = authorizations.filter(decision="PENDING")
    expired = list(pending.select_for_update())
    now = timezone.now()
    pending.update(decision="EXPIRED", updated_at=now)
    for item in expired:
        finish_task(item, cancelled=True, actor=actor)
    previous_state = revision.state
    # A stale draft may no longer pass full_clean(); the state change alone must not depend on it.
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state=ICTPlanRevisionState.DISCARDED, updated_at=now
    )
    revision.state, revision.updated_at = ICTPlanRevisionState.DISCARDED, now
    # A dropped draft's elaboration tasks are cancelled, not done; reconciliation then finds nothing
    # left to close (the bulk update skips signals).
    from work.models import TERMINAL_TASK_STATUSES, Task
    from work.services import close_source_task

    for source_key in (
        Task.objects.filter(source_type="governance", source_object_id=str(revision.pk))
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .values_list("source_key", flat=True)
    ):
        close_source_task(source_key=source_key, cancelled=True, actor=actor)
    BackgroundJob.enqueue("work.reconcile", unique_key=f"work-reconcile:discard:{revision.pk}", priority=44)
    record_transition(
        revision,
        actor,
        "PLANNING_PLAN_DISCARD",
        metadata={
            "previous_state": previous_state,
            "expired_authorizations": [str(item.pk) for item in expired],
            "approved_authorizations": [
                str(pk) for pk in authorizations.filter(decision="APPROVED").values_list("pk", flat=True)
            ],
        },
    )
    return revision


def _render_plan_pdf(revision: ICTPlanRevision, *, public: bool) -> bytes:
    snapshot = deepcopy(revision.snapshot["public" if public else "restricted"])

    decorate_snapshot(snapshot)

    for assessment in snapshot.get("assurance", {}).get("assessments", []):
        assessment["evidence"]["dimension_rows"] = [
            (DIMENSIONS.get(key, key), value)
            for key, value in assessment["evidence"].get("dimensions", {}).items()
        ]
    html = render_to_string(
        "exports/planning_plan_pdf.html",
        {
            "snapshot": snapshot,
            "public_version": public,
            "content_hash": revision.content_hash,
            "approved_by": _user_name(revision.approved_by),
            "approved_at": revision.approved_at,
            "deliberations": revision.decisions.select_related("body", "recorded_by").order_by(
                "created_at", "pk"
            ),
        },
    )
    return render_pdf_from_html(html)


def generate_plan_artifacts(revision: ICTPlanRevision) -> dict:
    revision = ICTPlanRevision.objects.select_related("plan", "approved_by").get(pk=revision.pk)
    if revision.state != ICTPlanRevisionState.APPROVED or not revision.snapshot:
        raise ValidationError(gettext("Only an approved review can generate artifacts."))
    generated: dict[str, str] = {}
    for kind, public in [
        (PlanningArtifactKind.GENERATED_INTERNAL, False),
        (PlanningArtifactKind.GENERATED_PUBLIC, True),
    ]:
        artifact, _ = PlanningArtifact.objects.get_or_create(plan_revision=revision, kind=kind)
        if artifact.state == PlanningArtifactState.READY and artifact.file:
            generated[kind] = artifact.sha256
            continue
        try:
            content = _render_plan_pdf(revision, public=public)
            filename = f"{revision.plan.slug}-r{revision.revision}-{'public' if public else 'internal'}.pdf"
            with transaction.atomic():
                artifact = PlanningArtifact.objects.select_for_update(of=("self",)).get(pk=artifact.pk)
                if artifact.state == PlanningArtifactState.READY and artifact.file:
                    generated[kind] = artifact.sha256
                    continue
                artifact.filename = filename
                artifact.size = len(content)
                artifact.sha256 = hashlib.sha256(content).hexdigest()
                artifact.file.save(filename, ContentFile(content), save=False)
                artifact.state = PlanningArtifactState.READY
                artifact.generated_at = timezone.now()
                artifact.error = ""
                artifact.save()
                generated[kind] = artifact.sha256
        except Exception as exc:
            PlanningArtifact.objects.filter(pk=artifact.pk).update(
                state=PlanningArtifactState.FAILED, error=str(exc)[:8000], updated_at=timezone.now()
            )
            raise
    return generated


@transaction.atomic
def upload_signed_artifact(revision: ICTPlanRevision, actor, *, kind: str, upload) -> PlanningArtifact:
    if kind not in {PlanningArtifactKind.SIGNED_INTERNAL, PlanningArtifactKind.SIGNED_PUBLIC}:
        raise ValidationError(gettext("Invalid signed counterparty type."))
    # Parse the PDF before the global graph lock; the file is stored by the save, under the row lock.
    name, size, _mime, digest = inspect_safe_pdf(upload, document_label=gettext("signed plan"))
    lock_graph()
    revision = (
        ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan__cycle")
        .get(pk=revision.pk)
    )
    ensure_cycle_manager(actor, revision.plan.cycle, action="import")
    if revision.state != ICTPlanRevisionState.APPROVED:
        raise ValidationError(gettext("Only approved plans accept a signed counterparty."))
    if PlanningArtifact.objects.filter(
        plan_revision=revision, kind=kind, state=PlanningArtifactState.READY
    ).exists():
        raise ValidationError(gettext("Remove the existing counterparty before including another."))
    artifact = PlanningArtifact(
        plan_revision=revision,
        kind=kind,
        state=PlanningArtifactState.READY,
        file=upload,
        filename=name,
        size=size,
        sha256=digest,
        generated_at=timezone.now(),
        uploaded_by=actor,
    )
    artifact.save()
    record_transition(artifact, actor, "PLANNING_ARTIFACT_UPLOAD")
    return artifact


@transaction.atomic
def withdraw_artifact(artifact: PlanningArtifact, actor, *, reason: str) -> PlanningArtifact:
    artifact = (
        PlanningArtifact.objects.select_for_update(of=("self",))
        .select_related("plan_revision__plan__cycle")
        .get(pk=artifact.pk)
    )
    ensure_cycle_manager(actor, artifact.plan_revision.plan.cycle, action="publish")
    if artifact.state != PlanningArtifactState.READY:
        raise ValidationError(gettext("Only an existing artifact can be removed."))
    if artifact.kind not in {
        PlanningArtifactKind.SIGNED_INTERNAL,
        PlanningArtifactKind.SIGNED_PUBLIC,
    }:
        raise ValidationError(gettext("Only signed counterparties may be withdrawn."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Please state the justification for the withdrawal."))
    artifact.state = PlanningArtifactState.WITHDRAWN
    artifact.withdrawn_by = actor
    artifact.withdrawn_at = timezone.now()
    artifact.withdraw_reason = reason
    artifact.save(update_fields=["state", "withdrawn_by", "withdrawn_at", "withdraw_reason", "updated_at"])
    record_transition(artifact, actor, "PLANNING_ARTIFACT_WITHDRAW", metadata={"reason": reason})
    return artifact


def cadence_months(cadence: str) -> int:
    return {
        MonitoringCadence.MONTHLY: 1,
        MonitoringCadence.BIMONTHLY: 2,
        MonitoringCadence.QUARTERLY: 3,
        MonitoringCadence.SEMIANNUAL: 6,
        MonitoringCadence.ANNUAL: 12,
    }[cadence]


def revision_chain(revision) -> list:
    """Ids of the revision and of the revisions it revises, newest first."""
    chain, cursor = [revision.pk], revision.predecessor_id
    while cursor and cursor not in chain:
        chain.append(cursor)
        cursor = ICTPlanRevision.objects.filter(pk=cursor).values_list("predecessor_id", flat=True).first()
    return chain


def chain_action_map(revision, chain=None) -> dict:
    """Every action id along the revision chain mapped to the revision's own action it became."""
    rows = PlanningAction.objects.filter(plan_revision_id__in=chain or revision_chain(revision))
    predecessor = {}
    current = []
    for pk, previous, revision_id in rows.values_list("pk", "predecessor_action_id", "plan_revision_id"):
        predecessor[pk] = previous
        if revision_id == revision.pk:
            current.append(pk)
    mapping = {}
    for pk in current:
        cursor = pk
        while cursor and cursor not in mapping:
            mapping[cursor] = pk
            cursor = predecessor.get(cursor)
    return mapping


def approved_action_updates(revision, *, chain=None, actions=None, **period_filters) -> dict:
    """Each action's latest update in the approved periods of the revision chain, by the revision's action."""
    chain = chain or revision_chain(revision)
    actions = chain_action_map(revision, chain) if actions is None else actions
    approved = PlanningActionUpdate.objects.filter(
        action_id__in=list(actions),
        period__plan_revision_id__in=chain,
        period__state=PlanningMonitoringState.APPROVED,
        **{f"period__{key}": value for key, value in period_filters.items()},
    )
    # One row per historical action (its latest); the lineage's newest wins below.
    newest = approved.filter(action_id=OuterRef("action_id")).order_by("-period__period_end")
    latest = {}
    for update in approved.filter(
        period__period_end=Subquery(newest.values("period__period_end")[:1])
    ).order_by("period__period_end"):
        latest[actions[update.action_id]] = update
    return latest


@transaction.atomic
def create_monitoring_periods(revision: ICTPlanRevision) -> list[PlanningMonitoringPeriod]:
    if revision.state != ICTPlanRevisionState.APPROVED or revision.origin == ICTPlanOrigin.LEGACY:
        return []
    # Monitoring resumes after the last period the revised plans approved; earlier months, approved
    # or not, stay with the revisions that monitored them and are no longer due.
    # ponytail: a period straddling that date is still created whole; split it if plans change cadence.
    last = PlanningMonitoringPeriod.objects.filter(
        plan_revision_id__in=revision_chain(revision)[1:], state=PlanningMonitoringState.APPROVED
    ).aggregate(last=Max("period_end"))["last"]
    months = cadence_months(revision.plan.cycle.monitoring_cadence)
    cursor = revision.start_date
    periods = []
    count = 0
    while cursor <= revision.end_date:
        count += 1
        # From the plan's start, not the previous start: a day clamped in February must not stick.
        next_start = _add_months(revision.start_date, count * months)
        period_end = min(next_start - timedelta(days=1), revision.end_date)
        if last is None or period_end > last:
            period, _ = PlanningMonitoringPeriod.objects.get_or_create(
                plan_revision=revision,
                period_start=cursor,
                period_end=period_end,
                defaults={"due_date": period_end + timedelta(days=revision.plan.cycle.monitoring_due_days)},
            )
            periods.append(period)
        cursor = next_start
    return periods


def commitment_due_in_period(commitment, period) -> bool:
    """Whether the plan expects a measurement of the commitment's indicator in this period.

    An indicator measured every N monitoring periods (e.g. annual in a quarterly plan) falls due in
    every Nth period counted from the plan's start, and always in the plan's last period.
    """
    revision = period.plan_revision
    every = _periods_per_measurement(commitment, revision)
    if every is None:
        return False
    if every == 1 or period.period_end >= revision.end_date:
        return True
    cadence = cadence_months(revision.plan.cycle.monitoring_cadence)
    elapsed = (period.period_start.year - revision.start_date.year) * 12 + (
        period.period_start.month - revision.start_date.month
    )
    return (elapsed // cadence + 1) % every == 0


def _commitment_periodicity(commitment) -> str:
    snapshot = (commitment.definition_snapshot or {}).get("periodicity")
    # The definition snapshot stores {"code", "label"}; older snapshots may hold the bare code.
    code = snapshot.get("code") if isinstance(snapshot, dict) else snapshot
    return code or commitment.indicator.periodicity


def _periods_per_measurement(commitment, revision) -> int | None:
    """How many monitoring periods one measurement covers; None for on-demand indicators."""
    periodicity = _commitment_periodicity(commitment)
    if periodicity not in MonitoringCadence.values:
        return None
    cadence = cadence_months(revision.plan.cycle.monitoring_cadence)
    return max(cadence_months(periodicity) // cadence, 1)


def measurement_window(commitment, period):
    """Dates a measurement recorded in this period covers: the indicator's own span ending here."""
    revision = period.plan_revision
    every = _periods_per_measurement(commitment, revision) or 1
    if every == 1:
        return period.period_start, period.period_end
    cadence = cadence_months(revision.plan.cycle.monitoring_cadence)
    # Spans counted from the plan's start, as commitment_due_in_period: a short last span starts
    # where the previous one ended instead of overlapping it.
    elapsed = (period.period_start.year - revision.start_date.year) * 12 + (
        period.period_start.month - revision.start_date.month
    )
    return _add_months(revision.start_date, elapsed // cadence // every * every * cadence), period.period_end


def approved_measurements_for_commitments(commitments, period):
    indicators_by_window = defaultdict(set)
    for commitment in commitments:
        indicators_by_window[measurement_window(commitment, period)].add(commitment.indicator_id)
    window_filter = Q(pk__in=[])
    for (start, end), indicator_ids in indicators_by_window.items():
        window_filter |= Q(indicator_id__in=indicator_ids, period_start=start, period_end=end)
    return IndicatorMeasurement.objects.filter(window_filter, state=MeasurementState.APPROVED)


def due_indicator_commitments(period):
    return [
        commitment
        for commitment in applicable_indicator_commitments(period.plan_revision).select_related("indicator")
        if commitment_due_in_period(commitment, period)
    ]


def applicable_indicator_commitments(revision: ICTPlanRevision):
    return PlanningIndicatorCommitment.objects.filter(plan_revision=revision)


@transaction.atomic
def sync_indicator_commitment(
    commitment: PlanningIndicatorCommitment,
    actor,
) -> PlanningIndicatorCommitment:
    commitment = (
        PlanningIndicatorCommitment.objects.select_for_update(of=("self",))
        .select_related("plan_revision__plan__cycle", "indicator__owner", "indicator__unit_of_measure")
        .get(pk=commitment.pk)
    )
    ensure_cycle_manager(actor, commitment.plan_revision.plan.cycle, action="execute")
    if commitment.plan_revision.state not in {
        ICTPlanRevisionState.DRAFT,
        ICTPlanRevisionState.RETURNED,
    }:
        raise ValidationError(gettext("Only commitments of editable drafts can be synchronized."))
    commitment.sync_definition()
    commitment.save(update_fields=["definition_snapshot", "definition_hash", "updated_at"])
    record_transition(
        commitment,
        actor,
        "PLANNING_INDICATOR_SYNC",
        metadata={"definition_hash": commitment.definition_hash},
    )
    return commitment


@transaction.atomic
def set_planning_indicator_measurement(
    period: PlanningMonitoringPeriod,
    actor,
    *,
    commitment: PlanningIndicatorCommitment,
    existing_link: PlanningIndicatorMeasurement | None = None,
    existing_measurement: IndicatorMeasurement | None = None,
    actual_value: Decimal | None = None,
    deduction_amount: Decimal = Decimal("0"),
    source_reference: str = "",
    evidence_url: str = "",
    notes: str = "",
    narrative: str = "",
) -> PlanningIndicatorMeasurement:
    lock_graph()
    period = (
        PlanningMonitoringPeriod.objects.select_for_update(of=("self",))
        .select_related("plan_revision__plan__cycle")
        .get(pk=period.pk)
    )
    if period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
        raise ValidationError(gettext("The period does not accept updates."))
    if existing_link is not None:
        existing_link = PlanningIndicatorMeasurement.objects.select_for_update().get(
            pk=existing_link.pk,
            period=period,
        )
        if existing_link.commitment_id != commitment.pk:
            raise ValidationError(gettext("The commitment of a recorded measurement is unchangeable."))
    allowed = applicable_indicator_commitments(period.plan_revision)
    commitment = allowed.select_related("indicator").filter(pk=commitment.pk).first()
    if commitment is None:
        raise ValidationError(gettext("The commitment doesn't belong to the monitored plan."))
    ensure_monitor_contributor(
        actor,
        period.plan_revision.plan.cycle,
        owner_id=commitment.indicator.owner_id,
        action="update" if existing_link else "create",
    )
    if existing_measurement is not None:
        readable_measurement_roles = tuple(
            candidate
            for role in (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW)
            for candidate in action_capability_candidates(role, "read")
        )
        measurement_is_visible = (
            bool(existing_link and existing_link.measurement_id == existing_measurement.pk)
            or visible_indicator_measurements(
                authorized_queryset(
                    IndicatorMeasurement.objects.all(),
                    actor,
                    "indicator__unit_id",
                    roles=readable_measurement_roles,
                ),
                actor,
            )
            .filter(pk=existing_measurement.pk)
            .exists()
        )
        if not measurement_is_visible:
            raise PermissionDenied(gettext("The approved measurement is out of its scope."))
        measurement = IndicatorMeasurement.objects.select_for_update().get(pk=existing_measurement.pk)
        if measurement.state != MeasurementState.APPROVED:
            raise ValidationError(gettext("Only approved measurements can be reused."))
        if measurement.indicator_id != commitment.indicator_id:
            raise ValidationError(gettext("The approved measurement belongs to another indicator."))
        if (measurement.period_start, measurement.period_end) != measurement_window(commitment, period):
            raise ValidationError(
                gettext("The approved measurement does not correspond to the period monitored.")
            )
    else:
        if actual_value is None:
            raise ValidationError(gettext("Please state the value."))
        current_link = (
            PlanningIndicatorMeasurement.objects.filter(
                period=period,
                commitment=commitment,
            )
            .select_related("measurement")
            .first()
        )
        window_start, window_end = measurement_window(commitment, period)
        # Cancelled measurements remain immutable evidence of their original period.
        conflict = (
            IndicatorMeasurement.objects.filter(
                indicator=commitment.indicator,
                period_start=window_start,
                period_end=window_end,
            )
            .exclude(state=MeasurementState.CANCELLED)
            .first()
        )
        if conflict:
            if (
                current_link
                and current_link.measurement_id == conflict.pk
                and conflict.source_monitoring_period_id == period.pk
                and conflict.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
            ):
                measurement = conflict
                measurement.actual_value = actual_value
                measurement.deduction_amount = deduction_amount or Decimal("0")
                measurement.source_reference = source_reference
                measurement.evidence_url = evidence_url
                measurement.notes = notes
                measurement.full_clean()
                measurement.save()
            else:
                raise ValidationError(
                    gettext(
                        "There is already a measurement for this indicator and period; approve it to reuse it."
                    )
                )
        else:
            measurement = IndicatorMeasurement(
                indicator=commitment.indicator,
                period_start=window_start,
                period_end=window_end,
                actual_value=actual_value,
                deduction_amount=deduction_amount or Decimal("0"),
                source_reference=source_reference,
                evidence_url=evidence_url,
                notes=notes,
                source_monitoring_period=period,
                measured_by=actor,
            )
            measurement.full_clean()
            measurement.save()
    defaults = {
        "measurement": measurement,
        "narrative": narrative,
        "updated_by": actor,
    }
    if existing_link is not None:
        for field, value in defaults.items():
            setattr(existing_link, field, value)
        existing_link.save(update_fields=[*defaults, "updated_at"])
        link = existing_link
    else:
        link, _created = PlanningIndicatorMeasurement.objects.update_or_create(
            period=period,
            commitment=commitment,
            defaults=defaults,
        )
    return link


def refresh_objective_progress(period: PlanningMonitoringPeriod) -> None:
    """Validate and store the rollup after all indicator links are in place."""
    for update in period.objective_updates.select_related("objective_version__objective"):
        try:
            update.save(update_fields=["computed_progress_percent", "updated_at"])
        except ValidationError as exc:
            # Later measurements can move the rollup; say which objective needs attention.
            raise ValidationError(
                f"{update.objective_version.objective.code}: {' '.join(exc.messages)}"
            ) from exc


def _visible_codes(period, actor, kind, missing, code_field) -> str:
    """Codes of the missing items the actor can see; restricted ones are only counted."""
    from governance.services.planning_workspace import monitoring_targets

    visible = missing.filter(pk__in=monitoring_targets(period, kind, actor).values("pk"))
    codes = list(visible.order_by(code_field).values_list(code_field, flat=True))
    hidden = missing.count() - len(codes)
    if hidden:
        codes.append(
            ngettext("%(count)s restricted item", "%(count)s restricted items", hidden) % {"count": hidden}
        )
    return ", ".join(codes)


def latest_approved_action_updates(period: PlanningMonitoringPeriod) -> dict:
    """Each action's most recent update in an approved period that ended before this one.

    Periods approved under the revisions this one revises count, keyed by this revision's actions.
    """
    return approved_action_updates(period.plan_revision, period_end__lt=period.period_end)


def exempt_monitoring_actions(period: PlanningMonitoringPeriod, latest=None) -> dict:
    """Actions that need no update this period, with the reason shown to the team.

    An action whose latest approved update closed it (completed or cancelled), or that is
    planned to start after this period ends, has nothing new to report.
    """
    exempt = {
        action_id: gettext("Not started in this period")
        for action_id in PlanningAction.objects.filter(
            plan_revision=period.plan_revision, planned_start__gt=period.period_end
        ).values_list("pk", flat=True)
    }
    latest = latest_approved_action_updates(period) if latest is None else latest
    for action_id, update in latest.items():
        if update.status in {PlanningActionStatus.COMPLETED, PlanningActionStatus.CANCELLED}:
            exempt[action_id] = gettext("Closed as {value0} in an approved period").format(
                value0=PlanningActionStatus(update.status).label
            )
    return exempt


def missing_monitoring_actions(period: PlanningMonitoringPeriod, latest=None):
    return PlanningAction.objects.filter(plan_revision=period.plan_revision).exclude(
        pk__in=[
            *period.action_updates.values_list("action_id", flat=True),
            *exempt_monitoring_actions(period, latest),
        ]
    )


def owners_with_missing_updates(period: PlanningMonitoringPeriod) -> set[int]:
    """Owners of the objectives, actions and due indicators the period still lacks an update for.

    The items closing the period requires (_submit_monitoring_period): waived actions and indicators
    not due this period owe nothing.
    """
    objectives = ICTStrategicObjectiveVersion.objects.filter(plan_revision=period.plan_revision).exclude(
        pk__in=period.objective_updates.values("objective_version_id")
    )
    measured = set(period.indicator_measurements.values_list("commitment_id", flat=True))
    return {
        *objectives.values_list("owner_id", flat=True),
        *missing_monitoring_actions(period).values_list("owner_id", flat=True),
        *(item.indicator.owner_id for item in due_indicator_commitments(period) if item.pk not in measured),
    } - {None}


def carry_over_action_updates(period: PlanningMonitoringPeriod, actor):
    """Repeat the latest approved update of each missing action the actor may see and update.

    Each action is saved on its own through core.bulk, so one refusal doesn't stop the rest.
    """
    from core.bulk import run_bulk
    from governance.services.planning_workspace import monitoring_targets

    if period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
        raise ValidationError(gettext("The period does not accept updates."))
    latest = latest_approved_action_updates(period)
    if not latest:
        raise ValidationError(gettext("There is no approved period to carry updates over from."))
    editable = monitoring_targets(period, "action", actor, editable_only=True, action="create")
    candidates = [
        action
        for action in missing_monitoring_actions(period, latest)
        .filter(pk__in=editable.values("pk"))
        .order_by("code")
        if action.pk in latest
    ]

    def carry(action):
        source = latest[action.pk]
        PlanningActionUpdate(
            period=period,
            action=action,
            status=source.status,
            progress_percent=source.progress_percent,
            narrative=gettext("No change since the last approved period."),
            evidence_url=source.evidence_url,
            updated_by=actor,
        ).save()

    return run_bulk(candidates, carry)


def submit_monitoring_period(
    period: PlanningMonitoringPeriod, actor, recorder, *, lessons_learned: str | None = None
) -> PlanningMonitoringPeriod:
    # Keep the lessons' row lock until the report is frozen. The inner submission
    # savepoint rolls back failed transitions while the outer transaction keeps
    # the typed text; re-raise validation errors only after committing that text.
    with transaction.atomic():
        if lessons_learned is not None:
            save_monitoring_lessons(period, actor, lessons_learned)
        try:
            return _submit_monitoring_period(period, actor, recorder)
        except ValidationError as exc:
            submission_error = exc
    raise submission_error


def _lock_open_monitoring_period(period: PlanningMonitoringPeriod, actor) -> PlanningMonitoringPeriod:
    lock_graph()
    period = (
        PlanningMonitoringPeriod.objects.select_for_update(of=("self",))
        .select_related("plan_revision__plan__cycle__final_body")
        .get(pk=period.pk)
    )
    ensure_cycle_monitor(
        actor,
        period.plan_revision.plan.cycle,
        action="publish",
    )
    if period.state not in {PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED}:
        raise ValidationError(gettext("The period is not open for consolidation."))
    return period


@transaction.atomic
def save_monitoring_lessons(period: PlanningMonitoringPeriod, actor, lessons_learned: str) -> None:
    period = _lock_open_monitoring_period(period, actor)
    lessons_learned = lessons_learned.strip()
    if period.lessons_learned != lessons_learned:
        period.lessons_learned = lessons_learned
        period.save()


@transaction.atomic
def _submit_monitoring_period(period: PlanningMonitoringPeriod, actor, recorder) -> PlanningMonitoringPeriod:
    period = _lock_open_monitoring_period(period, actor)
    if period.period_end > timezone.localdate():
        raise ValidationError(
            gettext("The period can only be closed after it ends on {value0}.").format(
                value0=localized_date(period.period_end)
            )
        )
    # The final period closes the plan validity: its report is the plan's results report.
    if period.is_final and not period.lessons_learned:
        raise ValidationError(
            gettext("Record the lessons learned before closing the final period of the plan.")
        )
    pdca.validate_monitoring(period)
    missing_objectives = ICTStrategicObjectiveVersion.objects.filter(
        plan_revision=period.plan_revision
    ).exclude(pk__in=period.objective_updates.values("objective_version_id"))
    if missing_objectives.exists():
        raise ValidationError(
            gettext("Record the status of all objectives before closing the period: {value0}.").format(
                value0=_visible_codes(period, actor, "objective", missing_objectives, "objective__code")
            )
        )
    missing_actions = missing_monitoring_actions(period)
    if missing_actions.exists():
        raise ValidationError(
            gettext("Record the status of all actions before closing the period: {value0}.").format(
                value0=_visible_codes(period, actor, "action", missing_actions, "code")
            )
        )
    measured = set(period.indicator_measurements.values_list("commitment_id", flat=True))
    missing_commitments = sorted(
        (commitment for commitment in due_indicator_commitments(period) if commitment.pk not in measured),
        key=lambda commitment: (commitment.sort_order, commitment.created_at, str(commitment.pk)),
    )
    if missing_commitments:
        codes = ", ".join(commitment.definition_snapshot["code"] for commitment in missing_commitments)
        raise ValidationError(
            gettext("Record measurement of all indicators before closing the period: {value0}.").format(
                value0=f"{codes}"
            )
        )
    refresh_objective_progress(period)
    _validate_decision_recorder(
        recorder, actor, period.plan_revision.plan.cycle, period.plan_revision.plan.cycle.final_body
    )
    plan_measurements = list(
        IndicatorMeasurement.objects.select_for_update().filter(
            pk__in=PlanningIndicatorMeasurement.objects.filter(
                period=period,
                measurement__source_monitoring_period=period,
            ).values("measurement_id")
        )
    )
    for measurement in plan_measurements:
        if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise ValidationError(
                gettext("The measurement of {value0} cannot be carried out in this state.").format(
                    value0=f"{measurement.indicator.code}"
                )
            )
        measurement.state = MeasurementState.REVIEW
        measurement.reviewer = recorder
        measurement.submitted_by = actor
        measurement.submitted_at = timezone.now()
        measurement.returned_by = None
        measurement.returned_at = None
        measurement.return_reason = ""
        measurement.save()
    restricted_snapshot = _json_ready(monitoring_payload(period))
    period.snapshot = {
        "restricted": restricted_snapshot,
        "internal": _json_ready(monitoring_payload(period, restricted=False)),
    }
    period.content_hash = _hash(restricted_snapshot)
    # Resubmitting answers a return.
    settle_requests(request_subject(period))
    period.state = PlanningMonitoringState.REVIEW
    period.submitted_by = actor
    period.submitted_at = timezone.now()
    period.decision_recorder = recorder
    period.save(
        update_fields=[
            "lessons_learned",
            "snapshot",
            "content_hash",
            "state",
            "submitted_by",
            "submitted_at",
            "decision_recorder",
            "updated_at",
        ]
    )
    notify(
        recorder,
        key=f"planning-monitoring-submit:{period.pk}:{period.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Monitoring report pending deliberation: {value0}"),
            value0=f"{period.plan_revision.plan.code}",
        ),
        message=format_lazy(
            gettext_lazy("Period from {value0} to {value1}."),
            value0=localized_date(period.period_start),
            value1=localized_date(period.period_end),
        ),
        link=reverse("management:planning-monitoring-detail", args=[period.pk]),
        about=period,
    )
    record_transition(period, actor, "PLANNING_MONITORING_SUBMIT", metadata={"recorder_id": recorder.pk})
    return period


@transaction.atomic
def reassign_decision_recorder(record, actor, recorder, *, reason: str):
    """Replace the recorder of a foundation, plan revision or monitoring period in deliberation."""
    lock_graph()
    record = type(record).objects.select_for_update().get(pk=record.pk)
    # The recorder must belong to the body deliberating the record's current stage,
    # the same body its submit/decide functions validate.
    if isinstance(record, PlanningFoundationRevision):
        cycle, code = record.cycle, record.cycle.code
        bodies = {
            PlanningFoundationState.PREPARATION_REVIEW: cycle.preparation_body,
            PlanningFoundationState.INVENTORY_REVIEW: cycle.inventory_body,
        }
        preparation = record.state == PlanningFoundationState.PREPARATION_REVIEW
        title = (
            gettext_lazy("Work plan awaiting deliberation: {value0}")
            if preparation
            else gettext_lazy("Inventory awaiting deliberation: {value0}")
        )
        link = _planning_cycle_link(cycle.pk, "preparation" if preparation else "needs", foundation=record)
    elif isinstance(record, ICTPlanRevision):
        cycle, code = record.plan.cycle, record.plan.code
        bodies = {
            ICTPlanRevisionState.APPRAISAL: cycle.appraisal_body,
            ICTPlanRevisionState.REVIEW: record.plan.approval_body,
        }
        title = gettext_lazy("Draft awaiting deliberation: {value0}")
        link = _planning_cycle_link(cycle.pk, "approvals", revision=record)
    else:
        cycle, code = record.plan_revision.plan.cycle, record.plan_revision.plan.code
        bodies = {PlanningMonitoringState.REVIEW: cycle.final_body}
        title = gettext_lazy("Monitoring report pending deliberation: {value0}")
        link = reverse("management:planning-monitoring-detail", args=[record.pk])
    unit_ids = {""} if cycle.scope == PlanningScope.INSTITUTIONAL else cycle_unit_ids(cycle)
    is_admin = bool(
        unit_ids
        and all(
            has_action_capability(actor, CapabilityCode.PLANNING_MANAGE, "reassign", unit_id=unit_id)
            for unit_id in unit_ids
        )
    )
    if not is_admin:
        raise PermissionDenied(gettext("You don't have the permission to reassign the decision."))
    if record.state not in bodies:
        raise ValidationError(
            gettext("Only records in deliberation can have their decision recorder replaced.")
        )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    _validate_decision_recorder(recorder, record.submitted_by, cycle, bodies[record.state])
    previous_id = record.decision_recorder_id
    record.decision_recorder = recorder
    record.save(update_fields=["decision_recorder", "updated_at"])
    settle_requests(request_subject(record), recipient_id=previous_id)
    if isinstance(record, PlanningMonitoringPeriod):
        IndicatorMeasurement.objects.filter(
            source_monitoring_period=record,
            state=MeasurementState.REVIEW,
        ).update(reviewer=recorder)
    notify(
        recorder,
        key=f"planning-recorder-reassigned:{record.pk}:{record.updated_at.isoformat()}",
        title=format_lazy(title, value0=f"{code}"),
        message=reason,
        link=link,
        about=record,
    )
    record_transition(
        record,
        actor,
        "PLANNING_RECORDER_REASSIGN",
        metadata={
            "previous_recorder_id": previous_id,
            "recorder_id": recorder.pk,
            "reason": reason,
        },
    )
    return record


@transaction.atomic
def decide_monitoring_period(
    period: PlanningMonitoringPeriod,
    actor,
    *,
    outcome: str,
    reference: str,
    decided_on,
    opinion: str,
    upload=None,
    evidence_url: str = "",
) -> PlanningMonitoringPeriod:
    lock_graph()
    period = (
        PlanningMonitoringPeriod.objects.select_for_update(of=("self",))
        .select_related("plan_revision__plan__cycle__final_body", "submitted_by", "decision_recorder")
        .get(pk=period.pk)
    )
    if period.state != PlanningMonitoringState.REVIEW:
        raise ValidationError(gettext("The report is not in deliberation."))
    if actor.pk != period.decision_recorder_id:
        raise ValidationError(gettext("Only the assigned decision recorder may record the deliberation."))
    cycle = period.plan_revision.plan.cycle
    _validate_decision_recorder(actor, period.submitted_by, cycle, cycle.final_body)
    current_hash = _hash(monitoring_payload(period))
    if current_hash != period.content_hash:
        raise ValidationError(gettext("The report was changed after submission."))
    decision = _create_decision(
        gate=PlanningGate.MONITORING_REPORT,
        target=period,
        body=cycle.final_body,
        outcome=outcome,
        reference=reference,
        decided_on=decided_on,
        opinion=opinion,
        submitted_by=period.submitted_by,
        recorded_by=actor,
        snapshot_hash=current_hash,
        upload=upload,
        evidence_url=evidence_url,
    )
    period.state = (
        PlanningMonitoringState.APPROVED
        if outcome == PlanningDecisionOutcome.APPROVED
        else PlanningMonitoringState.RETURNED
    )
    period.save(update_fields=["state", "updated_at"])
    if outcome == PlanningDecisionOutcome.APPROVED:
        plan_measurements = list(
            IndicatorMeasurement.objects.select_for_update().filter(
                pk__in=PlanningIndicatorMeasurement.objects.filter(
                    period=period,
                    measurement__source_monitoring_period=period,
                ).values("measurement_id")
            )
        )
        for measurement in plan_measurements:
            if measurement.state != MeasurementState.REVIEW:
                raise ValidationError(
                    gettext("The {value0} measurement is not in deliberation.").format(
                        value0=f"{measurement.indicator.code}"
                    )
                )
            measurement.state = MeasurementState.APPROVED
            measurement.approved_by = actor
            measurement.approved_at = timezone.now()
            measurement.save()
        for update in period.objective_updates.select_related(
            "objective_version__objective__last_monitoring_period"
        ):
            objective = ICTStrategicObjective.objects.select_for_update().get(
                pk=update.objective_version.objective_id
            )
            last_period = objective.last_monitoring_period
            if last_period is not None and last_period.period_end > period.period_end:
                continue
            objective.status = update.status
            objective.progress_percent = update.progress_percent
            objective.last_monitoring_period = period
            objective.save(
                update_fields=[
                    "status",
                    "progress_percent",
                    "last_monitoring_period",
                    "updated_at",
                ]
            )
    else:
        for measurement in IndicatorMeasurement.objects.select_for_update().filter(
            pk__in=PlanningIndicatorMeasurement.objects.filter(
                period=period,
                measurement__source_monitoring_period=period,
            ).values("measurement_id"),
            state=MeasurementState.REVIEW,
        ):
            measurement.state = MeasurementState.RETURNED
            measurement.returned_by = actor
            measurement.returned_at = timezone.now()
            measurement.return_reason = opinion
            measurement.save()
    notify(
        period.submitted_by,
        key=f"planning-monitoring-decision:{decision.pk}",
        # One message per outcome: the participle agrees with the subject in every language.
        title=format_lazy(
            gettext_lazy("Report approved: {value0}")
            if outcome == PlanningDecisionOutcome.APPROVED
            else gettext_lazy("Report returned: {value0}"),
            value0=f"{period.plan_revision.plan.code}",
        ),
        message=opinion,
        link=reverse("management:planning-monitoring-detail", args=[period.pk]),
        severity=(
            NotificationSeverity.INFO
            if outcome == PlanningDecisionOutcome.APPROVED
            else NotificationSeverity.WARNING
        ),
        about=None if outcome == PlanningDecisionOutcome.APPROVED else period,
    )
    record_transition(period, actor, f"PLANNING_MONITORING_{outcome}", metadata={"decision_id": decision.pk})
    return period


def preferred_public_artifact(revision: ICTPlanRevision) -> PlanningArtifact | None:
    return (
        revision.artifacts.filter(
            kind=PlanningArtifactKind.SIGNED_PUBLIC, state=PlanningArtifactState.READY
        ).first()
        or revision.artifacts.filter(
            kind=PlanningArtifactKind.GENERATED_PUBLIC, state=PlanningArtifactState.READY
        ).first()
    )


def _mapped_pk(mapping, pk):
    """The clone's pk for a source pk, or the pk itself when it was not cloned (or is None)."""
    return mapping[pk].pk if pk in mapping else pk


def next_revision_number(revisions) -> int:
    """The number after the highest one taken; a discarded revision keeps its number."""
    return (revisions.aggregate(value=Max("revision"))["value"] or 0) + 1


def _clone_row(instance, **overrides):
    values = {}
    for field in instance._meta.concrete_fields:
        if field.primary_key or field.auto_created or field.name in {"created_at", "updated_at"}:
            continue
        values[field.attname] = getattr(instance, field.attname)
    values.update(overrides)
    clone = type(instance)(**values)
    # A copy keeps rows already accepted, even if the cycle scope or references changed since.
    clone._cloned = True
    clone.save()
    return clone


def _clone_foundation(
    source: PlanningFoundationRevision,
    actor,
    *,
    campaign_starts_on,
    campaign_ends_on,
) -> PlanningFoundationRevision:
    foundation = PlanningFoundationRevision.objects.create(
        cycle=source.cycle,
        revision=next_revision_number(source.cycle.foundation_revisions),
        predecessor=source,
        state=PlanningFoundationState.PREPARATION_DRAFT,
        methodology=source.methodology,
        organizational_strategies=source.organizational_strategies,
        work_plan=source.work_plan,
        ict_mission=source.ict_mission,
        ict_vision=source.ict_vision,
        value_chain=source.value_chain,
        preparation_visibility=source.preparation_visibility,
        work_start=source.work_start,
        work_end=source.work_end,
        previous_plan_results=source.previous_plan_results,
        ict_organization=source.ict_organization,
        execution_capacity=source.execution_capacity,
        diagnosis_visibility=source.diagnosis_visibility,
        created_by=actor,
    )
    institutional_version_map = {}
    for source_document in PlanningGuidingDocument.objects.filter(foundation=source).select_related(
        "document_revision__document__current_revision"
    ):
        current_revision = source_document.document_revision.document.current_revision
        if current_revision is None:
            continue
        _clone_row(
            source_document,
            foundation_id=foundation.pk,
            document_revision_id=current_revision.pk,
        )
        current_versions = {
            item.objective_id: item for item in current_revision.institutional_objective_versions.all()
        }
        for old_version in source_document.document_revision.institutional_objective_versions.all():
            replacement = current_versions.get(old_version.objective_id)
            if replacement:
                institutional_version_map[old_version.pk] = replacement
    for model in [
        PlanningReferenceDocument,
        PlanningPrinciple,
        PlanningSWOTItem,
        PlanningFoundationSection,
        PlanningPriorityCriterion,
        PlanningStakeholder,
        PlanningMaturityAssessment,
    ]:
        for item in model.objects.filter(foundation=source):
            _clone_row(item, foundation_id=foundation.pk)
    for item in PlanningCapabilityAssessment.objects.filter(foundation=source):
        cloned = _clone_row(item, foundation_id=foundation.pk)
        for field in (
            "services",
            "products",
            "applications",
            "configuration_items",
            "governance_risks",
            "value_streams",
        ):
            getattr(cloned, field).set(getattr(item, field).all())

    source_campaign = getattr(source, "need_campaign", None)
    if source_campaign:
        campaign = PlanningNeedCampaign.objects.create(
            foundation=foundation,
            title=source_campaign.title,
            instructions=source_campaign.instructions,
            starts_on=campaign_starts_on,
            ends_on=campaign_ends_on,
            state=PlanningNeedCampaignState.DRAFT,
            created_by=actor,
        )
        criterion_by_code = {
            item.code: item for item in PlanningPriorityCriterion.objects.filter(foundation=foundation)
        }
        for need in source_campaign.needs.filter(state=PlanningNeedState.ACCEPTED):
            cloned_need = _clone_row(
                need,
                campaign_id=campaign.pk,
                merged_into_id=None,
                state=PlanningNeedState.DRAFT,
            )
            clone_need_items(need, cloned_need)
            cloned_need.services.set(need.services.all())
            cloned_need.products.set(need.products.all())
            cloned_need.applications.set(need.applications.all())
            cloned_need.configuration_items.set(need.configuration_items.all())
            cloned_need.processes.set(need.processes.all())
            cloned_need.contracts.set(need.contracts.all())
            for alignment in need.institutional_alignments.all():
                replacement = institutional_version_map.get(alignment.institutional_objective_version_id)
                if replacement:
                    PlanningNeedAlignment.objects.create(
                        need=cloned_need,
                        institutional_objective_version=replacement,
                        rationale=alignment.rationale,
                        visibility=alignment.visibility,
                    )
            cloned_need.state = PlanningNeedState.ACCEPTED
            cloned_need.save(update_fields=["state", "updated_at"])
            for score in need.scores.select_related("criterion"):
                PlanningNeedScore.objects.create(
                    need=cloned_need,
                    criterion=criterion_by_code[score.criterion.code],
                    value=score.value,
                    rationale=score.rationale,
                    scored_by=score.scored_by,
                )
    return foundation


def _clone_plan_contents(
    source: ICTPlanRevision,
    target: ICTPlanRevision,
    *,
    need_by_key: dict[tuple[str, str], PlanningNeed],
    actor=None,
) -> None:
    for disposition in PlanningNeedDisposition.objects.filter(plan_revision=source).select_related("need"):
        need = need_by_key.get((str(disposition.need.unit_id), disposition.need.code))
        if need:
            _clone_row(disposition, plan_revision_id=target.pk, need_id=need.pk)
    annex_map = {
        item.pk: _clone_row(item, plan_revision_id=target.pk)
        for item in pdca.m.PlanningAnnex.objects.filter(plan_revision=source)
    }
    theme_map = {
        item.pk: _clone_row(item, plan_revision_id=target.pk)
        for item in PlanningStrategicTheme.objects.filter(plan_revision=source)
    }
    objective_map = {}
    target_institutional_versions = {
        item.objective_id: item
        for item in InstitutionalObjectiveVersion.objects.filter(
            document_revision__planning_sources__foundation=target.foundation
        )
    }
    for item in ICTStrategicObjectiveVersion.objects.filter(plan_revision=source):
        cloned = _clone_row(
            item,
            plan_revision_id=target.pk,
            theme_id=theme_map[item.theme_id].pk if item.theme_id else None,
        )
        cloned.services.set(item.services.all())
        cloned.products.set(item.products.all())
        cloned.applications.set(item.applications.all())
        cloned.configuration_items.set(item.configuration_items.all())
        cloned.processes.set(item.processes.all())
        for alignment in item.institutional_alignments.select_related("institutional_objective_version"):
            replacement = target_institutional_versions.get(
                alignment.institutional_objective_version.objective_id
            )
            if replacement:
                ICTObjectiveAlignment.objects.create(
                    ict_objective_version=cloned,
                    institutional_objective_version=replacement,
                    contribution=alignment.contribution,
                    visibility=alignment.visibility,
                    sort_order=alignment.sort_order,
                )
        objective_map[item.pk] = cloned
    indicator_map = {}
    strategic_action_map = {}
    goal_map = {}
    retargeting = bool(
        source.strategic_plan_revision_id != target.strategic_plan_revision_id
        and target.strategic_plan_revision_id
    )
    if retargeting:
        # A tactical revision can resume after its authorizing strategy was superseded.
        replacements = {
            item.objective_id: item
            for item in ICTStrategicObjectiveVersion.objects.filter(
                plan_revision=target.strategic_plan_revision
            )
        }
        for item in ICTStrategicObjectiveVersion.objects.filter(plan_revision=source.strategic_plan_revision):
            if replacement := replacements.get(item.objective_id):
                objective_map[item.pk] = replacement
        # Goals carry no lineage: match by the objective's lineage plus the goal code.
        replacement_goals = {
            (goal.strategic_objective.objective_id, goal.code): goal
            for goal in PlanningGoal.objects.filter(
                plan_revision=target.strategic_plan_revision, strategic_objective__isnull=False
            ).select_related("strategic_objective")
        }
        for goal in PlanningGoal.objects.filter(
            plan_revision=source.strategic_plan_revision, strategic_objective__isnull=False
        ).select_related("strategic_objective"):
            if replacement := replacement_goals.get((goal.strategic_objective.objective_id, goal.code)):
                goal_map[goal.pk] = replacement
        for action in PlanningAction.objects.filter(plan_revision=target.strategic_plan_revision):
            predecessor = action.predecessor_action
            while predecessor:
                strategic_action_map[predecessor.pk] = action.pk
                predecessor = predecessor.predecessor_action
    tactical_map = {}
    for item in PlanningTacticalObjective.objects.filter(plan_revision=source):
        if retargeting and item.strategic_objective_id and item.strategic_objective_id not in objective_map:
            continue
        cloned = _clone_row(
            item,
            plan_revision_id=target.pk,
            strategic_objective_id=_mapped_pk(objective_map, item.strategic_objective_id),
        )
        cloned.programs.set(item.programs.all())
        tactical_map[item.pk] = cloned
    operational_map = {
        item.pk: _clone_row(
            item,
            plan_revision_id=target.pk,
            tactical_objective_id=tactical_map[item.tactical_objective_id].pk,
        )
        for item in PlanningOperationalObjective.objects.filter(plan_revision=source)
        if item.tactical_objective_id in tactical_map
    }

    def _map_parent(mapping, pk):
        if pk is None:
            return None
        if pk in mapping:
            return mapping[pk].pk
        return None if retargeting else pk

    def parents(item, strategic_field):
        return {
            f"{strategic_field}_id": _map_parent(objective_map, getattr(item, f"{strategic_field}_id")),
            "tactical_objective_id": _map_parent(tactical_map, item.tactical_objective_id),
            "operational_objective_id": _map_parent(operational_map, item.operational_objective_id),
        }

    def _has_parent(item, strategic_field):
        return any(
            (
                getattr(item, f"{strategic_field}_id"),
                item.tactical_objective_id,
                item.operational_objective_id,
            )
        )

    def _mapped_goals(goals_iterable):
        mapped = []
        for goal in goals_iterable:
            if goal.pk in goal_map:
                mapped.append(goal_map[goal.pk])
            elif not retargeting and goal.plan_revision_id != source.pk:
                mapped.append(goal)
        return mapped

    for item in PlanningIndicatorCommitment.objects.filter(plan_revision=source):
        mapped_parents = parents(item, "objective")
        if _has_parent(item, "objective") and not any(mapped_parents.values()):
            continue
        indicator_map[item.pk] = _clone_row(item, plan_revision_id=target.pk, **mapped_parents)

    for item in PlanningGoal.objects.filter(plan_revision=source):
        mapped_parents = parents(item, "strategic_objective")
        if _has_parent(item, "strategic_objective") and not any(mapped_parents.values()):
            continue
        goal = _clone_row(item, plan_revision_id=target.pk, **mapped_parents)
        goal.indicator_commitments.set(
            indicator_map[value.pk] for value in item.indicator_commitments.all() if value.pk in indicator_map
        )
        goal_map[item.pk] = goal

    solution_map, option_map = {}, {}
    for original in PlanningSolution.objects.filter(plan_revision=source):
        cloned = _clone_row(
            original,
            plan_revision_id=target.pk,
            predecessor_id=original.pk,
            selected_option_id=None,
            state="DRAFT",
            decided_by_id=None,
            decided_at=None,
            decision_reason="",
        )
        cloned.needs.set(
            need_by_key[(str(n.unit_id), n.code)]
            for n in original.needs.all()
            if (str(n.unit_id), n.code) in need_by_key
        )
        cloned.goals.set(_mapped_goals(original.goals.all()))
        for option in original.options.all():
            option_map[option.pk] = _clone_row(option, solution_id=cloned.pk)
        solution_map[original.pk] = cloned

    action_map = {}
    for item in PlanningAction.objects.filter(plan_revision=source):
        mapped_parents = parents(item, "objective")
        if _has_parent(item, "objective") and not any(mapped_parents.values()):
            continue
        mapped_goal_id = None
        if item.goal_id:
            if item.goal_id in goal_map:
                mapped_goal_id = goal_map[item.goal_id].pk
            elif not retargeting and item.goal.plan_revision_id != source.pk:
                mapped_goal_id = item.goal_id
        action = _clone_row(
            item,
            plan_revision_id=target.pk,
            goal_id=mapped_goal_id,
            **mapped_parents,
            predecessor_action_id=item.pk,
            solution_id=solution_map[item.solution_id].pk if item.solution_id in solution_map else None,
            strategic_action_id=strategic_action_map.get(item.strategic_action_id, item.strategic_action_id),
            annex_id=annex_map[item.annex_id].pk if item.annex_id else None,
        )
        action.needs.set(
            need_by_key[(str(need.unit_id), need.code)]
            for need in item.needs.all()
            if (str(need.unit_id), need.code) in need_by_key
        )
        action.contributing_goals.set(_mapped_goals(item.contributing_goals.all()))
        action.services.set(item.services.all())
        action.products.set(item.products.all())
        action.applications.set(item.applications.all())
        action.configuration_items.set(item.configuration_items.all())
        action.processes.set(item.processes.all())
        action.contracts.set(item.contracts.all())
        action.governance_risks.set(item.governance_risks.all())
        action.linked_indicators.set(item.linked_indicators.all())
        clone_action_items(item, action, need_by_key)
        action_map[item.pk] = action

    for item in pdca.m.PlanningManagementCommitment.objects.filter(plan_revision=source):
        if item.action_id not in action_map:
            continue
        _clone_row(item, plan_revision_id=target.pk, action_id=action_map[item.action_id].pk)

    for item in PlanningMilestone.objects.filter(plan_revision=source):
        if item.action_id not in action_map:
            continue
        _clone_row(
            item,
            plan_revision_id=target.pk,
            action_id=action_map[item.action_id].pk,
        )
    # Same foundation: keep the capability. A new foundation has its own diagnosis: relink the capability
    # by title and category when that match is unique, otherwise leave it blank.
    capabilities = {}
    if target.foundation_id != source.foundation_id:
        for item in PlanningCapabilityAssessment.objects.filter(foundation=target.foundation):
            key = (item.title, item.category)
            capabilities[key] = None if key in capabilities else item.pk
    for item in PlanningPersonnelAction.objects.filter(plan_revision=source).select_related("capability"):
        capability_id = item.capability_id
        if capability_id and target.foundation_id != source.foundation_id:
            capability_id = capabilities.get((item.capability.title, item.capability.category))
        personnel_action = _clone_row(
            item,
            plan_revision_id=target.pk,
            capability_id=capability_id,
            action_id=action_map[item.action_id].pk if item.action_id in action_map else None,
        )
        personnel_action.needs.set(
            need_by_key[(str(need.unit_id), need.code)]
            for need in item.needs.all()
            if (str(need.unit_id), need.code) in need_by_key
        )
    for item in PlanningBudgetItem.objects.filter(plan_revision=source):
        _clone_row(
            item,
            plan_revision_id=target.pk,
            action_id=action_map[item.action_id].pk if item.action_id in action_map else None,
        )
    for item in PlanningCriticalSuccessFactor.objects.filter(plan_revision=source):
        _clone_row(item, plan_revision_id=target.pk)
    for item in PlanningRisk.objects.filter(plan_revision=source):
        _clone_row(
            item,
            plan_revision_id=target.pk,
            action_id=action_map[item.action_id].pk if item.action_id in action_map else None,
        )

    for item in PlanningResourceEnvelope.objects.filter(plan_revision=source):
        _clone_row(item, plan_revision_id=target.pk)
    for item in PlanningStrategicReference.objects.filter(plan_revision=source):
        _clone_row(
            item,
            plan_revision_id=target.pk,
            goal_id=goal_map[item.goal_id].pk if item.goal_id in goal_map else None,
        )
    for item in PlanningPlanSection.objects.filter(plan_revision=source):
        _clone_row(item, plan_revision_id=target.pk)

    scenario_map = {}
    for scenario in source.architecture_scenarios.all():
        cloned_scenario = _clone_row(scenario, plan_revision_id=target.pk)
        scenario_map[scenario.pk] = cloned_scenario
        for transition in scenario.transitions.prefetch_related("addressed_gaps"):
            if transition.action_id not in action_map:
                continue
            cloned_transition = _clone_row(
                transition, scenario_id=cloned_scenario.pk, action_id=action_map[transition.action_id].pk
            )
            cloned_transition.addressed_gaps.set(transition.addressed_gaps.all())
    for assessment in source.solution_assessments.select_related("solution"):
        cloned_assessment = _clone_row(
            assessment,
            plan_revision_id=target.pk,
            scenario_id=scenario_map[assessment.scenario_id].pk if assessment.scenario_id else None,
            solution_id=solution_map[assessment.solution_id].pk
            if assessment.solution_id in solution_map
            else None,
            option_id=option_map[assessment.option_id].pk
            if assessment.option_id in option_map
            else assessment.option_id,
            state="DRAFT",
            completed_by_id=None,
            completed_at=None,
        )
        for field in ASSESSMENT_RELATIONS:
            getattr(cloned_assessment, field).set(getattr(assessment, field).all())
        _inherit_selection(
            assessment,
            cloned_assessment,
            actor,
            metadata={"from_solution": str(assessment.solution_id), "from_revision": source.revision},
        )
    pending_improvements = (
        pdca.m.PlanningImprovement.objects.filter(
            Q(review__period__plan_revision=source)
            | Q(
                planning_proposals__plan_revision=source,
                planning_proposals__disposition__in=["INCLUDE", "DEFER"],
            ),
            completed_at__isnull=True,
        )
        .select_related("review__action__annex")
        .distinct()
    )
    earlier_proposals = {
        proposal.improvement_id: proposal
        for proposal in pdca.m.PlanningImprovementProposal.objects.filter(plan_revision=source)
    }
    for improvement in pending_improvements:
        action = improvement.review.action
        restricted = (
            action.visibility == "RESTRICTED"
            or (action.annex_id and action.annex.visibility == "RESTRICTED")
            or action.management_commitments.filter(visibility="RESTRICTED").exists()
        )
        # A decided proposal stays decided, on the copy of its action; one whose action was not
        # copied is decided again (R7-PLAN-03).
        decision = {}
        earlier = earlier_proposals.get(improvement.pk)
        if earlier and (earlier.action_id is None or earlier.action_id in action_map):
            decision = {
                "disposition": earlier.disposition,
                "rationale": earlier.rationale,
                "action_id": _mapped_pk(action_map, earlier.action_id),
            }
        pdca.m.PlanningImprovementProposal.objects.create(
            plan_revision=target,
            improvement=improvement,
            description=improvement.description,
            visibility="RESTRICTED" if restricted else "INTERNAL",
            **decision,
        )


ASSESSMENT_RELATIONS = ("elements", "contracts", "risks", "controls", "continuity_plans", "projects")


def _inherit_selection(assessment, copy, actor, *, metadata):
    """Keep the consolidated assessment and the choice of a solution copied unchanged.

    A revision copy (PLAN2-01) and a tactical detail of a strategic choice (PLAN-03) then need neither
    again; any later edit makes the copy's snapshot stale as usual.
    """
    from governance import architecture_models

    original = assessment.solution
    if not (
        original is not None
        and assessment.state == "COMPLETE"
        and original.state == "SELECTED"
        and original.selected_option_id == assessment.option_id
        and assessment.snapshot == assessment_definition(assessment)
        and _same_content(assessment.snapshot, definition := assessment_definition(copy))
    ):
        return False
    architecture_models.PlanningSolutionAssessment.objects.filter(pk=copy.pk).update(
        state="COMPLETE",
        snapshot=definition,
        completed_by_id=assessment.completed_by_id,
        completed_at=assessment.completed_at,
    )
    PlanningSolution.objects.filter(pk=copy.solution_id).update(
        selected_option_id=copy.option_id,
        state="SELECTED",
        decided_by_id=original.decided_by_id,
        decided_at=original.decided_at,
        decision_reason=original.decision_reason,
    )
    record_transition(
        PlanningSolution.objects.get(pk=copy.solution_id),
        actor,
        "SOLUTION_SELECTION_INHERITED",
        metadata=metadata,
    )
    return True


def _same_content(first, second):
    """Whether two definitions match once the row identifiers a clone renews are set aside."""

    def content(value):
        if isinstance(value, dict):
            return {
                key: content(item)
                for key, item in value.items()
                if key not in {"id", "inventory_id", "option_id"}
            }
        if isinstance(value, list):
            # Rows are listed by primary key, which a clone renews: compare them as a set.
            return sorted(
                (content(item) for item in value),
                key=lambda item: json.dumps(item, sort_keys=True, default=str),
            )
        return value

    return content(first) == content(second)


def plan_revision_source(plan):
    if plan.current_revision_id:
        return plan.current_revision
    if plan.kind == ICTPlanKind.TACTICAL:
        return plan.revisions.filter(state=ICTPlanRevisionState.SUPERSEDED).order_by("-revision").first()
    return None


def plan_revision_defaults(plan, *, start_date=None):
    """Editable creation defaults shared by forms, API commands and domain writes."""
    source = plan_revision_source(plan)
    interval = min(12, plan.cycle.template.maximum_review_interval_months)
    if source:
        values = {
            name: getattr(source, name)
            for name in (
                "start_date",
                "end_date",
                "presentation",
                "introduction",
                "terms_and_abbreviations",
                "narrative_visibility",
                "no_personnel_reason",
                "no_budget_reason",
                "strategic_plan_revision",
            )
        }
        values["next_review"] = source.next_review
        # A copied revision keeps the source's personnel and budget items, so a declaration
        # that there are none would contradict the copy and block its submission: drop it here,
        # at the copy, instead of leaving the conflict for whoever submits the revision.
        if PlanningPersonnelAction.objects.filter(plan_revision=source).exists():
            values["no_personnel_reason"] = ""
        if PlanningBudgetItem.objects.filter(plan_revision=source).exists():
            values["no_budget_reason"] = ""
        # An in-force tactical revision may still follow a superseded strategy (tactical_holds): its successor
        # follows the one in force.
        if plan.kind == ICTPlanKind.TACTICAL and (
            not plan.current_revision_id
            or getattr(source.strategic_plan_revision, "state", None) != ICTPlanRevisionState.APPROVED
        ):
            values["strategic_plan_revision"] = ICTPlanRevision.objects.filter(
                plan__cycle=plan.cycle, plan__kind=ICTPlanKind.STRATEGIC, state=ICTPlanRevisionState.APPROVED
            ).first()
        return values
    strategic = (
        ICTPlanRevision.objects.filter(
            plan__cycle=plan.cycle,
            plan__kind=ICTPlanKind.STRATEGIC,
            state=ICTPlanRevisionState.APPROVED,
        ).first()
        if plan.kind == ICTPlanKind.TACTICAL
        else None
    )
    start = start_date or (
        max(timezone.localdate(), strategic.start_date) if strategic else timezone.localdate()
    )
    end = planning_period_end(start, 12 if plan.kind == ICTPlanKind.TACTICAL else 60)
    values = {"start_date": start, "end_date": end, "next_review": min(_add_months(start, interval), end)}
    if strategic:
        values["strategic_plan_revision"] = strategic
    return values


@transaction.atomic
def create_plan_revision(plan, actor, **values):
    from governance.services import architecture

    architecture.lock()
    # Advisory lock precedes cycle and plan locks, including nested content copies.
    cycle = PlanningCycle.objects.select_for_update().get(pk=plan.cycle_id)
    ensure_cycle_manager(actor, cycle, action="create")
    plan = (
        ICTPlan.objects.select_for_update(of=("self",))
        .select_related("current_revision", "cycle__template")
        .get(pk=plan.pk)
    )
    if plan.revisions.filter(state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"]).exists():
        raise ValidationError(gettext("This plan already has a revision in progress."))
    allowed = {
        "semver",
        "foundation",
        "start_date",
        "end_date",
        "next_review",
        "strategic_plan_revision",
        "presentation",
        "introduction",
        "terms_and_abbreviations",
        "narrative_visibility",
        "no_personnel_reason",
        "no_budget_reason",
    }
    if set(values) - allowed:
        raise ValidationError(gettext("Unsupported revision fields."))
    defaults = plan_revision_defaults(plan, start_date=values.get("start_date"))
    defaults.update(values)
    if "end_date" in values and "next_review" not in values:
        defaults["next_review"] = min(defaults["next_review"], values["end_date"])
    defaults["foundation"] = defaults.get("foundation") or cycle.current_foundation
    source = plan_revision_source(plan)
    revision = ICTPlanRevision(
        plan=plan,
        predecessor=source,
        revision=next_revision_number(plan.revisions),
        created_by=actor,
        **defaults,
    )
    revision.save()
    if source and source.origin == ICTPlanOrigin.NATIVE:
        needs = PlanningNeed.objects.filter(
            campaign__foundation=revision.foundation, state=PlanningNeedState.ACCEPTED
        )
        _clone_plan_contents(
            source, revision, need_by_key={(str(n.unit_id), n.code): n for n in needs}, actor=actor
        )
        _carry_execution_links(revision, actor)
    record_transition(revision, actor, "PLANNING_PLAN_REVISE")
    return revision


def _carry_execution_links(revision, actor):
    """Running projects, tasks and routines keep executing the cloned actions (in-cycle or annual).

    The submission lists the inherited links as information; a draft's links only gate starts
    once the revision is authorized.
    """
    from work.models import (
        TERMINAL_PROJECT_STATUSES,
        TERMINAL_TASK_STATUSES,
        PlanningActionProjectLink,
        PlanningActionRoutineLink,
        PlanningActionTaskLink,
    )

    # Skipped: closed work, and task links a standalone activity no longer satisfies (eligible_targets).
    kinds = (
        (PlanningActionProjectLink, "project", Q(project__status__in=TERMINAL_PROJECT_STATUSES), ()),
        (
            PlanningActionTaskLink,
            "task",
            Q(task__status__in=TERMINAL_TASK_STATUSES)
            | Q(task__project__isnull=False)
            | ~Q(task__structure_type="ACTIVITY")
            | Q(task__routine_occurrence__isnull=False),
            ("kind",),
        ),
        (PlanningActionRoutineLink, "routine", Q(routine__state="CLOSED"), ()),
    )
    actions = PlanningAction.objects.filter(plan_revision=revision, predecessor_action__isnull=False)
    for action in actions:
        for model, field, closed, kept in kinds:
            for link in model.objects.filter(action_id=action.predecessor_action_id).exclude(closed):
                # The confirmed scope carries over; only the solution is this revision's copy.
                snapshot = link.scope_snapshot and {
                    **link.scope_snapshot,
                    "solution": str(action.solution_id),
                }
                model.objects.create(
                    action=action,
                    created_by=actor,
                    scope_snapshot=snapshot,
                    **{f"{field}_id": getattr(link, f"{field}_id")},
                    **{name: getattr(link, name) for name in kept},
                )


def next_tactical_defaults(plan):
    if (
        plan.kind != ICTPlanKind.TACTICAL
        or not plan.current_revision_id
        or plan.current_revision.state != ICTPlanRevisionState.APPROVED
    ):
        raise ValidationError(gettext("Select an approved tactical plan to create the next period."))
    start = plan.current_revision.end_date + timedelta(days=1)
    end = planning_period_end(start, 12)
    unit = plan.unit
    return {
        "code": f"{plan.cycle.code}-TACT{f'-{unit.code}' if unit else ''}-{start.year}"[:60],
        "title": f"{plan.cycle.title}{f' — {unit.name}' if unit else ''} — {start.year}"[:255],
        "start_date": start,
        "end_date": end,
        "next_review": min(
            _add_months(start, min(12, plan.cycle.template.maximum_review_interval_months)), end
        ),
    }


@transaction.atomic
def create_next_tactical_plan(plan, actor, *, code, title, start_date=None, end_date=None, next_review=None):
    from governance.services import architecture

    architecture.lock()
    cycle = PlanningCycle.objects.select_for_update().get(pk=plan.cycle_id)
    ensure_cycle_manager(actor, cycle, action="create")
    plan = (
        ICTPlan.objects.select_for_update(of=("self",))
        .select_related("current_revision", "cycle")
        .get(pk=plan.pk)
    )
    defaults = next_tactical_defaults(plan)
    source = plan.current_revision
    start = start_date or defaults["start_date"]
    end = end_date or planning_period_end(start, 12)
    if start <= source.end_date:
        raise ValidationError(
            {"start_date": gettext("The next tactical period must start after this plan ends.")}
        )
    target = create_tactical_plan(
        actor, cycle, code, title, plan.approval_body or cycle.final_body, plan.unit
    )
    revision = create_plan_revision(
        target,
        actor,
        start_date=start,
        end_date=end,
        next_review=next_review
        or min(_add_months(start, min(12, cycle.template.maximum_review_interval_months)), end),
        presentation=source.presentation,
        introduction=source.introduction,
    )
    record_transition(target, actor, "PLANNING_NEXT_TACTICAL", metadata={"source_plan_id": str(plan.pk)})
    return revision


def annual_review_in_progress(cycle) -> bool:
    return cycle.foundation_revisions.filter(
        state__in=[
            PlanningFoundationState.PREPARATION_DRAFT,
            PlanningFoundationState.PREPARATION_REVIEW,
            PlanningFoundationState.PREPARATION_RETURNED,
            PlanningFoundationState.DIAGNOSIS_DRAFT,
            PlanningFoundationState.INVENTORY_REVIEW,
            PlanningFoundationState.INVENTORY_RETURNED,
        ]
    ).exists()


def plan_revisions_in_progress(cycle):
    """The cycle's plan revisions still in preparation or deliberation: the annual review waits for them
    to be approved or discarded (R9-PLAN-01)."""
    return (
        ICTPlanRevision.objects.filter(
            plan__cycle=cycle, state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"]
        )
        .select_related("plan")
        .order_by("plan__kind", "plan__code")
    )


def revision_reference(revision) -> str:
    return gettext("Revision %(revision)s of %(plan)s") % {
        "revision": revision.revision,
        "plan": revision.plan.code,
    }


def revision_in_progress_message(revision) -> str:
    return gettext("%(reference)s is in progress: approve or discard it before the annual review.") % {
        "reference": revision_reference(revision)
    }


@transaction.atomic
def clone_annual_cycle(
    cycle: PlanningCycle,
    actor,
    *,
    campaign_starts_on=None,
    campaign_ends_on=None,
    coordinated=False,
) -> tuple[PlanningFoundationRevision, list[ICTPlanRevision]]:
    from governance.services import architecture
    from work.reconciliation import deferred_responsibilities

    with deferred_responsibilities():
        architecture.lock()
        cycle = (
            PlanningCycle.objects.select_for_update(of=("self",))
            .select_related(
                "current_foundation",
                "template",
            )
            .get(pk=cycle.pk)
        )
        ensure_cycle_manager(actor, cycle, action="create")
        source = cycle.current_foundation
        if source is None or source.state != PlanningFoundationState.READY:
            raise ValidationError(gettext("The cycle needs an approved basis to start the annual review."))
        if annual_review_in_progress(cycle):
            raise ValidationError(gettext("The cycle already has an annual review in progress."))
        today = timezone.localdate()
        campaign_starts_on = campaign_starts_on or today
        campaign_ends_on = campaign_ends_on or today + timedelta(days=30)
        if campaign_ends_on < campaign_starts_on:
            raise ValidationError(gettext("The end of the campaign cannot precede the beginning."))
        foundation = _clone_foundation(
            source,
            actor,
            campaign_starts_on=campaign_starts_on,
            campaign_ends_on=campaign_ends_on,
        )
        campaign = getattr(foundation, "need_campaign", None)
        need_by_key = {
            (str(item.unit_id), item.code): item
            for item in (campaign.needs.all() if campaign else PlanningNeed.objects.none())
        }
        revisions = []
        plans = list(cycle.plans.select_related("current_revision").order_by("kind"))
        if not coordinated:
            plans = [p for p in plans if p.kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}]
        for plan in plans:
            if pending := plan.revisions.filter(
                state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"]
            ).first():
                raise ValidationError(revision_in_progress_message(pending))
            predecessor = plan.current_revision
            if predecessor is None or predecessor.origin == ICTPlanOrigin.LEGACY:
                continue
            next_review = min(
                predecessor.end_date,
                _add_months(
                    predecessor.next_review,
                    min(12, cycle.template.maximum_review_interval_months),
                ),
            )
            revision = ICTPlanRevision.objects.create(
                plan=plan,
                foundation=foundation,
                revision=next_revision_number(plan.revisions),
                origin=ICTPlanOrigin.NATIVE,
                predecessor=predecessor,
                # The strategy in force, even when the in-force tactical revision still follows a superseded one.
                strategic_plan_revision=(
                    predecessor.strategic_plan_revision
                    and predecessor.strategic_plan_revision.plan.current_revision
                ),
                start_date=predecessor.start_date,
                end_date=predecessor.end_date,
                next_review=next_review,
                presentation=predecessor.presentation,
                introduction=predecessor.introduction,
                terms_and_abbreviations=predecessor.terms_and_abbreviations,
                narrative_visibility=predecessor.narrative_visibility,
                # As in plan_revision_defaults: cloned items repeal the absence declarations.
                no_personnel_reason=(
                    ""
                    if PlanningPersonnelAction.objects.filter(plan_revision=predecessor).exists()
                    else predecessor.no_personnel_reason
                ),
                no_budget_reason=(
                    ""
                    if PlanningBudgetItem.objects.filter(plan_revision=predecessor).exists()
                    else predecessor.no_budget_reason
                ),
                created_by=actor,
            )
            _clone_plan_contents(predecessor, revision, need_by_key=need_by_key, actor=actor)
            _carry_execution_links(revision, actor)
            revisions.append(revision)
        record_transition(
            foundation,
            actor,
            "PLANNING_ANNUAL_CLONE",
            metadata={"plan_revision_ids": [str(item.pk) for item in revisions]},
        )
        return foundation, revisions


def schedule_planning_alerts() -> dict[str, int]:
    from governance.services.risk_planning import settle_coverage_requests

    pdca.schedule_authorization_alerts()
    with transaction.atomic():
        # Coverage that starts today, or came without an approval, fulfils its requests here.
        lock_graph()
        settle_coverage_requests()
    today = timezone.localdate()
    horizon = today + timedelta(days=15)
    counts = {"campaigns": 0, "actions": 0, "milestones": 0, "periods": 0, "reviews": 0}
    campaigns = PlanningNeedCampaign.objects.filter(
        state=PlanningNeedCampaignState.OPEN, ends_on__range=(today, horizon)
    ).select_related("foundation__cycle__owner")
    for campaign in campaigns:
        days = (campaign.ends_on - today).days
        notify(
            campaign.foundation.cycle.owner,
            key=f"planning-campaign-due:{campaign.pk}:{campaign.ends_on}",
            title=format_lazy(
                ngettext_lazy(
                    "Need collection closes in {days} day", "Need collection closes in {days} days", days
                ),
                days=days,
            ),
            message=campaign.title,
            link=_planning_cycle_link(campaign.foundation.cycle_id, "needs", foundation=campaign.foundation),
            severity=NotificationSeverity.WARNING,
        )
        counts["campaigns"] += 1
        if days <= 3:
            # Contributors hear it too, close to the deadline, once per deadline.
            for contributor in need_campaign_contributors(campaign):
                notify(
                    contributor,
                    key=f"planning-campaign-closing:{campaign.pk}:{campaign.ends_on}:{contributor.pk}",
                    title=format_lazy(
                        ngettext_lazy(
                            "Need collection closes in {days} day",
                            "Need collection closes in {days} days",
                            days,
                        ),
                        days=days,
                    ),
                    message=campaign.title,
                    link=_planning_cycle_link(
                        campaign.foundation.cycle_id, "needs", foundation=campaign.foundation
                    ),
                    severity=NotificationSeverity.WARNING,
                )
    actions = PlanningAction.objects.filter(
        plan_revision__state=ICTPlanRevisionState.APPROVED,
        planned_end__lt=today,
    ).select_related("owner", "plan_revision__plan")
    closed = {}

    def closed_action(revision, action_id):
        # Updates approved under the revisions this one revises count, as in exempt_monitoring_actions.
        if revision.pk not in closed:
            closed[revision.pk] = {
                pk
                for pk, update in approved_action_updates(revision).items()
                if update.status in {PlanningActionStatus.COMPLETED, PlanningActionStatus.CANCELLED}
            }
        return action_id in closed[revision.pk]

    for action in actions:
        if closed_action(action.plan_revision, action.pk):
            continue
        notify(
            action.owner,
            key=f"planning-action-overdue:{action.pk}:{action.planned_end}",
            title=format_lazy(gettext_lazy("Planned action expired: {value0}"), value0=f"{action.code}"),
            message=action.title,
            link=_planning_cycle_link(action.plan_revision.plan.cycle_id, "execution"),
            severity=NotificationSeverity.WARNING,
        )
        counts["actions"] += 1
    milestones = PlanningMilestone.objects.filter(
        plan_revision__state=ICTPlanRevisionState.APPROVED,
        due_date__lt=today,
    ).select_related("action__owner", "plan_revision__plan")
    for milestone in milestones:
        if closed_action(milestone.plan_revision, milestone.action_id):
            continue
        notify(
            milestone.action.owner,
            key=f"planning-milestone-overdue:{milestone.pk}:{milestone.due_date}",
            title=format_lazy(
                gettext_lazy("Planning milestone overdue: {value0}"), value0=f"{milestone.action.code}"
            ),
            message=milestone.title,
            link=_planning_cycle_link(
                milestone.plan_revision.plan.cycle_id, "execution", revision=milestone.plan_revision
            ),
            severity=NotificationSeverity.WARNING,
        )
        counts["milestones"] += 1
    periods = PlanningMonitoringPeriod.objects.filter(
        state__in=[PlanningMonitoringState.OPEN, PlanningMonitoringState.RETURNED],
        due_date__range=(today, horizon),
    ).select_related("plan_revision__plan__cycle__owner")
    for period in periods:
        notify(
            period.plan_revision.plan.cycle.owner,
            key=f"planning-period-due:{period.pk}:{period.due_date}",
            title=format_lazy(
                gettext_lazy("Follow-up to close: {value0}"), value0=f"{period.plan_revision.plan.code}"
            ),
            message=format_lazy(gettext_lazy("Deadline {value0}."), value0=localized_date(period.due_date)),
            link=reverse("management:planning-monitoring-detail", args=[period.pk]),
            severity=NotificationSeverity.WARNING,
        )
        counts["periods"] += 1
    for period in overdue_monitoring_periods(today).select_related("plan_revision__plan__cycle__owner"):
        # Once per deadline: a returned report given a new deadline is announced again.
        notify(
            period.plan_revision.plan.cycle.owner,
            key=f"planning-period-overdue:{period.pk}:{period.due_date}",
            title=format_lazy(
                gettext_lazy("Follow-up report overdue: {value0}"), value0=f"{period.plan_revision.plan.code}"
            ),
            message=format_lazy(gettext_lazy("Deadline {value0}."), value0=localized_date(period.due_date)),
            link=reverse("management:planning-monitoring-detail", args=[period.pk]),
            severity=NotificationSeverity.WARNING,
        )
        counts["periods"] += 1
    revisions = ICTPlanRevision.objects.filter(
        state=ICTPlanRevisionState.APPROVED, next_review__range=(today, horizon)
    ).select_related("plan__cycle__owner", "plan")
    for revision in revisions:
        notify(
            revision.plan.cycle.owner,
            key=f"planning-review-due:{revision.pk}:{revision.next_review}",
            title=format_lazy(gettext_lazy("Next annual review: {value0}"), value0=f"{revision.plan.code}"),
            message=format_lazy(
                gettext_lazy("Review up to {value0}."), value0=localized_date(revision.next_review)
            ),
            link=_planning_cycle_link(revision.plan.cycle_id, "versions", revision=revision),
            severity=NotificationSeverity.WARNING,
        )
        counts["reviews"] += 1
    return counts


def register_legacy_plan(
    plan: ICTPlan,
    actor,
    *,
    recorder,
    start_date,
    end_date,
    next_review,
    presentation: str,
    introduction: str,
    reference: str,
    decided_on,
    opinion: str,
    decision_upload=None,
    decision_evidence_url: str = "",
    signed_upload,
    public: bool = True,
    strategic_plan_revision: ICTPlanRevision | None = None,
) -> ICTPlanRevision:
    ensure_cycle_manager(actor, plan.cycle, action="import")
    # Inspect PDF uploads before taking row/audit locks.
    name, size, _mime, digest = inspect_safe_pdf(signed_upload, document_label=gettext("historical plan"))
    with transaction.atomic():
        plan = (
            ICTPlan.objects.select_for_update(of=("self",))
            .select_related("cycle__final_body")
            .get(pk=plan.pk)
        )
        ensure_cycle_manager(actor, plan.cycle, action="import")
        _validate_decision_recorder(recorder, actor, plan.cycle, plan.cycle.final_body)
        if plan.revisions.filter(
            state__in=[
                ICTPlanRevisionState.DRAFT,
                ICTPlanRevisionState.APPRAISAL,
                ICTPlanRevisionState.REVIEW,
                ICTPlanRevisionState.RETURNED,
            ]
        ).exists():
            raise ValidationError(gettext("The plan already has a review in progress."))
        revision = ICTPlanRevision(
            plan=plan,
            revision=next_revision_number(plan.revisions),
            origin=ICTPlanOrigin.LEGACY,
            strategic_plan_revision=strategic_plan_revision,
            start_date=start_date,
            end_date=end_date,
            next_review=next_review,
            presentation=presentation,
            introduction=introduction,
            created_by=actor,
        )
        revision.full_clean(exclude=["approval_carried_from"])
        revision.save()
        snapshot = {
            "plan": {
                "id": str(plan.pk),
                "revision_id": str(revision.pk),
                "code": plan.code,
                "title": plan.title,
                "unit": plan.unit.name if plan.unit_id else None,
                "kind": plan.kind,
                "revision": revision.revision,
                "semver": revision.semver,
                "origin": ICTPlanOrigin.LEGACY,
                "start_date": start_date,
                "end_date": end_date,
                "next_review": next_review,
                "presentation": presentation,
                "introduction": introduction,
            }
        }
        revision.snapshot = _json_ready(
            {
                "restricted": snapshot,
                "internal": snapshot,
                "public": snapshot if public else {},
            }
        )
        revision.content_hash = _plan_content_hash(revision)
        revision.snapshot_sha256 = _hash(revision.snapshot)
        revision.state = ICTPlanRevisionState.APPROVED
        revision.approved_by = actor
        revision.approved_at = timezone.now()
        _supersede_approved_plan_revisions(plan)
        revision.save(
            update_fields=[
                "snapshot",
                "content_hash",
                "snapshot_sha256",
                "state",
                "approved_by",
                "approved_at",
                "updated_at",
            ]
        )
        artifact = PlanningArtifact(
            plan_revision=revision,
            kind=(PlanningArtifactKind.SIGNED_PUBLIC if public else PlanningArtifactKind.SIGNED_INTERNAL),
            state=PlanningArtifactState.READY,
            file=signed_upload,
            filename=name,
            size=size,
            sha256=digest,
            generated_at=timezone.now(),
            uploaded_by=actor,
        )
        artifact.save()
        _create_decision(
            gate=PlanningGate.FINAL_DRAFT,
            target=revision,
            body=plan.cycle.final_body,
            outcome=PlanningDecisionOutcome.APPROVED,
            reference=reference,
            decided_on=decided_on,
            opinion=opinion,
            submitted_by=actor,
            recorded_by=recorder,
            snapshot_hash=revision.content_hash,
            upload=decision_upload,
            evidence_url=decision_evidence_url,
        )
        plan.current_revision = revision
        plan.save(update_fields=["current_revision", "updated_at"])
        record_transition(revision, actor, "PLANNING_LEGACY_REGISTER")
        return revision


def need_disposition_rows(revision, needs) -> list[dict]:
    """Accepted needs in priority order with their decision and whether an action covers them."""
    dispositions = {d.need_id: d for d in PlanningNeedDisposition.objects.filter(plan_revision=revision)}
    covered = {row["pk"] for row in covered_needs(revision)}
    scored = [(need, need.weighted_score) for need in needs if need.state == PlanningNeedState.ACCEPTED]
    scored.sort(
        key=lambda pair: (
            pair[0].manual_rank if pair[0].manual_rank is not None else 10**9,
            -pair[1],
            pair[0].code,
        )
    )
    return [
        {
            "need": need,
            "decision": dispositions.get(need.pk),
            "rank": need.manual_rank,
            "score": score,
            "covered": need.pk in covered,
        }
        for need, score in scored
    ]


def defer_needs_below_rank(revision, actor, *, rank: int, reason: str, needs):
    """Postpone every undecided, uncovered accepted need ranked below ``rank`` (cut-off line)."""
    from core.bulk import run_bulk

    ensure_cycle_manager(actor, revision.plan.cycle, action="update")
    if revision.state not in {ICTPlanRevisionState.DRAFT, ICTPlanRevisionState.RETURNED}:
        raise ValidationError(gettext("The contents of the plan cannot be changed in this state."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Justify the delay of necessity."))
    targets = [
        row["need"]
        for row in need_disposition_rows(revision, needs)
        if row["rank"] is not None
        and row["rank"] > rank
        and not row["covered"]
        and (row["decision"] is None or row["decision"].state == PlanningNeedDispositionState.PENDING)
    ]
    return run_bulk(
        targets,
        lambda need: set_need_disposition(
            revision, need, actor, state=PlanningNeedDispositionState.DEFERRED, reason=reason
        ),
    )


@transaction.atomic
def set_need_disposition(revision, need, actor, *, state, reason=""):
    lock_graph()
    revision = ICTPlanRevision.objects.select_for_update().select_related("plan__cycle").get(pk=revision.pk)
    ensure_cycle_manager(actor, revision.plan.cycle, action="update")
    if need.visibility == PlanningVisibility.RESTRICTED and not can_view_cycle(
        actor, revision.plan.cycle, restricted=True
    ):
        raise PermissionDenied(gettext("The need is restricted."))
    item = PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).first()
    if item is None:
        item = PlanningNeedDisposition(plan_revision=revision, need=need)
    item.state, item.reason = state, reason.strip()
    item.save()
    record_transition(item, actor, "PLANNING_NEED_DISPOSITION", metadata={"state": state})
    return item
