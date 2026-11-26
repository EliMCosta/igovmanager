from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext_lazy

from core.audit import digest, json_value
from core.localization import localized_choice_label
from core.models import CapabilityCode, NotificationSeverity
from core.permissions import has_action_capability, scope_queryset
from core.review import (
    notify,
    record_transition,
    request_subject,
    require_assigned_reviewer,
    settle_own_requests,
    settle_requests,
    validate_reviewer,
)
from governance.models import (
    AcceptanceRecommendation,
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractPerformanceReview,
    Criticality,
    DecisionStatus,
    EvaluationState,
    ExerciseOutcome,
    GovernanceBody,
    GovernanceDecision,
    IndicatorMeasurement,
    MeasurementResult,
    MeasurementState,
    NodeKind,
    SupplierEvaluation,
    TopologyReachability,
)
from governance.services.contracts import ensure_contract_open
from governance.services.topology import (
    impacted_business_services,
    impacted_it_processes,
    scoped_topology_nodes,
)
from work.project_services import lock_graph

INDICATOR_WRITE_ROLES = (CapabilityCode.INDICATORS_MANAGE,)
INDICATOR_REVIEW_ROLES = (CapabilityCode.INDICATORS_REVIEW,)
CONTRACT_WRITE_ROLES = (CapabilityCode.CONTRACTS_INSPECT,)
CONTRACT_REVIEW_ROLES = (CapabilityCode.CONTRACTS_INSPECT_REVIEW,)
CONTINUITY_WRITE_ROLES = (CapabilityCode.CONTINUITY_MANAGE,)
CONTINUITY_REVIEW_ROLES = (CapabilityCode.CONTINUITY_REVIEW,)
# An exercise tests an approved plan; one awaiting review after a partial result can be tested again.
EXERCISABLE_PLAN_STATUSES = {ContinuityPlanStatus.APPROVED, ContinuityPlanStatus.REVIEW_REQUIRED}


def require_exercisable_plan(plan) -> None:
    if plan.status not in EXERCISABLE_PLAN_STATUSES:
        raise PermissionDenied(gettext("Plan and carry out exercises only on an approved continuity plan."))


def require_exercise_lead(plan, lead) -> None:
    """The lead records the exercise result, which takes execution in the plan's unit."""
    if lead is not None and (
        not getattr(lead, "is_active", False)
        or not _can_action(lead, CONTINUITY_WRITE_ROLES, "execute", plan.unit_id)
    ):
        raise ValidationError(
            {"led_by": gettext("Select a lead who can record the exercise result in the plan's unit.")}
        )


SUPPLIER_REVIEW_ROLES = (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,)
CHANGE_WRITE_ROLES = (CapabilityCode.CHANGES_MANAGE,)
CHANGE_REVIEW_ROLES = (CapabilityCode.CHANGES_REVIEW,)
DECISION_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)
DECISION_OPEN_STATUSES = {DecisionStatus.OPEN, DecisionStatus.IN_PROGRESS}


def change_board(unit_id):
    """The change advisory board deliberating on the unit's normal changes: its own, else the global one."""
    return (
        GovernanceBody.objects.filter(active=True, change_authority=True)
        .filter(Q(unit_id=unit_id) | Q(unit__isnull=True))
        .order_by(F("unit").asc(nulls_last=True), "code")
        .first()
    )


def board_member_ids(board) -> set:
    if board is None:
        return set()
    return {board.chair_id, *board.members.values_list("pk", flat=True)} - {None}


def require_board_member(change, user):
    """Normal changes are decided by a member of the change advisory board (ITIL change authority)."""
    if change.operational_class != "NORMAL":
        return None
    board = change_board(change.unit_id)
    if board is None:
        raise ValidationError(
            gettext(
                "Register the change advisory board — a governance body marked as such — "
                "before submitting normal changes."
            )
        )
    if user.pk not in board_member_ids(board):
        raise ValidationError(
            gettext("Normal changes are decided by a member of %(board)s.") % {"board": board.name}
        )
    return board


def continuity_attention(today):
    """Continuity plans needing attention, as the overview counts them and its link lists them:
    returned, flagged for review, past their review date, or whose exercise fell short (partial or
    failed) with no successful exercise since."""
    later_success = ContinuityExercise.objects.filter(
        plan_id=OuterRef("plan_id"), outcome=ExerciseOutcome.SUCCESS, occurred_on__gt=OuterRef("occurred_on")
    )
    short = ContinuityExercise.objects.filter(
        plan_id=OuterRef("pk"), outcome__in=[ExerciseOutcome.PARTIAL, ExerciseOutcome.FAILED]
    ).exclude(Exists(later_success))
    return Q(status__in=[ContinuityPlanStatus.RETURNED, ContinuityPlanStatus.REVIEW_REQUIRED]) | (
        Q(status=ContinuityPlanStatus.APPROVED) & (Q(next_review__lt=today) | Exists(short))
    )


def _can_action(user, roles, action: str, unit_id=None) -> bool:
    scope = str(unit_id) if unit_id else ""
    return any(has_action_capability(user, role, action, unit_id=scope) for role in roles)


def _require_action(user, roles, action: str, unit_id=None) -> None:
    if not _can_action(user, roles, action, unit_id):
        raise ValidationError(
            gettext("The user does not have permission {value0} in this scope.").format(value0=f"{action}")
        )


CRITICALITY_SCORE = {
    Criticality.LOW: 1,
    Criticality.MEDIUM: 2,
    Criticality.HIGH: 4,
    Criticality.CRITICAL: 5,
}


def _ensure_contract_measurements_visible(review: ContractPerformanceReview, user) -> None:
    if visible_contract_reviews(
        ContractPerformanceReview.objects.filter(pk=review.pk),
        user,
        {str(review.contract.unit_id)},
    ).exists():
        return
    raise ValidationError(
        gettext("A linked measurement is outside the visible scope of the monitoring record.")
    )


def visible_contract_reviews(queryset, user, visible_unit_ids: set[str] | None):
    from governance.services.planning_access import visible_indicator_measurements_for_units

    measurements = IndicatorMeasurement.objects.all()
    if visible_unit_ids is not None:
        measurements = measurements.filter(indicator__unit_id__in=visible_unit_ids)
    visible_measurement_ids = visible_indicator_measurements_for_units(
        measurements,
        user,
        visible_unit_ids,
    ).values("pk")
    through = ContractPerformanceReview.measurements.through
    invisible_measurements = through.objects.filter(contractperformancereview_id=OuterRef("pk")).exclude(
        indicatormeasurement_id__in=visible_measurement_ids
    )
    return queryset.annotate(_has_invisible_measurement=Exists(invisible_measurements)).filter(
        _has_invisible_measurement=False
    )


def _ensure_individual_measurement(measurement: IndicatorMeasurement) -> None:
    if measurement.source_monitoring_period_id:
        raise ValidationError(
            gettext("Measurements originated in the planning are managed by the period of origin.")
        )


def _impact_score(services: list, processes: list, conflict_count: int) -> int:
    consumers = [*services, *processes]
    score = max(
        (
            CRITICALITY_SCORE.get(
                item.process.criticality if item.process_id else item.service.criticality,
                2,
            )
            for item in consumers
            if item.process_id or item.service_id
        ),
        default=1,
    )
    if len(consumers) >= 10:
        score = 5
    elif len(consumers) >= 5:
        score = max(score, 4)
    elif len(consumers) >= 2:
        score = max(score, 3)
    if conflict_count:
        score = min(5, score + 1)
    return score


def _overlapping_changes(
    change: ChangeAssessment,
    service_ids: set[str],
    process_ids: set[str],
    target_ids: set[str],
    actor,
):
    candidates = scope_queryset(ChangeAssessment.objects.exclude(pk=change.pk), actor).filter(
        status__in=[ChangeStatus.ASSESSED, ChangeStatus.APPROVED],
        planned_start__lt=change.planned_end,
        planned_end__gt=change.planned_start,
    )
    candidates = candidates.prefetch_related("target_nodes")
    conflicts = []
    for candidate in candidates:
        candidate_targets = {str(value) for value in candidate.target_nodes.values_list("pk", flat=True)}
        candidate_services = {str(item.get("id")) for item in candidate.impact_snapshot.get("services", [])}
        candidate_processes = {str(item.get("id")) for item in candidate.impact_snapshot.get("processes", [])}
        if (
            target_ids & candidate_targets
            or service_ids & candidate_services
            or process_ids & candidate_processes
        ):
            conflicts.append(candidate)
    return conflicts


@transaction.atomic
def assess_change(change: ChangeAssessment, actor, reviewer) -> ChangeAssessment:
    """Submit the change for decision; an approved one whose authorization went stale goes back too."""
    from governance.services.releases import lock_releases
    from governance.services.service_management import authorization_blockers

    lock_releases()
    change = ChangeAssessment.objects.select_for_update(of=("self",)).get(pk=change.pk)
    if change.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED} and not (
        change.status == ChangeStatus.APPROVED and authorization_blockers(change)
    ):
        raise ValidationError(gettext("Only an editable change can be assessed."))
    if not _can_action(actor, CHANGE_WRITE_ROLES, "execute", change.unit_id):
        raise ValidationError(gettext("You cannot assess changes in this scope."))
    validate_reviewer(
        reviewer,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        exclude_user_ids={actor.pk, change.requester_id, change.owner_id},
    )
    require_board_member(change, reviewer)
    targets = list(change.target_nodes.select_related("service", "process", "contract", "supplier"))
    if not targets:
        raise ValidationError(
            gettext("Select at least one affected process, component, service or contract.")
        )
    if any(node.unit_id and node.unit_id != change.unit_id for node in targets):
        raise ValidationError(gettext("All targets with defined unit must belong to the unit of change."))

    visible_nodes = scoped_topology_nodes(actor, roles=CHANGE_WRITE_ROLES)
    impacted = {}
    impacted_processes = {}
    for node in targets:
        for service_node in impacted_business_services(node, visible_nodes=visible_nodes).select_related(
            "service"
        ):
            impacted[service_node.pk] = service_node
        for process_node in impacted_it_processes(node, visible_nodes=visible_nodes).select_related(
            "process"
        ):
            impacted_processes[process_node.pk] = process_node
    services = sorted(impacted.values(), key=lambda item: item.label)
    processes = sorted(impacted_processes.values(), key=lambda item: item.label)
    service_ids = {str(item.pk) for item in services}
    process_ids = {str(item.pk) for item in processes}
    target_ids = {str(item.pk) for item in targets}
    conflicts = _overlapping_changes(change, service_ids, process_ids, target_ids, actor)

    reachable_ids = TopologyReachability.objects.filter(
        ancestor_id__in=[item.pk for item in [*services, *processes]],
        descendant__kind__in=[NodeKind.CONTRACT, NodeKind.SUPPLIER],
    ).values_list("descendant_id", flat=True)
    support_nodes = list(
        visible_nodes.filter(pk__in=reachable_ids)
        # A closed contract no longer supports anything; its supplier may still, through others.
        .exclude(kind=NodeKind.CONTRACT, active=False)
        .select_related("contract", "supplier", "contract__supplier")
        .order_by("kind", "label")
    )
    contracts = [
        {
            "id": str(node.contract_id),
            "label": node.label,
            "supplier": node.contract.supplier.legal_name,
            "support_contact": node.contract.supplier.escalation_contact
            or node.contract.supplier.service_contact,
        }
        for node in support_nodes
        if node.kind == NodeKind.CONTRACT and node.contract_id
    ]
    suppliers = [
        {
            "id": str(node.supplier_id),
            "label": node.label,
            "support_contact": node.supplier.escalation_contact or node.supplier.service_contact,
        }
        for node in support_nodes
        if node.kind == NodeKind.SUPPLIER and node.supplier_id
    ]
    change.impact_score = _impact_score(services, processes, len(conflicts))
    change.impact_snapshot = {
        "captured_at": timezone.now().isoformat(),
        "captured_by": actor.get_username(),
        "targets": [{"id": str(item.pk), "label": item.label, "kind": item.kind} for item in targets],
        "services": [
            {
                "id": str(item.pk),
                "label": item.label,
                "criticality": item.service.criticality if item.service_id else "",
            }
            for item in services
        ],
        "processes": [
            {
                "id": str(item.pk),
                "label": item.label,
                "criticality": item.process.criticality if item.process_id else "",
            }
            for item in processes
        ],
        "contracts": contracts,
        "suppliers": suppliers,
        "concurrent_changes": [
            {
                "id": str(item.pk),
                "reference": item.external_reference,
                "title": item.title,
                "planned_start": item.planned_start.isoformat(),
                "planned_end": item.planned_end.isoformat(),
            }
            for item in conflicts
        ],
    }
    change.status = ChangeStatus.ASSESSED
    change.assessed_by = actor
    change.assessed_at = timezone.now()
    change.decision_reviewer = reviewer
    change.decision_by = None
    change.decision_at = None
    change.decision_notes = ""
    change.save(
        update_fields=[
            "impact_score",
            "impact_snapshot",
            "status",
            "assessed_by",
            "assessed_at",
            "decision_reviewer",
            "decision_by",
            "decision_at",
            "decision_notes",
            "updated_at",
        ]
    )
    settle_own_requests(change, actor)
    stages = change.release_stages.count()
    notify(
        reviewer,
        key=f"change-submitted:{change.pk}:{change.assessed_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Change pending decision: {value0}"), value0=f"{change.external_reference}"
        ),
        # What to decide: the change and the release stages it covers (R5-XCUT-04).
        message=format_lazy(
            ngettext_lazy(
                "Change {reference} awaits your decision: {title} ({count} release stage).",
                "Change {reference} awaits your decision: {title} ({count} release stages).",
                stages,
            )
            if stages
            else gettext_lazy("Change {reference} awaits your decision: {title}."),
            reference=change.external_reference,
            title=change.title,
            count=stages,
        ),
        link=reverse("management:change-detail", kwargs={"pk": change.pk}),
        about=change,
    )
    record_transition(change, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return change


@transaction.atomic
def decide_change(
    change: ChangeAssessment, actor, *, approve: bool, notes: str, meeting_date=None, minutes_url: str = ""
) -> ChangeAssessment:
    """Records the decision; a normal change's is the board's deliberation, kept as its governance decision."""
    from governance.services.releases import lock_releases
    from governance.services.service_management import capture_authorization

    lock_releases()
    change = (
        ChangeAssessment.objects.select_for_update(of=("self",))
        .select_related("decision_reviewer")
        .get(pk=change.pk)
    )
    if change.status != ChangeStatus.ASSESSED:
        raise ValidationError(gettext("Only an assessed change can be implemented."))
    _require_action(actor, CHANGE_REVIEW_ROLES, "approve", change.unit_id)
    require_assigned_reviewer(
        change.decision_reviewer,
        actor,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
    )
    if not notes.strip():
        raise ValidationError(gettext("Record the justification for the decision."))
    if board := require_board_member(change, actor):
        meeting_date = meeting_date or timezone.localdate()
        if meeting_date > timezone.localdate():
            raise ValidationError(gettext("The meeting date cannot be in the future."))
        if minutes_url := minutes_url.strip():
            URLValidator(schemes=["http", "https"])(minutes_url)
        # A change can be decided again after a return or a stale approval: number its deliberations.
        # Manual or deleted decisions leave gaps and collisions in the prefix: take the next unused suffix.
        base = change.external_reference[:50].upper()
        taken = set(
            GovernanceDecision.objects.filter(
                unit_id=change.unit_id, reference__startswith=f"{base}-"
            ).values_list("reference", flat=True)
        )
        suffix = len(taken) + 1
        while f"{base}-{suffix}" in taken:
            suffix += 1
        from core.permissions import GOVERNANCE_READ_CAPABILITIES

        unit_key = str(change.unit_id or "")
        candidates = (change.owner, actor, board.chair, *board.members.all())
        decision_owner = next(
            (
                user
                for user in candidates
                if user is not None
                and user.is_active
                and any(
                    has_action_capability(user, capability, "read", unit_id=unit_key)
                    for capability in GOVERNANCE_READ_CAPABILITIES
                )
            ),
            change.owner,
        )
        change.committee_decision = GovernanceDecision.objects.create(
            reference=f"{base}-{suffix}",
            title=change.title,
            unit_id=change.unit_id,
            decision_body=board,
            decided_on=meeting_date,
            decision=gettext("Normal change approved.") if approve else gettext("Normal change rejected."),
            rationale=notes.strip(),
            owner=decision_owner,
            status=DecisionStatus.IMPLEMENTED,
            evidence_url=minutes_url,
        )
    if approve:
        capture_authorization(change, actor)
    change.status = ChangeStatus.APPROVED if approve else ChangeStatus.REJECTED
    change.decision_by = actor
    change.decision_at = timezone.now()
    change.decision_notes = notes.strip()
    change.save(
        update_fields=[
            "status",
            "decision_by",
            "decision_at",
            "decision_notes",
            "committee_decision",
            "updated_at",
        ]
    )
    recipient = change.assessed_by or change.owner
    notify(
        recipient,
        key=f"change-decided:{change.pk}:{change.decision_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Change {value0}: {value1}"),
            value0=localized_choice_label(change, "status", lower=True),
            value1=f"{change.external_reference}",
        ),
        message=change.decision_notes,
        link=reverse("management:change-detail", kwargs={"pk": change.pk}),
        # A rejection asks the assessor to act; an approval only informs.
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
    )
    record_transition(
        change,
        actor,
        "APPROVE" if approve else "REJECT",
        metadata={"notes": change.decision_notes}
        | ({"deliberation": str(change.committee_decision_id)} if board else {}),
    )
    return change


def own_withdrawal(change, actor, outcome) -> bool:
    """The owner or requester withdraws their unsubmitted change with the update permission they edit it with."""
    return (
        outcome == ChangeStatus.CANCELLED
        and change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}
        and actor.pk in {change.owner_id, change.requester_id}
    )


@transaction.atomic
def close_change(change, actor, *, outcome, notes):
    from governance.services.releases import lock_releases

    lock_releases()
    change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
    action = "update" if own_withdrawal(change, actor, outcome) else "execute"
    if not _can_action(actor, CHANGE_WRITE_ROLES, action, change.unit_id):
        raise ValidationError(gettext("The user cannot close changes in this scope."))
    if outcome == ChangeStatus.CANCELLED:
        if change.status not in {
            ChangeStatus.DRAFT,
            ChangeStatus.ASSESSED,
            ChangeStatus.RETURNED,
            ChangeStatus.APPROVED,
        }:
            raise ValidationError(gettext("Only an open or approved change can be cancelled."))
    elif change.status != ChangeStatus.APPROVED:
        raise ValidationError(gettext("Only approved changes can record this result."))
    if outcome not in {
        ChangeStatus.IMPLEMENTED,
        ChangeStatus.FAILED,
        ChangeStatus.CANCELLED,
        ChangeStatus.RETURNED,
    }:
        raise ValidationError(gettext("Result of invalid change."))
    notes = notes.strip()
    if not notes:
        raise ValidationError(gettext("Tell the result or justification of the change."))
    if outcome in {ChangeStatus.IMPLEMENTED, ChangeStatus.FAILED} and timezone.now() < change.planned_start:
        raise ValidationError(
            gettext("The window has not started yet; record the result after the planned start.")
        )
    if (
        outcome == ChangeStatus.IMPLEMENTED
        and change.release_stages.filter(required=True).exclude(state="ACCEPTED").exists()
    ):
        raise ValidationError(gettext("Complete all mandatory release stages before closing the change."))
    if outcome == ChangeStatus.IMPLEMENTED:
        from governance.services.service_management import authorization_blockers

        if blockers := authorization_blockers(change, actor):
            raise ValidationError(blockers)
    if outcome in {ChangeStatus.CANCELLED, ChangeStatus.RETURNED}:
        from integrations.release_models import ReleaseExecution

        if ReleaseExecution.objects.filter(
            stage__change=change, state__in=["QUEUED", "RUNNING", "VERIFYING"]
        ).exists():
            raise ValidationError(
                gettext("Wait for confirmation of pending executions before changing the change status.")
            )
    change.status = outcome
    if outcome == ChangeStatus.RETURNED:
        change.returned_by = actor
        change.returned_at = timezone.now()
        change.return_reason = notes
    else:
        change.implementation_notes = notes
    change.save()
    from governance.services.service_management import ensure_change_review

    ensure_change_review(change)
    record_transition(
        change, actor, "REPLAN" if outcome == ChangeStatus.RETURNED else outcome, metadata={"notes": notes}
    )
    notify(
        change.owner,
        key=f"change-result:{change.pk}:{change.updated_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Change {value0}: {value1}"),
            value0=localized_choice_label(change, "status", lower=True),
            value1=f"{change.external_reference}",
        ),
        message=notes,
        link=reverse("management:change-detail", kwargs={"pk": change.pk}),
    )
    return change


@transaction.atomic
def return_change(change: ChangeAssessment, actor, *, reason: str) -> ChangeAssessment:
    lock_graph()
    change = (
        ChangeAssessment.objects.select_for_update(of=("self",))
        .select_related("decision_reviewer")
        .get(pk=change.pk)
    )
    if change.status != ChangeStatus.ASSESSED:
        raise ValidationError(gettext("Only an assessed change can be returned."))
    _require_action(actor, CHANGE_REVIEW_ROLES, "review", change.unit_id)
    require_assigned_reviewer(
        change.decision_reviewer,
        actor,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    change.status = ChangeStatus.RETURNED
    change.returned_by = actor
    change.returned_at = timezone.now()
    change.return_reason = reason
    change.save(update_fields=["status", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        change.assessed_by or change.owner,
        key=f"change-returned:{change.pk}:{change.returned_at.isoformat()}",
        title=format_lazy(gettext_lazy("Change returned: {value0}"), value0=f"{change.external_reference}"),
        message=reason,
        link=reverse("management:change-detail", kwargs={"pk": change.pk}),
        about=change,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(change, actor, "RETURN", metadata={"reason": reason})
    return change


@transaction.atomic
def reassign_change(change: ChangeAssessment, actor, reviewer, *, reason: str) -> ChangeAssessment:
    lock_graph()
    change = (
        ChangeAssessment.objects.select_for_update(of=("self",))
        .select_related("decision_reviewer")
        .get(pk=change.pk)
    )
    if change.status != ChangeStatus.ASSESSED:
        raise ValidationError(gettext("Only changes awaiting decision can be reassigned."))
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=str(change.unit_id))
        for role in CHANGE_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You don't have the permission to reassign the decision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
    )
    require_board_member(change, reviewer)
    previous_id = change.decision_reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    change.decision_reviewer = reviewer
    change.save(update_fields=["decision_reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"change-reassigned:{change.pk}:{change.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Change attributed to decision: {value0}"), value0=f"{change.external_reference}"
        ),
        message=reason,
        link=reverse("management:change-detail", kwargs={"pk": change.pk}),
        about=change,
    )
    record_transition(
        change,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return change


@transaction.atomic
def submit_measurement(measurement: IndicatorMeasurement, actor, reviewer) -> IndicatorMeasurement:
    lock_graph()
    measurement = (
        IndicatorMeasurement.objects.select_for_update(of=("self",))
        .select_related("indicator", "measured_by")
        .get(pk=measurement.pk)
    )
    _ensure_individual_measurement(measurement)
    if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise ValidationError(gettext("Only an editable measurement can be submitted."))
    if measurement.measured_by_id != actor.pk:
        raise ValidationError(gettext("Only those who recorded the measurement can submit it."))
    unit_id = str(measurement.indicator.unit_id) if measurement.indicator.unit_id else ""
    if not _can_action(actor, INDICATOR_WRITE_ROLES, "update", unit_id):
        raise ValidationError(gettext("The user cannot submit measurements in this scope."))
    validate_reviewer(
        reviewer,
        roles=INDICATOR_REVIEW_ROLES,
        unit_id=measurement.indicator.unit_id,
        exclude_user_ids={measurement.measured_by_id},
    )
    measurement.state = MeasurementState.REVIEW
    measurement.reviewer = reviewer
    measurement.submitted_by = actor
    measurement.submitted_at = timezone.now()
    measurement.full_clean()
    measurement.save(update_fields=["state", "reviewer", "submitted_by", "submitted_at", "updated_at"])
    settle_own_requests(measurement, actor)
    notify(
        reviewer,
        key=f"measurement-submitted:{measurement.pk}:{measurement.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Measurement awaiting review: {value0}"), value0=f"{measurement.indicator.code}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted the measurement for approval."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=reverse("management:indicator-detail", kwargs={"pk": measurement.indicator_id}),
        about=measurement,
    )
    record_transition(measurement, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return measurement


@transaction.atomic
def return_measurement(measurement: IndicatorMeasurement, actor, *, reason: str) -> IndicatorMeasurement:
    lock_graph()
    measurement = (
        IndicatorMeasurement.objects.select_for_update(of=("self",))
        .select_related("indicator", "measured_by", "reviewer")
        .get(pk=measurement.pk)
    )
    _ensure_individual_measurement(measurement)
    if measurement.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only a review measurement can be returned."))
    _require_action(actor, INDICATOR_REVIEW_ROLES, "review", measurement.indicator.unit_id)
    require_assigned_reviewer(
        measurement.reviewer,
        actor,
        roles=INDICATOR_REVIEW_ROLES,
        unit_id=measurement.indicator.unit_id,
        exclude_user_ids={measurement.measured_by_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    measurement.state = MeasurementState.RETURNED
    measurement.returned_by = actor
    measurement.returned_at = timezone.now()
    measurement.return_reason = reason
    measurement.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    settle_requests(request_subject(measurement), recipient_id=actor.pk)
    notify(
        measurement.measured_by,
        key=f"measurement-returned:{measurement.pk}:{measurement.returned_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Returned measurement: {value0}"), value0=f"{measurement.indicator.code}"
        ),
        message=reason,
        link=reverse("management:indicator-detail", kwargs={"pk": measurement.indicator_id}),
        about=measurement,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(measurement, actor, "RETURN", metadata={"reason": reason})
    return measurement


@transaction.atomic
def approve_measurement(measurement: IndicatorMeasurement, actor) -> IndicatorMeasurement:
    lock_graph()
    measurement = (
        IndicatorMeasurement.objects.select_for_update(of=("self",))
        .select_related("indicator", "measured_by", "reviewer")
        .get(pk=measurement.pk)
    )
    _ensure_individual_measurement(measurement)
    if measurement.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only one measurement under review can be approved."))
    _require_action(actor, INDICATOR_REVIEW_ROLES, "approve", measurement.indicator.unit_id)
    require_assigned_reviewer(
        measurement.reviewer,
        actor,
        roles=INDICATOR_REVIEW_ROLES,
        unit_id=measurement.indicator.unit_id,
        exclude_user_ids={measurement.measured_by_id},
    )
    measurement.state = MeasurementState.APPROVED
    measurement.approved_by = actor
    measurement.approved_at = timezone.now()
    measurement.full_clean()
    measurement.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    settle_requests(request_subject(measurement))
    notify(
        measurement.measured_by,
        key=f"measurement-approved:{measurement.pk}",
        title=format_lazy(
            gettext_lazy("Approved measurement: {value0}"), value0=f"{measurement.indicator.code}"
        ),
        message=gettext_lazy("The measurement was approved and became immutable."),
        link=reverse("management:indicator-detail", kwargs={"pk": measurement.indicator_id}),
    )
    record_transition(measurement, actor, "APPROVE")
    return measurement


def indicator_next_action(
    indicator, measurements, *, can_measure: bool, improvements=(), improvement_url=""
) -> dict | None:
    """Who moves the indicator on: the measurement in progress (as its page workflow says), else the owner.

    A last approved result in attention or missed asks for an improvement until one is open for it.
    """
    from core.forms import person_label
    from core.issues import Issue

    open_states = {MeasurementState.DRAFT, MeasurementState.RETURNED, MeasurementState.REVIEW}
    measurement = next((item for item in measurements if item.state in open_states), None)
    if measurement is None:
        if not indicator.active:
            return None
        latest = next((item for item in measurements if item.state == MeasurementState.APPROVED), None)
        pending = []
        if latest is not None and latest.result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            for improvement in improvements:
                if improvement.effective is None:
                    issue = Issue(
                        gettext("Improvement in progress: %(title)s") % {"title": improvement.title},
                        url=reverse(
                            "management:service-management-detail", args=["improvements", improvement.pk]
                        ),
                    )
                    issue.linked = True
                    pending.append(issue)
            # Verified effective improvements answered the result: measure again.
            if not pending and not (improvements and all(item.effective is True for item in improvements)):
                return {
                    "action": gettext("Last result: %(result)s — open an improvement to address it")
                    % {"result": latest.result_label},
                    "responsible": person_label(indicator.owner),
                    "step": 4,
                    "can_act": bool(improvement_url),
                    "pending": [Issue(gettext("Open improvement"), url=improvement_url)]
                    if improvement_url
                    else [],
                }
        return {
            "action": gettext("Record the next measurement"),
            "responsible": person_label(indicator.owner),
            "step": 4 if latest is not None else 0,
            "can_act": can_measure,
            "pending": pending,
        }
    workflow = measurement.workflow
    if workflow["is_in_review"]:
        return {
            "action": gettext("Approve the measurement or return it"),
            "responsible": person_label(workflow["reviewer"]) if workflow["reviewer"] else "",
            "step": 2,
            "can_act": workflow["can_decide"],
        }
    return {
        "action": gettext("Address the return and submit the measurement again")
        if measurement.state == MeasurementState.RETURNED
        else gettext("Submit the measurement for review"),
        "responsible": person_label(measurement.measured_by),
        "step": 1,
        "can_act": workflow["can_submit"],
    }


@transaction.atomic
def discard_measurement(measurement: IndicatorMeasurement, actor) -> None:
    """Its author deletes a draft or returned measurement recorded by mistake, as the API allows."""
    from django.db.models import ProtectedError

    from work.reconciliation import reconcile_responsibilities

    lock_graph()
    measurement = (
        IndicatorMeasurement.objects.select_for_update(of=("self",))
        .select_related("indicator")
        .get(pk=measurement.pk)
    )
    unit_scope = "" if measurement.indicator.unit_id is None else str(measurement.indicator.unit_id)
    if not has_action_capability(actor, CapabilityCode.INDICATORS_MANAGE, "delete", unit_id=unit_scope):
        raise PermissionDenied(gettext("You do not have permission to delete this measurement."))
    if measurement.source_monitoring_period_id:
        raise PermissionDenied(gettext("Planning measurements are managed by the period of origin."))
    if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise PermissionDenied(gettext("Only editable measurements can be deleted."))
    if measurement.measured_by_id != actor.pk:
        raise PermissionDenied(gettext("Only those who recorded the measurement can delete it."))
    try:
        measurement.delete()
    except ProtectedError as exc:
        raise ValidationError(
            gettext("Other records use this measurement as evidence; correct it instead of deleting it.")
        ) from exc
    # Deleting skips the save signal that settles the author's "submit the measurement" task.
    reconcile_responsibilities({actor.pk})


def continuity_review_reason(plan: ContinuityPlan) -> str:
    """Why an approved plan needs review again: the exercise that fell short or what was edited."""
    from core.localization import format_date
    from core.models import AuditEvent

    event = (
        AuditEvent.objects.filter(
            object_type=plan._meta.label_lower, object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED"
        )
        .order_by("-occurred_at")
        .first()
    )
    metadata = event.metadata if event else {}
    exercise = plan.exercises.filter(pk=metadata["exercise"]).first() if metadata.get("exercise") else None
    if exercise is not None:
        return gettext("The exercise of %(date)s had a %(outcome)s result.") % {
            "date": format_date(exercise.occurred_on),
            "outcome": localized_choice_label(exercise, "outcome", lower=True),
        }
    fields = [
        str(plan._meta.get_field(name).verbose_name)
        for name in metadata.get("fields", [])
        if name in {field.name for field in plan._meta.fields}
    ]
    if fields:
        return gettext("Changed after approval: %(fields)s.") % {"fields": ", ".join(fields)}
    return gettext("Changed after approval.")


def continuity_next_action(
    plan: ContinuityPlan, workflow: dict, *, can_operate: bool, gate: dict | None = None
) -> dict | None:
    """Who moves the continuity plan on, as the indicator's next action does (GESTAO-07).

    ``gate`` is the record's ``planning_gate``: while it refuses completion, a planned exercise's
    next step is the coverage that unblocks it, not carrying the exercise out.
    """
    from core.forms import person_label
    from core.localization import format_date

    if plan.status == ContinuityPlanStatus.RETIRED:
        return None
    if workflow["is_in_review"]:
        return {
            "action": gettext("Approve the plan or return it"),
            "responsible": person_label(workflow["reviewer"]) if workflow["reviewer"] else "",
            "step": 2,
            "can_act": workflow["can_decide"],
            # A plan approved before comes back with the reason for its new review (R3-XCUT-01).
            "pending": [continuity_review_reason(plan)] if plan.approved_at else [],
        }
    owner = person_label(plan.owner)
    if plan.status == ContinuityPlanStatus.REVIEW_REQUIRED:
        return {
            "action": gettext("Review the plan and submit it for approval again"),
            "responsible": owner,
            "step": 1,
            "can_act": workflow["can_submit"],
            "pending": [continuity_review_reason(plan)],
        }
    if plan.status != ContinuityPlanStatus.APPROVED:
        return {
            "action": gettext("Address the return and submit the plan again")
            if plan.status == ContinuityPlanStatus.RETURNED
            else gettext("Submit the plan for review"),
            "responsible": owner,
            "step": 1,
            "can_act": workflow["can_submit"],
        }
    if plan.review_overdue:
        return {
            "action": gettext("Review the plan: its review was due on %(date)s")
            % {"date": format_date(plan.next_review)},
            "responsible": owner,
            "step": 3,
            "can_act": workflow["can_edit"],
        }
    planned = min(
        (item for item in plan.exercises.all() if item.outcome == ExerciseOutcome.PLANNED),
        key=lambda item: item.scheduled_for,
        default=None,
    )
    if planned and gate:
        return {
            "action": gettext("Get IT plan coverage to complete the exercise planned for %(date)s")
            % {"date": format_date(planned.scheduled_for)},
            "responsible": person_label(planned.led_by),
            "step": 3,
            "can_act": can_operate,
            "pending": gate["issues"],
        }
    return {
        "action": gettext("Carry out the exercise planned for %(date)s")
        % {"date": format_date(planned.scheduled_for)}
        if planned
        else gettext("Plan the next exercise"),
        "responsible": person_label(planned.led_by) if planned else owner,
        "step": 3,
        "can_act": can_operate,
    }


CHANGE_STEPS = (
    gettext_lazy("Draft"),
    gettext_lazy("Decision"),
    gettext_lazy("Execution"),
    gettext_lazy("Closed"),
)


def change_next_action(
    change: ChangeAssessment,
    workflow: dict,
    *,
    can_execute: bool,
    gate: dict | None,
    stale=(),
    reauthorization=None,
    plan_stages_url=None,
) -> dict | None:
    """Who moves the change on, as the continuity plan's next action does.

    ``stale`` is the approved change's ``authorization_blockers``: a scope edit after approval
    sends it back for decision. ``gate`` is its ``planning_gate``, which completing it runs.
    ``reauthorization`` lists what changed since a previous approval (``scope_changes``), and
    ``plan_stages_url`` is where the owner adds a release stage to the change.
    """
    from core.forms import person_label
    from core.issues import Issue

    owner = person_label(change.owner)
    if workflow["is_in_review"]:
        return {
            "action": gettext("Record the change advisory board's deliberation, or return the change")
            if change.operational_class == "NORMAL"
            else gettext("Approve or reject the change, or return it"),
            "responsible": person_label(workflow["reviewer"]) if workflow["reviewer"] else "",
            "step": 2,
            "can_act": workflow["can_decide"],
            "pending": [
                gettext("Changed since the last approval: %(changes)s")
                % {"changes": "; ".join(str(change) for change in reauthorization)}
            ]
            if reauthorization
            else [],
        }
    if change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
        return {
            "action": gettext("Address the return and submit the change for decision again")
            if change.status == ChangeStatus.RETURNED
            else gettext("Submit the change for decision"),
            "responsible": owner,
            "step": 1,
            "can_act": workflow["can_submit"],
            # The approval covers the stages it saw: planning them first spares a second decision (R3-XCUT-02).
            "pending": []
            if change.release_stages.exists()
            else [
                Issue(
                    gettext(
                        "Plan the release stages before submitting — stages added after approval need a new decision"
                    ),
                    url=plan_stages_url,
                )
            ],
        }
    if change.status != ChangeStatus.APPROVED:
        return None
    if stale:  # the page's outdated-authorization alert lists why
        return {
            "action": gettext("Get a new authorization: resubmit for decision"),
            "responsible": owner,
            "step": 2,
            "can_act": workflow["can_submit"],
        }
    if gate:
        return {
            "action": gettext("Get IT plan coverage to complete the change"),
            "responsible": owner,
            "step": 3,
            "can_act": can_execute,
            "pending": gate["issues"],
        }
    stages = list(
        change.release_stages.filter(required=True)
        .exclude(state__in=["ACCEPTED", "FAILED", "ROLLED_BACK"])
        .select_related("release")
    )
    if stages:
        # consolidate_change closes the change once its mandatory stages end.
        return {
            "action": gettext("Run its release stages: the change closes when they are accepted"),
            "responsible": owner,
            "step": 3,
            "can_act": can_execute,
            "pending": [str(stage) for stage in stages],
        }
    return {
        "action": gettext("Carry out the change and record its result"),
        "responsible": owner,
        "step": 3,
        "can_act": can_execute,
    }


@transaction.atomic
def reassign_measurement(
    measurement: IndicatorMeasurement, actor, reviewer, *, reason: str
) -> IndicatorMeasurement:
    lock_graph()
    measurement = (
        IndicatorMeasurement.objects.select_for_update(of=("self",))
        .select_related("indicator", "reviewer")
        .get(pk=measurement.pk)
    )
    _ensure_individual_measurement(measurement)
    if measurement.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only a review measurement can be reassigned."))
    unit_id = str(measurement.indicator.unit_id) if measurement.indicator.unit_id else ""
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=unit_id) for role in INDICATOR_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You do not have the permission to reassign the revision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=INDICATOR_REVIEW_ROLES,
        unit_id=measurement.indicator.unit_id,
        exclude_user_ids={measurement.measured_by_id},
    )
    previous_id = measurement.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    measurement.reviewer = reviewer
    measurement.save(update_fields=["reviewer", "updated_at"])
    if previous_id:
        settle_requests(request_subject(measurement), recipient_id=previous_id)
    notify(
        reviewer,
        key=f"measurement-reassigned:{measurement.pk}:{measurement.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Measurement allocated for review: {value0}"),
            value0=f"{measurement.indicator.code}",
        ),
        message=reason,
        link=reverse("management:indicator-detail", kwargs={"pk": measurement.indicator_id}),
        about=measurement,
    )
    record_transition(
        measurement,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return measurement


def _review_measurement_conflicts(review, period_start, period_end, measurements) -> list[str]:
    """Out-of-period and cross-review reuse checks shared by submission and form validation."""
    errors = []
    if any(not period_start <= item.period_end <= period_end for item in measurements):
        errors.append(gettext("Measurements must end within the monitoring period."))
    if (
        ContractPerformanceReview.objects.exclude(pk=review.pk)
        .filter(measurements__in=measurements, state__in=[MeasurementState.REVIEW, MeasurementState.APPROVED])
        .exists()
    ):
        errors.append(
            gettext("A measurement is already linked to another submitted or approved monitoring record.")
        )
    return errors


def _contract_review_totals(review):
    measurements = list(
        review.measurements.select_for_update(of=("self",))
        .select_related("indicator", "approved_by")
        .order_by("pk")
    )
    if any(item.state != MeasurementState.APPROVED for item in measurements):
        raise ValidationError(gettext("All connected measurements must be approved."))
    if any(item.indicator.contract_id != review.contract_id for item in measurements):
        raise ValidationError(gettext("All measurements must belong to indicators of this contract."))
    conflicts = _review_measurement_conflicts(review, review.period_start, review.period_end, measurements)
    if conflicts:
        raise ValidationError(conflicts[0])
    rows = review.deduction_rows(measurements)
    overrides = [row["measurement"].indicator.code for row in rows if row["override"]]
    if overrides and not review.deduction_override_reason.strip():
        raise ValidationError(
            gettext("Justify the deductions that differ from the indicator bands: {codes}.").format(
                codes=", ".join(overrides)
            )
        )
    if review.deduction_override_amount is not None and not review.deduction_override_reason.strip():
        raise ValidationError(gettext("Justify the total deduction decided for the monitoring record."))
    deduction = review.total_deduction(rows)
    if deduction > review.gross_amount:
        raise ValidationError(gettext("The sum of the deductions cannot exceed the gross value."))
    if deduction and review.recommendation == AcceptanceRecommendation.ACCEPT:
        raise ValidationError(
            gettext("A monitoring record with deductions cannot recommend full acceptance.")
        )
    if not deduction and review.recommendation == AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION:
        raise ValidationError(
            gettext("The recommendation to accept with deduction requires a deduction amount.")
        )
    return rows, deduction


def _frozen_bands(rows) -> dict:
    return {
        str(row["measurement"].pk): str(row["percent"]) if row["percent"] is not None else None
        for row in rows
    }


def eligible_review_measurements(contract, period_start, period_end, *, exclude_review=None):
    """Approved measurements of ``contract`` usable in a review of the given period.

    Mirrors the period and reuse checks enforced at submission by
    ``_contract_review_totals`` so the edit form only offers choices that will
    pass them.
    """
    qs = IndicatorMeasurement.objects.filter(
        indicator__contract=contract,
        state=MeasurementState.APPROVED,
        period_end__gte=period_start,
        period_end__lte=period_end,
    )
    linked_elsewhere = ContractPerformanceReview.objects.filter(
        state__in=[MeasurementState.REVIEW, MeasurementState.APPROVED]
    )
    if exclude_review is not None and exclude_review.pk:
        linked_elsewhere = linked_elsewhere.exclude(pk=exclude_review.pk)
    return qs.exclude(contract_reviews__in=linked_elsewhere).distinct()


def indicators_missing_review_measurement(contract, period_start, period_end, *, user=None):
    """Active indicators of ``contract`` without an eligible measurement in the period."""
    eligible = eligible_review_measurements(contract, period_start, period_end)
    if user is not None:
        from governance.services.planning_access import visible_indicator_measurements_for_units

        eligible = visible_indicator_measurements_for_units(eligible, user, {str(contract.unit_id)})
    covered = eligible.values_list("indicator_id", flat=True)
    return contract.indicators.filter(active=True).exclude(pk__in=covered)


def review_measurement_errors(review, period_start, period_end, measurements) -> list[str]:
    """Form-time mirror of the period/reuse checks enforced at submission."""
    return _review_measurement_conflicts(review, period_start, period_end, measurements)


def _lock_contract_review(review: ContractPerformanceReview, *select_related: str) -> ContractPerformanceReview:
    """Lock the contract before its monitoring record (canonical order) and refresh from the DB."""
    lock_graph()
    Contract.objects.select_for_update().filter(pk=review.contract_id).first()
    locked = (
        ContractPerformanceReview.objects.select_for_update(of=("self",))
        .select_related("contract", *select_related)
        .filter(pk=review.pk)
        .first()
    )
    if locked is None:
        raise ValidationError(gettext("This monitoring record no longer exists."))
    return locked


@transaction.atomic
def discard_contract_review(review: ContractPerformanceReview, actor) -> None:
    """The preparer discards a draft or returned monitoring record; submitted ones stay as history."""
    from work.reconciliation import reconcile_responsibilities

    review = _lock_contract_review(review)
    if not _can_action(actor, CONTRACT_WRITE_ROLES, "delete", review.contract.unit_id):
        raise PermissionDenied(gettext("You do not have permission to delete this monitoring record."))
    ensure_contract_open(review.contract)
    if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise PermissionDenied(gettext("Only editable monitoring records can be deleted."))
    if review.prepared_by_id != actor.pk:
        raise PermissionDenied(gettext("Only those who prepared the monitoring record can delete it."))
    _ensure_contract_measurements_visible(review, actor)
    record_transition(review, actor, "DISCARD")
    review.delete()
    reconcile_responsibilities({actor.pk})


@transaction.atomic
def submit_contract_review(review: ContractPerformanceReview, actor, reviewer) -> ContractPerformanceReview:
    review = _lock_contract_review(review, "prepared_by")
    if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise ValidationError(gettext("Only an editable monitoring record can be submitted."))
    if review.prepared_by_id != actor.pk:
        raise ValidationError(gettext("Only those who prepared the monitoring record can submit it."))
    if not _can_action(actor, CONTRACT_WRITE_ROLES, "update", review.contract.unit_id):
        raise ValidationError(gettext("The user cannot submit monitoring records in this scope."))
    ensure_contract_open(review.contract)
    validate_reviewer(
        reviewer,
        roles=CONTRACT_REVIEW_ROLES,
        unit_id=review.contract.unit_id,
        exclude_user_ids={review.prepared_by_id},
    )
    _ensure_contract_measurements_visible(review, actor)
    _ensure_contract_measurements_visible(review, reviewer)
    rows, review.deduction_amount = _contract_review_totals(review)
    review.evidence_snapshot = {"bands": _frozen_bands(rows)}
    review.state = MeasurementState.REVIEW
    review.reviewer = reviewer
    review.submitted_by = actor
    review.submitted_at = timezone.now()
    review.full_clean()
    review.save(
        update_fields=[
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "deduction_amount",
            "evidence_snapshot",
            "updated_at",
        ]
    )
    settle_own_requests(review, actor)
    notify(
        reviewer,
        key=f"contract-review-submitted:{review.pk}:{review.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Monitoring record pending review: {value0}"),
            value0=f"{review.contract.display_number}",
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted the monitoring record."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=reverse("management:contract-detail", kwargs={"pk": review.contract_id}),
        about=review,
    )
    record_transition(review, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return review


@transaction.atomic
def return_contract_review(
    review: ContractPerformanceReview, actor, *, reason: str
) -> ContractPerformanceReview:
    review = _lock_contract_review(review, "prepared_by", "reviewer")
    ensure_contract_open(review.contract)
    if review.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only a monitoring record under review can be returned."))
    _require_action(actor, CONTRACT_REVIEW_ROLES, "review", review.contract.unit_id)
    require_assigned_reviewer(
        review.reviewer,
        actor,
        roles=CONTRACT_REVIEW_ROLES,
        unit_id=review.contract.unit_id,
        exclude_user_ids={review.prepared_by_id},
    )
    _ensure_contract_measurements_visible(review, actor)
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    review.state = MeasurementState.RETURNED
    review.returned_by = actor
    review.returned_at = timezone.now()
    review.return_reason = reason
    review.return_snapshot = contract_monitoring_snapshot(review)
    review.save(
        update_fields=[
            "state",
            "returned_by",
            "returned_at",
            "return_reason",
            "return_snapshot",
            "updated_at",
        ]
    )
    notify(
        review.prepared_by,
        key=f"contract-review-returned:{review.pk}:{review.returned_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Monitoring record returned: {value0}"),
            value0=f"{review.contract.display_number}",
        ),
        message=reason,
        link=reverse("management:contract-detail", kwargs={"pk": review.contract_id}),
        about=review,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(review, actor, "RETURN", metadata={"reason": reason})
    return review


CONTRACT_MONITORING_FIELDS = (
    "kind",
    "period_start",
    "period_end",
    "summary",
    "gross_amount",
    "deduction_override_amount",
    "deduction_override_reason",
    "deduction_amount",
    "recommendation",
)


def contract_monitoring_snapshot(review):
    snapshot = {name: json_value(getattr(review, name)) for name in CONTRACT_MONITORING_FIELDS}
    snapshot["evidence_url"] = digest(review.evidence_url)
    snapshot["measurements"] = digest(sorted(str(item.pk) for item in review.measurements.all()))
    return snapshot


@transaction.atomic
def approve_contract_review(review: ContractPerformanceReview, actor) -> ContractPerformanceReview:
    review = _lock_contract_review(review, "prepared_by", "reviewer")
    ensure_contract_open(review.contract)
    if review.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only a monitoring record under review can be approved."))
    _require_action(actor, CONTRACT_REVIEW_ROLES, "approve", review.contract.unit_id)
    require_assigned_reviewer(
        review.reviewer,
        actor,
        roles=CONTRACT_REVIEW_ROLES,
        unit_id=review.contract.unit_id,
        exclude_user_ids={review.prepared_by_id},
    )
    _ensure_contract_measurements_visible(review, actor)
    rows, deduction = _contract_review_totals(review)
    review.deduction_amount = deduction
    attainment = review.weighted_attainment
    review.evidence_snapshot = {
        "captured_at": timezone.now().isoformat(),
        "measurements": [
            {
                "id": str(row["measurement"].pk),
                "indicator_code": row["measurement"].indicator.code,
                "period_start": row["measurement"].period_start.isoformat(),
                "period_end": row["measurement"].period_end.isoformat(),
                "actual_value": str(row["measurement"].actual_value),
                "result": row["result"],
                "deduction_amount": str(row["applied"]),
                "typed_deduction_amount": str(row["typed"]),
                "deduction_percent": str(row["percent"]) if row["percent"] is not None else None,
                "evidence_url": row["measurement"].evidence_url,
                "source_reference": row["measurement"].source_reference,
                "initial_partial": row["measurement"].initial_partial,
                "partial_reason": row["measurement"].partial_reason,
            }
            for row in rows
        ],
        "bands": _frozen_bands(rows),
        "deduction_override_amount": (
            str(review.deduction_override_amount) if review.deduction_override_amount is not None else None
        ),
        "deduction_override_reason": review.deduction_override_reason,
        "gross_amount": str(review.gross_amount),
        "deduction_amount": str(deduction),
        "accepted_amount": str(review.accepted_amount),
        "weighted_attainment": str(attainment) if attainment is not None else None,
    }
    review.state = MeasurementState.APPROVED
    review.approved_by = actor
    review.approved_at = timezone.now()
    review.full_clean()
    review.save(
        update_fields=[
            "deduction_amount",
            "evidence_snapshot",
            "state",
            "approved_by",
            "approved_at",
            "updated_at",
        ]
    )
    notify(
        review.prepared_by,
        key=f"contract-review-approved:{review.pk}",
        title=format_lazy(
            gettext_lazy("Monitoring record approved: {value0}"),
            value0=f"{review.contract.display_number}",
        ),
        message=gettext_lazy("The calculation record was approved and frozen."),
        link=reverse("management:contract-detail", kwargs={"pk": review.contract_id}),
    )
    record_transition(review, actor, "APPROVE")
    return review


@transaction.atomic
def reassign_contract_review(
    review: ContractPerformanceReview, actor, reviewer, *, reason: str
) -> ContractPerformanceReview:
    review = _lock_contract_review(review, "reviewer")
    ensure_contract_open(review.contract)
    if review.state != MeasurementState.REVIEW:
        raise ValidationError(gettext("Only a monitoring record under review can be reassigned."))
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=str(review.contract.unit_id))
        for role in CONTRACT_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You do not have the permission to reassign the revision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=CONTRACT_REVIEW_ROLES,
        unit_id=review.contract.unit_id,
        exclude_user_ids={review.prepared_by_id},
    )
    _ensure_contract_measurements_visible(review, actor)
    _ensure_contract_measurements_visible(review, reviewer)
    previous_id = review.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    review.reviewer = reviewer
    review.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"contract-review-reassigned:{review.pk}:{review.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Monitoring record assigned for review: {value0}"),
            value0=f"{review.contract.display_number}",
        ),
        message=reason,
        link=reverse("management:contract-detail", kwargs={"pk": review.contract_id}),
        about=review,
    )
    record_transition(
        review,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return review


@transaction.atomic
def reassign_contract_preparer(
    review: ContractPerformanceReview, actor, preparer, *, reason: str
) -> ContractPerformanceReview:
    """Hand a draft or returned monitoring record to another preparer, who takes over its task."""
    review = _lock_contract_review(review)
    ensure_contract_open(review.contract)
    if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise ValidationError(gettext("Only a draft or returned monitoring record can change its preparer."))
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=str(review.contract.unit_id))
        for role in CONTRACT_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You do not have the permission to reassign the revision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    # Whoever prepares must be able to edit and submit it, as submit_contract_review requires.
    if (
        preparer is None
        or not preparer.is_active
        or not _can_action(preparer, CONTRACT_WRITE_ROLES, "update", review.contract.unit_id)
    ):
        raise ValidationError(gettext("The selected preparer is not eligible in this scope."))
    if review.prepared_by_id == preparer.pk:
        raise ValidationError(gettext("Select a different preparer from the current one."))
    _ensure_contract_measurements_visible(review, actor)
    _ensure_contract_measurements_visible(review, preparer)
    previous_id = review.prepared_by_id
    review.prepared_by = preparer
    review.save(update_fields=["prepared_by", "updated_at"])
    notify(
        preparer,
        key=f"contract-review-preparer-reassigned:{review.pk}:{review.updated_at.isoformat()}:{preparer.pk}",
        title=format_lazy(
            gettext_lazy("Monitoring record assigned for preparation: {value0}"),
            value0=f"{review.contract.display_number}",
        ),
        message=reason,
        link=reverse("management:contract-detail", kwargs={"pk": review.contract_id}),
        about=review,
    )
    record_transition(
        review,
        actor,
        "REASSIGN_PREPARER",
        metadata={"from": previous_id, "to": preparer.pk, "reason": reason},
    )
    return review


def _lock_continuity_plan(plan: ContinuityPlan, *select_related: str) -> ContinuityPlan:
    lock_graph()
    qs = ContinuityPlan.objects.select_for_update(of=("self",))
    if select_related:
        qs = qs.select_related(*select_related)
    locked = qs.filter(pk=plan.pk).first()
    if locked is None:
        raise ValidationError(gettext("This continuity plan no longer exists."))
    return locked


def _lock_continuity_exercise(exercise: ContinuityExercise) -> tuple[ContinuityPlan, ContinuityExercise]:
    lock_graph()
    # Lock the plan before the exercise so retirement, plan edits, and exercise transitions share one order.
    plan_id = ContinuityExercise.objects.filter(pk=exercise.pk).values_list("plan_id", flat=True).first()
    if plan_id is None:
        raise ValidationError(gettext("This continuity exercise no longer exists."))
    plan = ContinuityPlan.objects.select_for_update(of=("self",)).filter(pk=plan_id).first()
    if plan is None:
        raise ValidationError(gettext("This continuity plan no longer exists."))
    locked = (
        ContinuityExercise.objects.select_for_update(of=("self",))
        .select_related("plan")
        .filter(pk=exercise.pk, plan_id=plan.pk)
        .first()
    )
    if locked is None:
        raise ValidationError(gettext("This continuity exercise no longer exists."))
    locked.plan = plan
    return plan, locked


@transaction.atomic
def submit_continuity_plan(plan: ContinuityPlan, actor, reviewer) -> ContinuityPlan:
    plan = _lock_continuity_plan(plan, "owner")
    if plan.status not in {
        ContinuityPlanStatus.DRAFT,
        ContinuityPlanStatus.RETURNED,
        ContinuityPlanStatus.REVIEW_REQUIRED,
    }:
        raise ValidationError(gettext("Only an editable plan can be submitted."))
    if not _can_action(actor, CONTINUITY_WRITE_ROLES, "update", plan.unit_id):
        raise ValidationError(gettext("The user cannot submit plans in this scope."))
    validate_reviewer(
        reviewer,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        exclude_user_ids={actor.pk, plan.owner_id},
    )
    plan.status = ContinuityPlanStatus.REVIEW
    plan.reviewer = reviewer
    plan.submitted_by = actor
    plan.submitted_at = timezone.now()
    plan.full_clean()
    plan.save(update_fields=["status", "reviewer", "submitted_by", "submitted_at", "updated_at"])
    settle_own_requests(plan, actor)
    notify(
        reviewer,
        key=f"continuity-submitted:{plan.pk}:{plan.submitted_at.isoformat()}",
        title=format_lazy(gettext_lazy("Plan awaiting review: {value0}"), value0=f"{plan.code}"),
        message=format_lazy(
            gettext_lazy("{value0} submitted the continuity plan."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=reverse("management:continuity-detail", kwargs={"pk": plan.pk}),
        about=plan,
    )
    record_transition(plan, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return plan


@transaction.atomic
def return_continuity_plan(plan: ContinuityPlan, actor, *, reason: str) -> ContinuityPlan:
    plan = _lock_continuity_plan(plan, "owner", "reviewer")
    if plan.status != ContinuityPlanStatus.REVIEW:
        raise ValidationError(gettext("Only a revision plan can be returned."))
    _require_action(actor, CONTINUITY_REVIEW_ROLES, "review", plan.unit_id)
    require_assigned_reviewer(
        plan.reviewer,
        actor,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        exclude_user_ids={plan.owner_id, plan.submitted_by_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    plan.status = ContinuityPlanStatus.RETURNED
    plan.returned_by = actor
    plan.returned_at = timezone.now()
    plan.return_reason = reason
    plan.save(update_fields=["status", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        plan.submitted_by or plan.owner,
        key=f"continuity-returned:{plan.pk}:{plan.returned_at.isoformat()}",
        title=format_lazy(gettext_lazy("Returned plan: {value0}"), value0=f"{plan.code}"),
        message=reason,
        link=reverse("management:continuity-detail", kwargs={"pk": plan.pk}),
        about=plan,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(plan, actor, "RETURN", metadata={"reason": reason})
    return plan


@transaction.atomic
def approve_continuity_plan(plan: ContinuityPlan, actor) -> ContinuityPlan:
    plan = _lock_continuity_plan(plan, "owner", "reviewer")
    if plan.status != ContinuityPlanStatus.REVIEW:
        raise ValidationError(gettext("Only one revision plan can be approved."))
    _require_action(actor, CONTINUITY_REVIEW_ROLES, "approve", plan.unit_id)
    require_assigned_reviewer(
        plan.reviewer,
        actor,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        exclude_user_ids={plan.owner_id, plan.submitted_by_id},
    )
    plan.status = ContinuityPlanStatus.APPROVED
    plan.approved_by = actor
    plan.approved_at = timezone.now()
    plan.last_review = timezone.localdate()
    plan.full_clean()
    plan.save(update_fields=["status", "approved_by", "approved_at", "last_review", "updated_at"])
    # The approved plan answers every request about it, the owner's "needs review" among them.
    settle_requests(request_subject(plan))
    notify(
        plan.submitted_by or plan.owner,
        key=f"continuity-approved:{plan.pk}:{plan.approved_at.isoformat()}",
        title=format_lazy(gettext_lazy("Approved plan: {value0}"), value0=f"{plan.code}"),
        message=gettext_lazy("The continuity plan has been approved."),
        link=reverse("management:continuity-detail", kwargs={"pk": plan.pk}),
    )
    record_transition(plan, actor, "APPROVE")
    return plan


@transaction.atomic
def reassign_continuity_plan(plan: ContinuityPlan, actor, reviewer, *, reason: str) -> ContinuityPlan:
    plan = _lock_continuity_plan(plan, "reviewer")
    if plan.status != ContinuityPlanStatus.REVIEW:
        raise ValidationError(gettext("Only a revision plan can be reassigned."))
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=str(plan.unit_id))
        for role in CONTINUITY_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You do not have the permission to reassign the revision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        exclude_user_ids={plan.owner_id, plan.submitted_by_id},
    )
    previous_id = plan.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    plan.reviewer = reviewer
    plan.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"continuity-reassigned:{plan.pk}:{plan.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(gettext_lazy("Plan allocated for revision: {value0}"), value0=f"{plan.code}"),
        message=reason,
        link=reverse("management:continuity-detail", kwargs={"pk": plan.pk}),
        about=plan,
    )
    record_transition(
        plan,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return plan


def _lock_supplier_evaluation(evaluation: SupplierEvaluation, *select_related: str) -> SupplierEvaluation:
    lock_graph()
    qs = SupplierEvaluation.objects.select_for_update(of=("self",))
    if select_related:
        qs = qs.select_related(*select_related)
    locked = qs.filter(pk=evaluation.pk).first()
    if locked is None:
        raise ValidationError(gettext("This evaluation no longer exists."))
    return locked


@transaction.atomic
def submit_supplier_evaluation(evaluation: SupplierEvaluation, actor, reviewer) -> SupplierEvaluation:
    evaluation = _lock_supplier_evaluation(evaluation, "supplier", "evaluator")
    if evaluation.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
        raise ValidationError(gettext("Only an editable evaluation can be submitted."))
    if evaluation.evaluator_id != actor.pk:
        raise ValidationError(gettext("Only the assigned evaluator can submit the evaluation."))
    _require_action(actor, (CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,), "update", evaluation.unit_id)
    validate_reviewer(
        reviewer,
        roles=SUPPLIER_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        exclude_user_ids={evaluation.evaluator_id},
    )
    evaluation.state = EvaluationState.REVIEW
    evaluation.reviewer = reviewer
    evaluation.submitted_by = actor
    evaluation.submitted_at = timezone.now()
    evaluation.full_clean()
    evaluation.save(update_fields=["state", "reviewer", "submitted_by", "submitted_at", "updated_at"])
    settle_own_requests(evaluation, actor)
    notify(
        reviewer,
        key=f"supplier-evaluation-submitted:{evaluation.pk}:{evaluation.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Evaluation awaiting review: {value0}"), value0=f"{evaluation.supplier.legal_name}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted the supplier evaluation."),
            value0=actor.get_full_name() or actor.get_username(),
        ),
        link=reverse("management:supplier-evaluation-detail", kwargs={"pk": evaluation.pk}),
        about=evaluation,
    )
    record_transition(evaluation, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return evaluation


@transaction.atomic
def return_supplier_evaluation(evaluation: SupplierEvaluation, actor, *, reason: str) -> SupplierEvaluation:
    evaluation = _lock_supplier_evaluation(evaluation, "supplier", "evaluator", "reviewer")
    if evaluation.state != EvaluationState.REVIEW:
        raise ValidationError(gettext("Only an evaluation under review can be returned."))
    _require_action(actor, SUPPLIER_REVIEW_ROLES, "review", evaluation.unit_id)
    require_assigned_reviewer(
        evaluation.reviewer,
        actor,
        roles=SUPPLIER_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        exclude_user_ids={evaluation.evaluator_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    evaluation.state = EvaluationState.RETURNED
    evaluation.returned_by = actor
    evaluation.returned_at = timezone.now()
    evaluation.return_reason = reason
    evaluation.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        evaluation.evaluator,
        key=f"supplier-evaluation-returned:{evaluation.pk}:{evaluation.returned_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Returned evaluation: {value0}"), value0=f"{evaluation.supplier.legal_name}"
        ),
        message=reason,
        link=reverse("management:supplier-evaluation-detail", kwargs={"pk": evaluation.pk}),
        about=evaluation,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(evaluation, actor, "RETURN", metadata={"reason": reason})
    return evaluation


@transaction.atomic
def approve_supplier_evaluation(evaluation: SupplierEvaluation, actor) -> SupplierEvaluation:
    evaluation = _lock_supplier_evaluation(evaluation, "supplier", "evaluator", "reviewer")
    if evaluation.state != EvaluationState.REVIEW:
        raise ValidationError(gettext("Only an evaluation under review can be approved."))
    _require_action(actor, SUPPLIER_REVIEW_ROLES, "approve", evaluation.unit_id)
    require_assigned_reviewer(
        evaluation.reviewer,
        actor,
        roles=SUPPLIER_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        exclude_user_ids={evaluation.evaluator_id},
    )
    evaluation.state = EvaluationState.APPROVED
    evaluation.approved_by = actor
    evaluation.approved_at = timezone.now()
    evaluation.full_clean()
    evaluation.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    notify(
        evaluation.evaluator,
        key=f"supplier-evaluation-approved:{evaluation.pk}",
        title=format_lazy(
            gettext_lazy("Approved evaluation: {value0}"), value0=f"{evaluation.supplier.legal_name}"
        ),
        message=gettext_lazy("The supplier evaluation was approved and became immutable."),
        link=reverse("management:supplier-evaluation-detail", kwargs={"pk": evaluation.pk}),
    )
    record_transition(evaluation, actor, "APPROVE")
    return evaluation


@transaction.atomic
def discard_supplier_evaluation(evaluation: SupplierEvaluation, actor) -> None:
    """The assigned evaluator discards a draft or returned evaluation; submitted ones stay as history."""
    from work.reconciliation import reconcile_responsibilities

    evaluation = _lock_supplier_evaluation(evaluation)
    if not has_action_capability(
        actor, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "delete", unit_id=str(evaluation.unit_id)
    ):
        raise PermissionDenied(gettext("You do not have permission to delete this evaluation."))
    if evaluation.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
        raise ValidationError(gettext("Only editable evaluations can be deleted."))
    if evaluation.evaluator_id != actor.pk:
        raise PermissionDenied(gettext("Only the assigned evaluator can delete the evaluation."))
    record_transition(evaluation, actor, "DISCARD")
    evaluation.delete()
    reconcile_responsibilities({actor.pk})


@transaction.atomic
def reassign_supplier_evaluator(
    evaluation: SupplierEvaluation, actor, evaluator, *, reason: str
) -> SupplierEvaluation:
    """Hand a draft or returned evaluation to another evaluator of its unit."""
    evaluation = _lock_supplier_evaluation(evaluation, "supplier")
    if not has_action_capability(
        actor, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "reassign", unit_id=str(evaluation.unit_id)
    ):
        raise PermissionDenied(gettext("You do not have the permission to reassign the evaluation."))
    if evaluation.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
        raise ValidationError(gettext("Only editable evaluations can be changed."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    previous_id = evaluation.evaluator_id
    if previous_id == evaluator.pk:
        raise ValidationError(gettext("Select a different evaluator from the current one."))
    evaluation.evaluator = evaluator
    evaluation.full_clean()
    evaluation.save(update_fields=["evaluator", "updated_at"])
    notify(
        evaluator,
        key=f"supplier-evaluator-reassigned:{evaluation.pk}:{evaluation.updated_at.isoformat()}:{evaluator.pk}",
        title=format_lazy(
            gettext_lazy("Supplier evaluation assigned to you: {value0}"),
            value0=f"{evaluation.supplier.legal_name}",
        ),
        message=reason,
        link=reverse("management:supplier-evaluation-detail", kwargs={"pk": evaluation.pk}),
        about=evaluation,
    )
    record_transition(
        evaluation,
        actor,
        "REASSIGN",
        metadata={"role": "evaluator", "from": previous_id, "to": evaluator.pk, "reason": reason},
    )
    return evaluation


@transaction.atomic
def reassign_supplier_evaluation(
    evaluation: SupplierEvaluation, actor, reviewer, *, reason: str
) -> SupplierEvaluation:
    evaluation = _lock_supplier_evaluation(evaluation, "supplier", "reviewer")
    if evaluation.state != EvaluationState.REVIEW:
        raise ValidationError(gettext("Only an evaluation under review can be reassigned."))
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=str(evaluation.unit_id))
        for role in SUPPLIER_REVIEW_ROLES
    ):
        raise ValidationError(gettext("You do not have the permission to reassign the review."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=SUPPLIER_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        exclude_user_ids={evaluation.evaluator_id},
    )
    previous_id = evaluation.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    evaluation.reviewer = reviewer
    evaluation.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"supplier-evaluation-reassigned:{evaluation.pk}:{evaluation.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Evaluation allocated for review: {value0}"),
            value0=f"{evaluation.supplier.legal_name}",
        ),
        message=reason,
        link=reverse("management:supplier-evaluation-detail", kwargs={"pk": evaluation.pk}),
        about=evaluation,
    )
    record_transition(
        evaluation,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return evaluation


@transaction.atomic
def complete_continuity_exercise(
    exercise: ContinuityExercise,
    actor,
    *,
    outcome: str,
    occurred_on,
    achieved_rto_hours=None,
    achieved_rpo_hours=None,
    findings: str = "",
    corrective_actions: str = "",
    action_due=None,
) -> ContinuityExercise:
    # The exercise is a task source: its save takes the task graph lock, which comes before row locks.
    plan, exercise = _lock_continuity_exercise(exercise)
    if exercise.outcome != ExerciseOutcome.PLANNED:
        raise ValidationError(gettext("Only a planned exercise can be completed."))
    if plan.status not in EXERCISABLE_PLAN_STATUSES:
        raise ValidationError(gettext("Plan and carry out exercises only on an approved continuity plan."))
    if not _can_action(actor, CONTINUITY_WRITE_ROLES, "execute", plan.unit_id):
        raise ValidationError(gettext("The user cannot complete exercises in this scope."))
    if outcome not in {
        ExerciseOutcome.SUCCESS,
        ExerciseOutcome.PARTIAL,
        ExerciseOutcome.FAILED,
    }:
        raise ValidationError(gettext("Select a valid conclusion result."))
    exercise.outcome = outcome
    exercise.occurred_on = occurred_on
    exercise.achieved_rto_hours = achieved_rto_hours
    exercise.achieved_rpo_hours = achieved_rpo_hours
    exercise.findings = findings.strip()
    exercise.corrective_actions = corrective_actions.strip()
    exercise.action_due = action_due
    exercise.closed_at = timezone.localdate()
    exercise.full_clean()
    exercise.save(
        update_fields=[
            "outcome",
            "occurred_on",
            "achieved_rto_hours",
            "achieved_rpo_hours",
            "findings",
            "corrective_actions",
            "action_due",
            "closed_at",
            "updated_at",
        ]
    )
    from governance.services.service_management import continuity_improvement, create_improvement_task

    improvement = continuity_improvement(exercise, actor)
    if outcome in {ExerciseOutcome.PARTIAL, ExerciseOutcome.FAILED}:
        if plan.status == ContinuityPlanStatus.APPROVED:
            plan.status = ContinuityPlanStatus.REVIEW_REQUIRED
            plan.save(update_fields=["status", "updated_at"])
            notify(
                plan.owner,
                key=f"continuity-review-required:{plan.pk}:{exercise.pk}",
                title=format_lazy(
                    gettext_lazy("Continuity plan needs review: {value0}"), value0=f"{plan.code}"
                ),
                message=format_lazy(
                    gettext_lazy("The exercise recorded a {value0} result and the plan requires reviewing."),
                    value0=localized_choice_label(exercise, "outcome", lower=True),
                ),
                link=reverse("management:continuity-detail", kwargs={"pk": plan.pk}),
                # A request to the owner: it settles when the revised plan is sent or approved (R4-XCUT-04).
                about=plan,
            )
            if improvement is not None:
                # Task creation needs task-management capability, a different domain than
                # continuity; without it the improvement stays open for manual task creation
                # and the transition below records that no task was created.
                try:
                    improvement = create_improvement_task(actor=actor, record=improvement)
                except PermissionDenied:
                    pass
            record_transition(
                plan,
                actor,
                "REVIEW_REQUIRED",
                metadata={
                    "exercise": str(exercise.pk),
                    "outcome": outcome,
                    "improvement_task": str(improvement.task_id)
                    if improvement and improvement.task_id
                    else None,
                },
            )
    record_transition(exercise, actor, "COMPLETE", metadata={"outcome": outcome})
    return exercise


@transaction.atomic
def cancel_continuity_exercise(
    exercise: ContinuityExercise,
    actor,
    *,
    reason: str,
) -> ContinuityExercise:
    plan, exercise = _lock_continuity_exercise(exercise)
    if exercise.outcome != ExerciseOutcome.PLANNED:
        raise ValidationError(gettext("Only a planned exercise can be cancelled."))
    if not _can_action(actor, CONTINUITY_WRITE_ROLES, "update", plan.unit_id):
        raise ValidationError(gettext("The user cannot cancel exercises in this scope."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the cancellation."))
    now = timezone.now()
    exercise.outcome = ExerciseOutcome.CANCELLED
    exercise.cancellation_reason = reason
    exercise.cancelled_by = actor
    exercise.cancelled_at = now
    exercise.closed_at = timezone.localdate()
    exercise.full_clean()
    exercise.save(
        update_fields=[
            "outcome",
            "cancellation_reason",
            "cancelled_by",
            "cancelled_at",
            "closed_at",
            "updated_at",
        ]
    )
    record_transition(exercise, actor, "CANCEL", metadata={"reason": reason})
    return exercise


@transaction.atomic
def retire_continuity_plan(
    plan: ContinuityPlan,
    actor,
    *,
    reason: str,
) -> ContinuityPlan:
    plan = _lock_continuity_plan(plan)
    if plan.status == ContinuityPlanStatus.RETIRED:
        raise ValidationError(gettext("The plan's already gone."))
    if not _can_action(actor, CONTINUITY_WRITE_ROLES, "update", plan.unit_id):
        raise ValidationError(gettext("The user cannot withdraw plans in this scope."))
    if plan.exercises.filter(outcome=ExerciseOutcome.PLANNED).exists():
        raise ValidationError(
            gettext("Complete or cancel the planned exercises before withdrawing the plan.")
        )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Report the reason for the withdrawal."))
    plan.status = ContinuityPlanStatus.RETIRED
    plan.retired_by = actor
    plan.retired_at = timezone.now()
    plan.retire_reason = reason
    plan.save(
        update_fields=[
            "status",
            "retired_by",
            "retired_at",
            "retire_reason",
            "updated_at",
        ]
    )
    settle_requests(request_subject(plan))
    record_transition(plan, actor, "RETIRE", metadata={"reason": reason})
    return plan


@transaction.atomic
def complete_supplier_action(
    evaluation: SupplierEvaluation,
    actor,
    *,
    responsible,
    notes: str,
    evidence_url: str,
) -> SupplierEvaluation:
    evaluation = _lock_supplier_evaluation(evaluation, "supplier")
    if evaluation.state != EvaluationState.APPROVED:
        raise ValidationError(gettext("The evaluation needs to be approved to complete its action plan."))
    if not evaluation.action_plan:
        raise ValidationError(gettext("The evaluation does not have an action plan."))
    if evaluation.action_completed_at:
        raise ValidationError(gettext("The action plan has already been completed."))
    _require_action(actor, SUPPLIER_REVIEW_ROLES, "execute", evaluation.unit_id)
    validate_reviewer(
        responsible,
        roles=SUPPLIER_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
    )
    notes = notes.strip()
    evidence_url = evidence_url.strip()
    if not notes or not evidence_url:
        raise ValidationError(gettext("Enter the note and the evidence of completion."))
    evaluation.action_responsible = responsible
    evaluation.action_completed_by = actor
    evaluation.action_completed_at = timezone.now()
    evaluation.action_completion_notes = notes
    evaluation.action_evidence_url = evidence_url
    evaluation.full_clean()
    evaluation.save(
        update_fields=[
            "action_responsible",
            "action_completed_by",
            "action_completed_at",
            "action_completion_notes",
            "action_evidence_url",
            "updated_at",
        ]
    )
    record_transition(
        evaluation,
        actor,
        "COMPLETE",
        metadata={"responsible_id": responsible.pk},
    )
    return evaluation


DECISION_STEPS = (
    DecisionStatus.OPEN.label,
    DecisionStatus.IN_PROGRESS.label,
    DecisionStatus.IMPLEMENTED.label,
)


def decision_next_action(decision: GovernanceDecision, *, can_act: bool) -> dict:
    """Its owner implements the decision and a governance manager records the evidence; a closed decision
    names nobody."""
    from core.forms import person_label
    from core.localization import format_date

    if decision.status == DecisionStatus.IMPLEMENTED:
        return {"action": gettext("Decision implemented"), "responsible": "", "step": len(DECISION_STEPS) + 1}
    if decision.status == DecisionStatus.CANCELLED:
        return {"action": gettext("Decision cancelled"), "responsible": "", "step": 0}
    return {
        "action": gettext(
            "Implement the decision by {value0}; a governance manager records the evidence"
        ).format(value0=format_date(decision.due_date))
        if decision.due_date
        else gettext("Implement the decision; a governance manager records the evidence"),
        "responsible": person_label(decision.owner),
        "step": 1 if decision.status == DecisionStatus.OPEN else 2,
        "can_act": can_act,
    }


@transaction.atomic
def start_decision(decision: GovernanceDecision, actor, *, status_note: str = "") -> GovernanceDecision:
    lock_graph()
    decision = GovernanceDecision.objects.select_for_update().get(pk=decision.pk)
    if not _can_action(actor, DECISION_WRITE_ROLES, "update", decision.unit_id):
        raise ValidationError(gettext("The user cannot manage decisions in this scope."))
    if decision.status != DecisionStatus.OPEN:
        raise ValidationError(gettext("Only pending decisions can start implementation."))
    if status_note is not None and not isinstance(status_note, str):
        raise ValidationError({"status_note": gettext("Invalid")})
    note = (status_note or "").strip()
    decision.status = DecisionStatus.IN_PROGRESS
    if note:
        decision.status_note = note
    decision.full_clean()
    decision.save()
    record_transition(
        decision,
        actor,
        "START",
        metadata={"status_note": decision.status_note} if decision.status_note else None,
    )
    return decision


@transaction.atomic
def implement_decision(decision: GovernanceDecision, actor, *, evidence_url: str) -> GovernanceDecision:
    lock_graph()
    decision = GovernanceDecision.objects.select_for_update().get(pk=decision.pk)
    if not _can_action(actor, DECISION_WRITE_ROLES, "update", decision.unit_id):
        raise ValidationError(gettext("The user cannot manage decisions in this scope."))
    if decision.status not in DECISION_OPEN_STATUSES:
        raise ValidationError(gettext("Only open decisions can be marked as implemented."))
    if evidence_url is not None and not isinstance(evidence_url, str):
        raise ValidationError({"evidence_url": gettext("Enter the evidence address.")})
    evidence_url = (evidence_url or "").strip()
    if not evidence_url:
        raise ValidationError(gettext("Enter the evidence address."))
    decision.status = DecisionStatus.IMPLEMENTED
    decision.evidence_url = evidence_url
    decision.full_clean()
    decision.save()
    record_transition(decision, actor, "IMPLEMENT", metadata={"evidence_url": evidence_url})
    return decision


@transaction.atomic
def cancel_decision(decision: GovernanceDecision, actor, *, reason: str) -> GovernanceDecision:
    lock_graph()
    decision = GovernanceDecision.objects.select_for_update().get(pk=decision.pk)
    if not _can_action(actor, DECISION_WRITE_ROLES, "update", decision.unit_id):
        raise ValidationError(gettext("The user cannot manage decisions in this scope."))
    if decision.status not in DECISION_OPEN_STATUSES:
        raise ValidationError(gettext("Only open decisions can be cancelled."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Please state the reason for cancelling the decision."))
    decision.status = DecisionStatus.CANCELLED
    decision.status_note = reason
    decision.full_clean()
    decision.save()
    record_transition(decision, actor, "CANCEL", metadata={"reason": reason})
    return decision
