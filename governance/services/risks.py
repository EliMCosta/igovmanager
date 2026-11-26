from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ProgramControl,
)
from compliance.services.dashboard import effective_control_rows
from core.holders import held_by_q, holder_label, holder_users, holds
from core.models import AuditEvent, CapabilityCode, NotificationSeverity, Role, RoleAssignment
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    has_action_capability,
    scope_queryset,
    unit_tree,
)
from core.review import (
    notify,
    notify_holders,
    record_transition,
    request_subject,
    reviewer_queryset,
    settle_notifications,
    settle_requests,
)
from governance.models import (
    Criticality,
    GovernanceRisk,
    GovernanceRiskAssessment,
    GovernanceRiskControl,
    RiskAssessmentDecision,
    RiskPolicy,
    RiskPolicyState,
    RiskResponse,
    RiskStatus,
    acceptance_problem,
    level_q,
    level_rank,
)
from work.project_services import lock_graph

RISK_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)
RISK_TREATMENT_FIELDS = frozenset(
    {
        "residual_probability",
        "residual_impact",
        "response",
        "treatment_plan",
        "external_decision_required",
        "requested_resources",
        "due_date",
        "next_review",
        "status",
    }
)


def can_manage_risk(user, risk: GovernanceRisk | None = None) -> bool:
    if not user or not user.is_authenticated:
        return False
    if risk is None:
        return any(has_action_capability(user, role, "update") for role in RISK_WRITE_ROLES)
    return any(
        has_action_capability(user, role, "update", unit_id=str(risk.unit_id)) for role in RISK_WRITE_ROLES
    )


def _ensure_risk_manager(actor, risk: GovernanceRisk) -> None:
    if not can_manage_risk(actor, risk):
        raise PermissionDenied(gettext("You can't keep risks in this scope."))


def ensure_risk_treatment_owner(actor, risk: GovernanceRisk, changes: dict) -> None:
    if holds(actor, risk, "owner"):
        return
    # A form error, not a denial: the editor may keep the other changes and save again.
    if changes.get("_acceptance_changed") or any(
        field in changes and getattr(risk, field) != value
        for field, value in changes.items()
        if field in RISK_TREATMENT_FIELDS
    ):
        raise ValidationError(
            gettext("Only the person responsible for the risk can register treatment or acceptance.")
        )


def _current_policy() -> RiskPolicy:
    policy = RiskPolicy.current()
    if policy is None:
        raise ValidationError(gettext("There is no approved and effective risk policy."))
    return policy


def announce_risk_policy_draft(policy: RiskPolicy, actor) -> None:
    """Ask who may approve a new draft to do it: approve_risk_policy refuses its author."""
    from core.forms import person_label
    from core.localization import localized_date
    from work.permissions import eligible_users

    approvers = eligible_users([], capability=CapabilityCode.GOVERNANCE_MANAGE, action="approve")
    for approver in approvers.exclude(pk=actor.pk):
        notify(
            approver,
            key=f"risk-policy-draft:{policy.pk}:{approver.pk}",
            title=format_lazy(
                gettext_lazy("Risk policy {value0} awaits your approval"), value0=f"{policy.version}"
            ),
            message=format_lazy(
                gettext_lazy("Drafted by {value0}; it takes effect from {value1} once approved."),
                value0=person_label(actor),
                value1=localized_date(policy.effective_from),
            ),
            link=reverse("management:risk-policy-list"),
            about=policy,
        )


def risk_policy_authors(policy: RiskPolicy) -> set:
    """Its creator and everyone who saved the draft: none of them may approve it."""
    return {
        policy.created_by_id,
        *AuditEvent.objects.filter(
            object_type=policy._meta.label_lower, object_id=str(policy.pk), action__in=("CREATE", "UPDATE")
        ).values_list("actor_id", flat=True),
    } - {None}


@transaction.atomic
def approve_risk_policy(policy: RiskPolicy, actor) -> RiskPolicy:
    if not has_action_capability(actor, CapabilityCode.GOVERNANCE_MANAGE, "approve", unit_id=""):
        raise PermissionDenied(gettext("Only organizational governance can approve risk policy."))
    policy = RiskPolicy.objects.select_for_update().get(pk=policy.pk)
    if policy.state != RiskPolicyState.DRAFT:
        raise ValidationError(gettext("Only a draft policy can be approved."))
    if actor.pk in risk_policy_authors(policy):
        raise ValidationError(gettext("The risk policy must be approved by someone other than its authors."))
    policy.state = RiskPolicyState.APPROVED
    policy.approved_by = actor
    policy.approved_at = timezone.now()
    policy.full_clean()
    # A policy taking effect later leaves the one in effect APPROVED until then; current()
    # switches by effective_from and the next approval supersedes it.
    in_effect = RiskPolicy.current() if policy.effective_from > timezone.localdate() else None
    RiskPolicy.objects.filter(state=RiskPolicyState.APPROVED).exclude(
        pk__in=[policy.pk, *([in_effect.pk] if in_effect else [])]
    ).update(
        state=RiskPolicyState.SUPERSEDED,
        updated_at=timezone.now(),
    )
    policy.save(
        update_fields=["state", "approved_by", "approved_at", "updated_at"],
    )
    settle_requests(request_subject(policy))
    AuditEvent.append(
        action="RISK_POLICY_APPROVED",
        object_type="governance.riskpolicy",
        object_id=str(policy.pk),
        actor=actor,
        source="WEB/API",
        metadata={"version": policy.version},
    )
    return policy


def _history_values(risk: GovernanceRisk, policy: RiskPolicy, actor, decision: str, rationale: str):
    return {
        "risk": risk,
        "policy": policy,
        "decision": decision,
        "assessed_by": actor,
        "inherent_probability": risk.probability,
        "inherent_impact": risk.impact,
        "residual_probability": risk.residual_probability,
        "residual_impact": risk.residual_impact,
        "response": risk.response,
        "treatment_plan": risk.treatment_plan,
        "due_date": risk.due_date,
        "next_review": risk.next_review,
        "status": risk.status,
        "rationale": rationale,
        "accepted_until": None,
        "priority_weight": risk.priority_weight,
    }


# What an assessment snapshot keeps (_history_values) besides the acceptance terms: a risk edit
# touching none of them is no reassessment, and the generic audit log records it.
RISK_ASSESSMENT_FIELDS = frozenset(
    {
        "probability",
        "impact",
        "residual_probability",
        "residual_impact",
        "response",
        "treatment_plan",
        "due_date",
        "next_review",
        "status",
    }
)


def missing_justification(*, response, status, previous_status, rationale: str, changed=()) -> str | None:
    """What a recorded assessment lacks without a justification typed now, or None.

    ``previous_status`` is None for a new risk, whose first assessment needs one only to close
    or accept it; a reassessment always needs one. ``changed`` names the assessed fields the edit
    changes: moving only the status is justified as such.
    """
    if rationale.strip():
        return None
    if status == RiskStatus.CLOSED and previous_status != RiskStatus.CLOSED:
        return gettext("Justify the closure and register the updated residual assessment.")
    if response == RiskResponse.ACCEPT:
        return gettext("Justify acceptance of the risk.")
    if previous_status is None:
        return None
    if set(changed) == {"status"}:
        return gettext("Justify the status change.")
    return gettext("Justify the reassessment of the risk.")


_SNAPSHOT_COMPARISON_FIELDS = (
    "response",
    "treatment_plan",
    "due_date",
    "next_review",
    "status",
)


def _derive_risk_decision(risk: GovernanceRisk, previous, *, accepted_until) -> str:
    """Derive the assessment decision from the risk and its last snapshot.

    Precedence: CLOSURE (status just became CLOSED) > ACCEPTANCE (response is
    ACCEPT and either it wasn't before, or the acceptance terms changed) >
    INITIAL (no prior snapshot) > REASSESSMENT (the residual changed, whatever moved
    with it) > TREATMENT (treatment, response or status changed since the last
    snapshot) > REASSESSMENT (nothing material changed).
    """
    was_closed = previous is not None and previous.status == RiskStatus.CLOSED
    if risk.status == RiskStatus.CLOSED and not was_closed:
        return RiskAssessmentDecision.CLOSURE
    was_accepted = previous is not None and previous.response == RiskResponse.ACCEPT
    terms_changed = bool(accepted_until) and was_accepted and previous.accepted_until != accepted_until
    if risk.response == RiskResponse.ACCEPT and (not was_accepted or terms_changed):
        return RiskAssessmentDecision.ACCEPTANCE
    if previous is None:
        return RiskAssessmentDecision.INITIAL
    if (previous.residual_probability, previous.residual_impact) != (
        risk.residual_probability,
        risk.residual_impact,
    ):
        return RiskAssessmentDecision.REASSESSMENT
    if any(getattr(previous, field) != getattr(risk, field) for field in _SNAPSHOT_COMPARISON_FIELDS):
        return RiskAssessmentDecision.TREATMENT
    return RiskAssessmentDecision.REASSESSMENT


@transaction.atomic
def record_risk_snapshot(
    risk: GovernanceRisk,
    actor,
    *,
    rationale: str = "",
    accepted_until=None,
) -> GovernanceRiskAssessment:
    _ensure_risk_manager(actor, risk)
    from governance.services.institutional_risks import validate_risk_progress

    previous = risk.assessments.first()
    decision = _derive_risk_decision(risk, previous, accepted_until=accepted_until)
    # A new acceptance or residual is not what the second line approved.
    reopened = decision == RiskAssessmentDecision.ACCEPTANCE or (
        previous is not None
        and (previous.residual_probability, previous.residual_impact)
        != (risk.residual_probability, risk.residual_impact)
    )
    if reopened and risk.acceptance_approved_at:
        risk.acceptance_approved_by = risk.acceptance_approved_at = None
        risk.save(update_fields=["acceptance_approved_by", "acceptance_approved_at", "updated_at"])
    validate_risk_progress(risk, previous=previous, rationale=rationale)
    policy = _current_policy()
    if decision == RiskAssessmentDecision.ACCEPTANCE:
        # Only granting or changing an acceptance is the owner's; other edits carry it forward.
        if not holds(actor, risk, "owner"):
            raise ValidationError(
                gettext("Only the person responsible for the risk can register treatment or acceptance.")
            )
        if not accepted_until:
            raise ValidationError({"accepted_until": gettext("Acceptance shall be valid.")})
        if not rationale.strip():
            raise ValidationError({"rationale": gettext("Justify acceptance of the risk.")})
    elif risk.response == RiskResponse.ACCEPT:
        # Acceptance carried forward unchanged: keep the still-valid prior terms, not the
        # justification, which belongs to whoever assessed then.
        if not accepted_until:
            accepted_until = previous.accepted_until if previous else None
        if not accepted_until:
            raise ValidationError({"accepted_until": gettext("Acceptance shall be valid.")})
        if not rationale.strip():
            raise ValidationError({"rationale": gettext("Justify acceptance of the risk.")})
    values = _history_values(risk, policy, actor, decision, rationale.strip())
    values["accepted_until"] = accepted_until
    values["reporting_snapshot"] = {
        "title": risk.title,
        "code": risk.code,
        "description": risk.description,
        "risk_factors": risk.risk_factors,
        "potential_consequences": risk.potential_consequences,
        "observations": risk.observations,
        "owner": holder_label(risk, "owner"),
        "unit": risk.unit.name,
        "category": str(risk.category),
        "owner_id": str(risk.owner_id),
        "unit_id": str(risk.unit_id),
        "posture": posture_snapshot(risk_exposure_posture(risk, policy)),
        "context": risk.context,
        "objectives": [objective.code for objective in risk.objectives.order_by("code")],
        "factors": [
            {
                "role": factor.role,
                "source": factor.source,
                "type": str(factor.factor_type) if factor.factor_type_id else "",
                "description": factor.description,
            }
            for factor in risk.factors.select_related("factor_type")
        ],
        "priority_weight": risk.priority_weight,
        "priority_score": risk.priority_score,
    }
    # Only the owner's reassessment considers the control results; other edits carry them forward.
    values["reporting_snapshot"]["control_review_sources"] = (
        risk_review_context(risk)["sources"]
        if holds(actor, risk, "owner")
        else recorded_review_sources(risk, previous)
    )
    history = GovernanceRiskAssessment.objects.create(**values)
    if holds(actor, risk, "owner"):
        settle_notifications(f"risk-review:{risk.pk}:")
    AuditEvent.append(
        action="RISK_ASSESSED",
        object_type="governance.governancerisk",
        object_id=str(risk.pk),
        actor=actor,
        source="WEB/API",
        metadata={
            "assessment_id": str(history.pk),
            "decision": decision,
            "policy_version": policy.version,
            "residual_score": risk.residual_score,
        },
    )
    if decision == RiskAssessmentDecision.CLOSURE:
        from governance.services.grc_work import finish_task
        from governance.services.institutional_risks import supersede_stale_referrals

        # The risk was saved (and the task graph locked) before its snapshot.
        supersede_stale_referrals(risk, actor)
        # Nobody chases a closed risk's current referral; its return can still be recorded.
        for referral in risk.referrals.filter(outcome="PENDING"):
            finish_task(referral, cancelled=True, actor=actor)
    # A new assessment answers a return of the acceptance (acceptance_return).
    settle_notifications(f"risk-acceptance-returned:{risk.pk}:")
    # ... and the owner's request to re-assess a risk whose control left the baseline.
    settle_requests(request_subject(risk), recipient_id=risk.owner_id)
    _sync_acceptance_decision(risk, actor, previous=previous, reopened_by=history if reopened else None)
    return history


def acceptance_awaits_decision(risk: GovernanceRisk) -> bool:
    """An acceptance above appetite waits for a risk manager other than the owner (second line).

    When the external decision is required (flagged, or at the escalation threshold) it decides
    instead, so the second line is not asked as well.
    """
    policy = RiskPolicy.current()
    return bool(
        risk.response == RiskResponse.ACCEPT
        and risk.status != RiskStatus.CLOSED
        and policy
        and above_appetite_below_escalation(policy, risk.residual_probability, risk.residual_impact)
        and not risk.external_decision_required
        and not risk.acceptance_approved_at
        and acceptance_problem(
            policy,
            risk.residual_probability,
            risk.residual_impact,
            category_id=risk.category_id,
            unit=risk.unit,
        )
        is None
    )


def _require_acceptance_pending(risk: GovernanceRisk) -> None:
    """Refuse to decide an acceptance that awaits nothing, or that already went back to its owner."""
    if not acceptance_awaits_decision(risk):
        raise ValidationError(gettext("This risk acceptance does not await approval."))
    if acceptance_return(risk):
        raise ValidationError(gettext("This acceptance was already returned to the owner."))


def acceptance_pending(risk: GovernanceRisk) -> bool:
    """The second line may decide now: an acceptance awaiting it that the owner has not been sent back."""
    return acceptance_awaits_decision(risk) and not acceptance_return(risk)


def _sync_acceptance_decision(risk: GovernanceRisk, actor, *, previous, reopened_by) -> None:
    """Keep the second-line decision task open while the acceptance awaits it.

    ``reopened_by`` is the assessment that asked for a new decision: the deciders hear of it.
    """
    from governance.services.grc_work import finish_task, pending_task

    if not acceptance_awaits_decision(risk):
        # Only an earlier acceptance can have left the task open.
        if previous is not None and previous.response == RiskResponse.ACCEPT:
            finish_task(risk, cancelled=True, actor=actor)
        return
    url = reverse("management:risk-detail", kwargs={"pk": risk.pk}) + "#risk-acceptance-decision"
    title = format_lazy(gettext_lazy("Approve risk acceptance above appetite: {value0}"), value0=risk.code)
    pending_task(
        risk,
        required_capability=action_capability_candidates(CapabilityCode.GOVERNANCE_MANAGE, "update")[0],
        unit_id=risk.unit_id,
        kind="REVIEW",
        title=title,
        url=url,
    )
    if reopened_by is None:
        return
    from core.localization import localized_date

    # An owner who answers a return resends the acceptance: say what the deciders are looking at.
    resubmitted = (
        previous is not None
        and AuditEvent.objects.filter(
            object_type=risk._meta.label_lower,
            object_id=str(risk.pk),
            action="WORKFLOW_RISK_ACCEPTANCE_RETURNED",
            occurred_at__gt=previous.created_at,
        ).exists()
    )
    for user in risk_managers(risk, exclude=[risk.owner_id, *(u.pk for u in holder_users(risk, "owner"))]):
        notify(
            user,
            key=f"risk-acceptance:{risk.pk}:{reopened_by.pk}:{user.pk}",
            title=title,
            message=format_lazy(
                gettext_lazy("Acceptance resubmitted after return: valid until {value0}."),
                value0=localized_date(reopened_by.accepted_until),
            )
            if resubmitted
            else gettext_lazy(
                "The owner accepted the risk above the risk appetite. A risk manager other than the owner approves the acceptance before the risk moves to monitoring."
            ),
            link=url,
            actor=actor,
            about=risk,
        )


def risk_managers(risk: GovernanceRisk, *, exclude=()) -> list:
    """Active risk managers who may act on the risk in its unit, without the given people."""
    from work.permissions import eligible_users

    # The same people who may record the external return (returns_to_record): update, not review.
    candidates = eligible_users(
        {str(risk.unit_id)} if risk.unit_id else set(),
        capability=CapabilityCode.GOVERNANCE_MANAGE,
        action="update",
    )
    return [user for user in candidates.exclude(pk__in=exclude) if can_manage_risk(user, risk)]


def reconcile_acceptance_task(risk: GovernanceRisk) -> None:
    """Daily: an accepted risk keeps its second-line task exactly while acceptance_pending.

    Covers acceptances recorded before the rule, which no snapshot opened a task for, and tasks
    stranded once the appetite was raised or the external decision took over.
    """
    from governance.services.grc_work import finish_task
    from work.models import TERMINAL_TASK_STATUSES, Task

    # Act only on a change: opening or closing takes the global task-graph lock until commit.
    is_open = (
        Task.objects.filter(source_key=f"{risk._meta.label_lower}:{risk.pk}:grc-pending")
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .exists()
    )
    if acceptance_pending(risk) != is_open:
        if is_open:
            finish_task(risk, cancelled=True)
        else:
            # The latest assessment keys the notice: the deciders hear once, not daily.
            _sync_acceptance_decision(risk, None, previous=None, reopened_by=risk.assessments.first())


def _accepted_by(risk: GovernanceRisk) -> set:
    """Who stands behind the acceptance: its owner and whoever recorded it, even after a hand-over."""
    recorder = (
        risk.assessments.filter(decision=RiskAssessmentDecision.ACCEPTANCE)
        .values_list("assessed_by_id", flat=True)
        .first()
    )
    return {risk.owner_id, recorder}


def can_approve_acceptance(user, risk: GovernanceRisk) -> bool:
    """The second line: a risk manager who neither owns nor recorded the pending acceptance."""
    return can_manage_risk(user, risk) and user.pk not in _accepted_by(risk) and acceptance_pending(risk)


def acceptances_awaiting_approval(user, policy: RiskPolicy | None):
    """The risks whose acceptance this user may approve, as can_approve_acceptance decides.

    Category tolerances and returned decisions are resolved only for candidates within capacity.

    ``policy`` is the policy in effect (RiskPolicy.current()), passed in by callers that already read it.
    """
    if policy is None or not can_manage_risk(user):
        return GovernanceRisk.objects.none()
    recorder = (
        GovernanceRiskAssessment.objects.filter(
            risk=OuterRef("pk"), decision=RiskAssessmentDecision.ACCEPTANCE
        )
        .order_by("-created_at")
        .values("assessed_by_id")[:1]
    )
    assessed = (
        GovernanceRiskAssessment.objects.filter(risk=OuterRef("pk"))
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    waiting = (
        GovernanceRisk.objects.filter(
            CapabilityGrants(user).scope_q(CapabilityCode.GOVERNANCE_MANAGE, "update"),
            response=RiskResponse.ACCEPT,
            external_decision_required=False,
            acceptance_approved_at__isnull=True,
        )
        .exclude(status=RiskStatus.CLOSED)
        .exclude(held_by_q(user, "owner"))
        .annotate(
            _recorder=Subquery(recorder),
            _assessed=Subquery(assessed),
        )
        .filter(level_q(policy.appetite_level, policy, above=True))
        .exclude(level_q(policy.escalation_level, policy))
        .exclude(level_q(policy.capacity_level, policy, above=True))
        # Spelled out: excluding a NULL subquery value would also drop risks without a recorder.
        .filter(Q(_recorder__isnull=True) | ~Q(_recorder=user.pk))
    )
    # A returned acceptance waits for its owner (acceptance_return), not for the second line.
    # ponytail: matched in Python: object_id is text and SQLite stores UUID pks without hyphens, so
    # no portable SQL join (as in responsibilities.py); it holds only the acceptances waiting now.
    tolerances = {}
    for entry in policy.category_tolerances.all():
        tolerances.setdefault(entry.category_id, {})[str(entry.unit_id) if entry.unit_id else None] = (
            level_rank(entry.max_level)
        )
    tree = unit_tree() if any(key for entries in tolerances.values() for key in entries) else None
    last_assessed = {}
    above_tolerance = set()
    for pk, assessed_at, category_id, unit_id, p, i in waiting.values_list(
        "pk", "_assessed", "category_id", "unit_id", "residual_probability", "residual_impact"
    ):
        entries = tolerances.get(category_id, {})
        ancestors = tree.ancestor_ids(unit_id) if tree and entries else []
        max_rank = next((entries[key] for key in (str(unit_id), *ancestors, None) if key in entries), None)
        if max_rank is not None and level_rank(policy.level_for(p, i)) > max_rank:
            above_tolerance.add(str(pk))
        else:
            last_assessed[str(pk)] = assessed_at
    returned = AuditEvent.objects.filter(
        object_type=GovernanceRisk._meta.label_lower,
        object_id__in=list(last_assessed),
        action="WORKFLOW_RISK_ACCEPTANCE_RETURNED",
    ).values_list("object_id", "occurred_at")
    sent_back = {
        object_id
        for object_id, at in returned
        if last_assessed[object_id] is None or at > last_assessed[object_id]
    }
    return waiting.exclude(pk__in=above_tolerance | sent_back)


def acceptance_return(risk: GovernanceRisk):
    """The second line's latest return of the pending acceptance, until the owner records a new assessment."""
    if not acceptance_awaits_decision(risk):
        return None
    events = AuditEvent.objects.filter(
        object_type=risk._meta.label_lower,
        object_id=str(risk.pk),
        action="WORKFLOW_RISK_ACCEPTANCE_RETURNED",
    )
    if latest := risk.assessments.first():
        events = events.filter(occurred_at__gt=latest.created_at)
    return events.select_related("actor").order_by("-occurred_at").first()


@transaction.atomic
def return_risk_acceptance(risk: GovernanceRisk, actor, *, reason: str) -> GovernanceRisk:
    """The second line sends the acceptance back to the owner, with its reason.

    It leaves the second line's queue until the owner answers with a new assessment.
    """
    from work.project_services import lock_graph

    # Graph before risk, as approve_risk_acceptance does on the same row.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    if actor.pk in _accepted_by(risk):
        raise ValidationError(
            gettext(
                "The acceptance must be approved by a risk manager other than the owner and whoever recorded it."
            )
        )
    _require_acceptance_pending(risk)
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    from governance.services.grc_work import finish_task

    record_transition(risk, actor, "RISK_ACCEPTANCE_RETURNED", metadata={"reason": reason})
    # The task of the second line is done until the owner resubmits (_sync_acceptance_decision).
    finish_task(risk, actor=actor)
    settle_notifications(f"risk-acceptance:{risk.pk}:")
    notify_holders(
        risk,
        "owner",
        key=f"risk-acceptance-returned:{risk.pk}:{timezone.now().isoformat()}",
        title=format_lazy(gettext_lazy("Risk acceptance returned: {value0}"), value0=risk.code),
        message=reason,
        link=reverse("management:risk-detail", kwargs={"pk": risk.pk}),
        severity=NotificationSeverity.WARNING,
        actor=actor,
        about=risk,
    )
    return risk


@transaction.atomic
def approve_risk_acceptance(risk: GovernanceRisk, actor) -> GovernanceRisk:
    from governance.services.grc_work import finish_task
    from work.project_services import lock_graph

    # Graph before risk, as transition_task does: the approval closes the decision task.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    if actor.pk in _accepted_by(risk):
        raise ValidationError(
            gettext(
                "The acceptance must be approved by a risk manager other than the owner and whoever recorded it."
            )
        )
    _require_acceptance_pending(risk)
    risk.acceptance_approved_by, risk.acceptance_approved_at = actor, timezone.now()
    risk.save(update_fields=["acceptance_approved_by", "acceptance_approved_at", "updated_at"])
    finish_task(risk, actor=actor)
    record_transition(
        risk, actor, "RISK_ACCEPTANCE_APPROVED", metadata={"residual_score": risk.residual_score}
    )
    settle_notifications(f"risk-acceptance:{risk.pk}:")
    notify_holders(
        risk,
        "owner",
        key=f"risk-acceptance-approved:{risk.pk}:{risk.acceptance_approved_at.isoformat()}",
        title=format_lazy(gettext_lazy("Risk acceptance approved: {value0}"), value0=risk.code),
        message=gettext_lazy(
            "The acceptance above the risk appetite was approved. The risk can move to monitoring."
        ),
        link=reverse("management:risk-detail", kwargs={"pk": risk.pk}),
        actor=actor,
    )
    return risk


@transaction.atomic
def assess_risk(
    risk: GovernanceRisk,
    actor,
    *,
    rationale: str = "",
    accepted_until=None,
    inherent_probability: int | None = None,
    inherent_impact: int | None = None,
    residual_probability: int | None = None,
    residual_impact: int | None = None,
    response: str | None = None,
    treatment_plan: str | None = None,
    due_date=None,
    next_review=None,
    status: str | None = None,
) -> GovernanceRiskAssessment:
    from work.project_services import lock_graph

    # Graph before risk, as transition_task does: saving the risk syncs its tasks.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    if not holds(actor, risk, "owner"):
        raise PermissionDenied(
            gettext("The assessment shall be recorded by the person responsible for the risk.")
        )
    for field, value in {
        "probability": inherent_probability,
        "impact": inherent_impact,
        "residual_probability": residual_probability,
        "residual_impact": residual_impact,
        "response": response,
        "treatment_plan": treatment_plan,
        "due_date": due_date,
        "next_review": next_review,
        "status": status,
    }.items():
        if value is not None:
            setattr(risk, field, value)
    risk.full_clean()
    risk.save()
    return record_risk_snapshot(
        risk,
        actor,
        rationale=rationale,
        accepted_until=accepted_until,
    )


def acceptance_expired(risk: GovernanceRisk) -> bool:
    """The recorded acceptance ended before today: it is renewed by a new assessment, not carried on."""
    latest = risk.assessments.first()
    return bool(latest and latest.accepted_until and latest.accepted_until < timezone.localdate())


def awaits_monitoring(risk: GovernanceRisk) -> bool:
    """An open accepted risk that waits for no second-line decision: the owner moves it to monitoring.

    That is a still valid acceptance the second line approved, or one that needed no approval.
    Whatever the external decision gate lacks is refused by the assessment itself.
    """
    return bool(
        risk.response == RiskResponse.ACCEPT
        and risk.status == RiskStatus.OPEN
        and not acceptance_awaits_decision(risk)
        and risk.acceptance_valid
    )


@transaction.atomic
def start_monitoring(risk: GovernanceRisk, actor) -> GovernanceRiskAssessment:
    """The owner moves an open accepted risk, with no second-line decision pending, on to monitoring.

    The recorded terms and justification carry over: nothing is reassessed, so an approval stands.
    """
    from work.project_services import lock_graph

    # Graph before risk, as approve_risk_acceptance does on the same row.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    if not holds(actor, risk, "owner"):
        # Only the owner is offered the button: anything else is a forged request.
        raise PermissionDenied
    if risk.response == RiskResponse.ACCEPT and acceptance_expired(risk):
        raise ValidationError(gettext("The acceptance has expired: record a new assessment."))
    if not awaits_monitoring(risk):
        raise ValidationError(
            gettext("Only an open, accepted risk that awaits no approval can start monitoring.")
        )
    latest = risk.assessments.first()
    return assess_risk(
        risk, actor, status=RiskStatus.MONITORING, rationale=latest.rationale if latest else ""
    )


@transaction.atomic
def set_risk_controls(risk: GovernanceRisk, actor, controls) -> GovernanceRisk:
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    _ensure_risk_manager(actor, risk)
    controls = list(controls)
    from governance.services.institutional_risks import central_manager

    allowed = scope_queryset(
        ProgramControl.objects.select_related("baseline__program"),
        actor,
        field="baseline__program__unit_id",
        capability=CapabilityCode.GOVERNANCE_MANAGE,
    ).filter(
        baseline__state="ACTIVE",
    )
    if not (risk.program_id and central_manager(actor)):
        allowed = allowed.filter(baseline__program__unit_id=risk.unit_id)
    allowed_ids = {item.pk for item in allowed}
    if any(control.pk not in allowed_ids for control in controls):
        raise PermissionDenied(gettext("A related control is beyond the scope of risk."))
    controls = list(allowed.filter(pk__in=[control.pk for control in controls]))
    current_ids = set(risk.program_controls.values_list("pk", flat=True))
    requested_ids = {control.pk for control in controls}
    for control in controls:
        if control.pk not in current_ids:
            GovernanceRiskControl.objects.create(risk=risk, program_control=control, linked_by=actor)
    GovernanceRiskControl.objects.filter(risk=risk).exclude(program_control_id__in=requested_ids).delete()
    # Every risk save passes its controls; only a changed set is worth a line in the trail.
    if requested_ids != current_ids:
        AuditEvent.append(
            action="RISK_CONTROLS_LINKED",
            object_type="governance.governancerisk",
            object_id=str(risk.pk),
            actor=actor,
            source="WEB/API",
            metadata={"program_control_ids": sorted(str(value) for value in requested_ids)},
        )
    return risk


def _empty_result_counts() -> dict[str, int]:
    return {
        ConformityResult.CONFORMS: 0,
        ConformityResult.PARTIAL: 0,
        ConformityResult.NONCONFORMING: 0,
        ConformityResult.NOT_APPLICABLE: 0,
        "UNTESTED": 0,
        "EXCEPTION": 0,
        "RETIRED": 0,
    }


@transaction.atomic
def reconcile_baseline_risk_controls(baseline, actor) -> None:
    """Move live risk links to the current control; retain removed links for review."""
    current = {item.control.code: item for item in baseline.controls.select_related("control")}
    # Use the same risk-before-links lock order as set_risk_controls.
    lock_graph()
    list(
        GovernanceRisk.objects.select_for_update(of=("self",))
        .filter(control_links__program_control__baseline__program=baseline.program)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    links = list(
        GovernanceRiskControl.objects.select_for_update(of=("self",))
        .filter(program_control__baseline__program=baseline.program)
        .exclude(program_control__baseline=baseline)
        .select_related("program_control__control", "risk")
        .order_by("risk_id", "pk")
    )
    from compliance.services.scf_equivalence import resolve_target_control

    for link in links:
        old_id = str(link.program_control_id)
        replacement = current.get(link.program_control.control.code)
        if replacement is None:
            target_ctrl, _ = resolve_target_control(link.program_control.control, baseline.release)
            if target_ctrl is not None:
                replacement = current.get(target_ctrl.code)
        if replacement:
            existing = GovernanceRiskControl.objects.filter(
                risk=link.risk, program_control=replacement
            ).exists()
            if existing:
                link.delete()
            else:
                link.program_control = replacement
                link.save(update_fields=["program_control", "updated_at"])
        elif AuditEvent.objects.filter(
            action="RISK_CONTROL_REMOVED_FROM_BASELINE",
            object_id=str(link.risk_id),
            before__program_control_id=old_id,
        ).exists():
            # Kept for review and already flagged when its control left an earlier revision.
            continue
        else:
            GovernanceRisk.objects.filter(pk=link.risk_id, next_review__gt=timezone.localdate()).update(
                next_review=timezone.localdate()
            )
            notify_holders(
                link.risk,
                "owner",
                key=f"risk-control-removed:{baseline.pk}:{link.pk}",
                title=format_lazy(gettext_lazy("Re-assess risk {value0}"), value0=f"{link.risk.code}"),
                message=format_lazy(
                    gettext_lazy(
                        "Control {value0} no longer integrates the current baseline. Review the treatment and the links of risk."
                    ),
                    value0=f"{link.program_control.control.code}",
                ),
                link=reverse("management:risk-detail", kwargs={"pk": link.risk_id}),
                severity=NotificationSeverity.WARNING,
                about=link.risk,
            )
        AuditEvent.append(
            action="RISK_CONTROL_RECONCILED" if replacement else "RISK_CONTROL_REMOVED_FROM_BASELINE",
            object_type="governance.governancerisk",
            object_id=str(link.risk_id),
            actor=actor,
            source="SYSTEM",
            before={"program_control_id": old_id},
            after={
                "program_control_id": str(replacement.pk) if replacement else None,
                "baseline_id": str(baseline.pk),
            },
        )


def above_appetite_below_escalation(policy: RiskPolicy, probability: int, impact: int) -> bool:
    """Accepting this cell needs the second line: beyond appetite, yet short of an external decision."""
    rank = level_rank(policy.level_for(probability, impact))
    return level_rank(policy.appetite_level) < rank < level_rank(policy.escalation_level)


class AppetiteStatus:
    """Where a residual level sits against the policy (Metodologia 6.2.2; COSO ERM 7)."""

    WITHIN_APPETITE = "WITHIN_APPETITE"
    ABOVE_APPETITE = "ABOVE_APPETITE"
    ABOVE_CAPACITY = "ABOVE_CAPACITY"
    LABELS = {
        WITHIN_APPETITE: gettext_lazy("Within appetite"),
        ABOVE_APPETITE: gettext_lazy("Above appetite, within capacity"),
        ABOVE_CAPACITY: gettext_lazy("Above capacity"),
    }


def risk_exposure_posture(risk: GovernanceRisk, policy: RiskPolicy | None = None) -> dict:
    """The risk's levels and where its residual level sits against appetite, capacity and tolerance."""
    policy = policy or RiskPolicy.current()
    posture = {
        "policy_version": policy.version if policy else None,
        "inherent_score": risk.inherent_score,
        "residual_score": risk.residual_score,
        "inherent_level": None,
        "residual_level": None,
        "appetite_level": None,
        "capacity_level": None,
        "escalation_level": None,
        "tolerance_level": None,
        "tolerance_scope": None,
        "appetite_status": None,
        "appetite_status_label": None,
        "within_appetite": None,
        "within_capacity": None,
        "within_tolerance": None,
        "escalation_required": None,
        "acceptance_valid": risk.acceptance_valid,
    }
    if policy is None:
        return posture
    residual = policy.level_for(risk.residual_probability, risk.residual_impact)
    rank = level_rank(residual)
    tolerance, entry = policy.tolerance_for(risk.category_id, risk.unit)
    status = (
        AppetiteStatus.WITHIN_APPETITE
        if rank <= level_rank(policy.appetite_level)
        else AppetiteStatus.ABOVE_APPETITE
        if rank <= level_rank(policy.capacity_level)
        else AppetiteStatus.ABOVE_CAPACITY
    )
    posture.update(
        {
            "inherent_level": policy.level_for(risk.probability, risk.impact),
            "residual_level": residual,
            "appetite_level": Criticality(policy.appetite_level),
            "capacity_level": Criticality(policy.capacity_level),
            "escalation_level": Criticality(policy.escalation_level),
            "tolerance_level": tolerance,
            # Where the tolerance came from: a unit, the whole organization, or the policy capacity.
            "tolerance_scope": (entry.unit.name if entry.unit_id else gettext("Organization"))
            if entry
            else gettext("Policy capacity"),
            "appetite_status": status,
            "appetite_status_label": AppetiteStatus.LABELS[status],
            "within_appetite": status == AppetiteStatus.WITHIN_APPETITE,
            "within_capacity": status != AppetiteStatus.ABOVE_CAPACITY,
            "within_tolerance": rank <= level_rank(tolerance),
            "escalation_required": rank >= level_rank(policy.escalation_level),
        }
    )
    return posture


def posture_snapshot(posture: dict) -> dict:
    """The posture as plain JSON for an assessment's reporting snapshot."""
    return {
        key: (str(value) if value is not None and not isinstance(value, bool | int) else value)
        for key, value in posture.items()
        if key not in {"appetite_status_label", "acceptance_valid"}
    }


RISK_STEPS = (gettext_lazy("Assess"), gettext_lazy("Treat"), gettext_lazy("Review"))


def risk_next_action(
    risk: GovernanceRisk,
    planning: dict | None = None,
    *,
    can_act: bool = False,
    show_reference: bool = False,
    can_decide: bool = False,
    viewer=None,
) -> dict:
    """What the risk owner does next, for the workflow block on the risk page.

    ``planning`` is the coverage panel already built for the page; the gates it and the
    external decision impose are listed so the owner sees them before being refused.
    ``can_act`` is for the owner, the only one who may move the treatment on.
    ``show_reference`` follows treatment_issues: risk managers read the gates with their
    protocol; everyone else is told what the treatment waits for.
    ``can_decide`` is for the other risk managers, who approve an acceptance above appetite.
    ``viewer`` is the reader: while the treatment runs, the assignees of the open tasks are the ones in charge.
    """
    from core.forms import person_label
    from core.issues import Issue
    from core.localization import format_date
    from governance.services.institutional_risks import (
        awaiting_decision,
        treatment_action_rows,
        treatment_issues,
    )

    if risk.status == RiskStatus.CLOSED:
        return {"action": gettext("Risk closed"), "responsible": "", "step": 4}
    result = {"responsible": holder_label(risk, "owner"), "can_act": can_act}
    pending = list(treatment_issues(risk, show_reference=show_reference))
    if pending and not show_reference:
        pending = [awaiting_decision(risk)]
    if pending and not risk.external_decision_required:
        # Nobody ticked "depends on an external decision": the exposure is what requires it.
        posture = risk_exposure_posture(risk)
        if posture["escalation_required"]:
            pending.append(
                Issue(
                    gettext(
                        "Residual level {value0} ≥ escalation level {value1}: an external decision is required."
                    ).format(value0=posture["residual_level"].label, value1=posture["escalation_level"].label)
                )
            )
    review = format_date(risk.next_review)
    if returned := acceptance_return(risk):
        # The second line is done: the owner answers by changing the response or the acceptance terms.
        return {
            **result,
            "action": gettext("Review the returned acceptance (returned on {value0} by {value1})").format(
                value0=format_date(timezone.localtime(returned.occurred_at).date()),
                value1=person_label(returned.actor) if returned.actor_id else returned.actor_identifier,
            ),
            "step": 3,
            "pending": [
                Issue(returned.metadata.get("reason", "")),
                *(
                    [
                        Issue(
                            gettext("Edit the risk"),
                            url=reverse("management:risk-edit", kwargs={"pk": risk.pk}),
                        )
                    ]
                    if can_act
                    else []
                ),
            ],
        }
    if risk.response == RiskResponse.ACCEPT and acceptance_awaits_decision(risk):
        pending = [
            Issue(
                gettext(
                    "The residual risk {value0} is above the appetite: it moves to monitoring once approved."
                ).format(value0=risk.residual_score),
                url=reverse("management:risk-detail", kwargs={"pk": risk.pk}) + "#risk-acceptance-decision",
            )
        ]
        deciders = [person_label(user) for user in risk_managers(risk, exclude=_accepted_by(risk))]
        return {
            "responsible": ", ".join(deciders[:3]) + ("…" if len(deciders) > 3 else "")
            if deciders
            else gettext("a risk manager other than the owner"),
            "can_act": can_decide,
            "action": gettext("Approve the acceptance above the risk appetite"),
            "step": 3,
            "pending": pending,
        }
    if awaits_monitoring(risk) and not pending:
        # Approved by the second line, or needing none: the owner moves the risk to monitoring in one step.
        return {
            **result,
            "action": gettext("Acceptance approved: move the risk to monitoring")
            if risk.acceptance_approved_at
            else gettext("Acceptance recorded: move the risk to monitoring"),
            "step": 3,
            "pending": [
                Issue(
                    gettext("Start monitoring"),
                    url=reverse("management:risk-detail", kwargs={"pk": risk.pk}) + "#risk-start-monitoring",
                )
            ]
            if can_act
            else [],
        }
    if (
        risk.response == RiskResponse.ACCEPT
        and risk.status == RiskStatus.OPEN
        and not acceptance_awaits_decision(risk)
        and acceptance_expired(risk)
    ):
        # The page says so too: the owner records a new assessment instead of carrying the old terms on.
        return {
            **result,
            "action": gettext("The acceptance has expired: record a new assessment."),
            "step": 3,
            "pending": [
                Issue(gettext("Edit the risk"), url=reverse("management:risk-edit", kwargs={"pk": risk.pk}))
            ]
            if can_act
            else [],
        }
    if risk.response == RiskResponse.ACCEPT:
        latest = risk.assessments.first()
        until = latest.accepted_until if latest and latest.response == RiskResponse.ACCEPT else None
        if not until:
            action = gettext("Review the risk by {value0}").format(value0=review)
        elif risk.acceptance_valid:
            action = gettext("Accepted until {value0}; review by {value1}").format(
                value0=format_date(until), value1=review
            )
        else:
            action = gettext(
                "Acceptance of this risk has expired or no longer meets the current policy. Record a new assessment."
            )
        return {**result, "action": action, "step": 3, "pending": pending}
    if risk.status == RiskStatus.OPEN:
        # Assessed on saving, an open risk waits only for the gates that start its treatment.
        external = bool(pending)
        uncovered = bool(planning and planning["state"] != "AUTHORIZED")
        if uncovered:
            # Where the first linked action is fixed, else the first path the panel offers, else the panel.
            url = (
                next((row["resolution_url"] for row in planning.get("rows", ()) if row["reason"]), None)
                or next((path.url for path in planning.get("paths", ()) if path.url), None)
                or reverse("management:risk-detail", kwargs={"pk": risk.pk}) + "#risk-planning"
            )
            planners = planning.get("planners")
            acts = can_act
            if planners:
                # A coverage request is open: the next step is the planners', whoever asked.
                acts = viewer is not None and viewer in planners
                result = {
                    "responsible": ", ".join(person_label(user) for user in planners[:3])
                    + ("…" if len(planners) > 3 else ""),
                    "can_act": acts,
                }
            if acts:
                first = Issue(
                    gettext("Link the risk to an authorized planning action before starting treatment."),
                    url=url,
                )
            elif planners:
                first = Issue(gettext("Waiting for the planning managers to cover the request."))
            else:
                # Who cannot act is told what the treatment waits for, not what to do.
                first = Issue(gettext("The treatment waits for an authorized planning action."))
            pending.insert(0, first)
        if pending:
            return {
                **result,
                "action": gettext("Obtain planning coverage and the external decision to start the treatment")
                if uncovered and external
                else gettext("Obtain planning coverage to start the treatment")
                if uncovered
                else gettext("Obtain the external decision to start the treatment"),
                "step": 1,
                "pending": pending,
            }
        # Every gate is met: what is left is starting the treatment on the risk form.
        return {
            **result,
            "action": gettext("Start the treatment: change the status to {value0}").format(
                value0=RiskStatus.TREATING.label
            ),
            "step": 2,
            "pending": [
                Issue(
                    gettext("Edit the risk"),
                    url=reverse("management:risk-edit", kwargs={"pk": risk.pk}) + "#id_status",
                )
            ]
            if can_act
            else [],
        }
    if risk.status == RiskStatus.TREATING:
        if pending:
            return {
                **result,
                "action": gettext("Obtain the external decision before carrying out the treatment"),
                "step": 2,
                "pending": pending,
            }
        actions = [item for item in risk.treatment_actions.active() if item.status != "CANCELLED"]
        open_actions = [item for item in actions if not item.is_terminal]
        if actions and not open_actions:
            return {
                **result,
                "action": gettext("Reassess the residual risk and move it to monitoring"),
                "step": 2,
                "pending": [
                    Issue(
                        gettext("Edit the risk"),
                        url=reverse("management:risk-edit", kwargs={"pk": risk.pk})
                        + "#id_residual_probability",
                    )
                ]
                if can_act
                else [],
            }
        treatment = reverse("management:risk-treatment", kwargs={"pk": risk.pk})
        action = (
            gettext("Carry out the treatment by {value0}").format(value0=format_date(risk.due_date))
            if risk.due_date
            else gettext("Carry out the treatment")
        )
        assignees = [item.assignee_label for item in open_actions if item.assignee_label]
        if assignees:
            # Whoever carries out the open tasks (a person, a position or a role) acts now, not the owner.
            result = {
                "responsible": ", ".join(dict.fromkeys(assignees)),
                "can_act": can_act
                or (viewer is not None and any(item.held_by(viewer) for item in open_actions)),
            }
        return {
            **result,
            "action": action,
            "step": 2,
            "pending": [
                Issue(
                    gettext("{value0} — {value1}, due {value2}").format(
                        value0=item.label,
                        value1=item.assignee_label or "—",
                        value2=format_date(item.due_date),
                    ),
                    url=treatment,
                )
                for item in treatment_action_rows(open_actions, viewer)
            ],
        }
    return {
        **result,
        "action": gettext("Review the risk by {value0}").format(value0=review),
        "step": 3,
        "pending": pending,
    }


@transaction.atomic
def schedule_risk_reviews() -> dict:
    today = timezone.localdate()
    attention = 0
    for risk in GovernanceRisk.objects.exclude(status="CLOSED").select_related("owner"):
        if risk.response == RiskResponse.ACCEPT:
            reconcile_acceptance_task(risk)
        posture = risk_exposure_posture(risk)
        invalid_acceptance = risk.response == RiskResponse.ACCEPT and not posture["acceptance_valid"]
        review_context = risk_review_context(risk)
        if (
            risk.next_review > today
            and not invalid_acceptance
            and not posture["escalation_required"]
            and not review_context["pending"]
        ):
            continue
        attention += 1
        recipients = {person.pk: person for person in holder_users(risk, "owner")}
        if posture["escalation_required"]:
            recipients.update({user.pk: user for user in reviewer_queryset(roles=RISK_WRITE_ROLES)})
        # One notice per situation: a new review date or reason notifies again, a new day does not.
        reason = (
            "escalation"
            if posture["escalation_required"]
            else "acceptance"
            if invalid_acceptance
            else "controls:" + review_context["signature"]
            if review_context["pending"]
            else "review"
        )
        for recipient in recipients.values():
            notify(
                recipient,
                key=f"risk-review:{risk.pk}:{risk.next_review.isoformat()}:{reason}:{recipient.pk}",
                title=format_lazy(gettext_lazy("Risk reassessment: {value0}"), value0=f"{risk.code}"),
                message=(
                    gettext_lazy("The risk exposure requires deliberation of organizational governance.")
                    if posture["escalation_required"]
                    else gettext_lazy(
                        "Reassess the risk using periodic control results and existing evidence. Record whether the assessment and treatment remain appropriate; do not repeat control tests."
                    )
                ),
                link=reverse("management:risk-detail", kwargs={"pk": risk.pk}),
                severity=NotificationSeverity.CRITICAL
                if posture["escalation_required"]
                else NotificationSeverity.WARNING,
            )
    from governance.services.institutional_risks import remind_action_reviews

    return {"attention": attention, "action_reviews_pending": remind_action_reviews(today)}


def risk_control_posture(risk: GovernanceRisk, user=None) -> dict:
    findings = ComplianceFinding.objects.filter(risks=risk)
    control_query = risk.program_controls.all()
    if user is not None:
        from compliance.permissions import scoped_findings, scoped_programs

        findings = findings.filter(pk__in=scoped_findings(user).values("pk"))
        control_query = control_query.filter(baseline__program__in=scoped_programs(user))
    finding_count = findings.count()
    controls = list(
        control_query.select_related("control", "baseline__program", "baseline__parent_revision").all()
    )
    if not controls:
        return {
            "exposure": risk_exposure_posture(risk),
            "control_count": 0,
            "evaluated_count": 0,
            "origin_evaluated_count": 0,
            "suspended_count": 0,
            "result_counts": _empty_result_counts(),
            "weighted_result_totals": _empty_result_counts(),
            "untested_count": 0,
            "overdue_count": 0,
            "exception_count": 0,
            "retired_count": 0,
            "maturity": {"current": None, "target": None, "gap": None},
            "finding_count": finding_count,
            "controls": [],
        }

    programs = ComplianceProgram.objects.filter(pk__in={control.baseline.program_id for control in controls})
    rows = {
        row["program_control"].pk: row
        for row in effective_control_rows(programs)
        if row["program_control"].pk in {control.pk for control in controls}
    }
    result_counts = _empty_result_counts()
    weighted_result_totals = _empty_result_counts()
    current_maturity = []
    target_maturity = []
    maturity_gaps = []
    overdue_count = 0
    exception_count = 0
    evaluated_count = 0
    origin_evaluated_count = 0
    suspended_count = 0
    control_rows = []
    today = timezone.localdate()
    for control in controls:
        row = rows.get(control.pk)
        weight = control.control.weight
        if control.baseline_id != control.baseline.program.current_baseline_id:
            result = "RETIRED"
        elif row and row["exception"]:
            result = "EXCEPTION"
            exception_count += 1
            if row.get("latest_assessment") or row["assessment"]:
                # Assessed where the control originates, but the local exception suspends its
                # effective result here: the two facts are reported apart, not as "untested".
                origin_evaluated_count += 1
                suspended_count += 1
        elif row and row["assessment"]:
            assessment = row["assessment"]
            result = assessment.result
            evaluated_count += 1
            origin_evaluated_count += 1
            if assessment.actual_maturity is not None:
                current_maturity.append(assessment.actual_maturity)
            if row["target_maturity"] is not None:
                target_maturity.append(row["target_maturity"])
            if row["target_maturity"] is not None and assessment.actual_maturity is not None:
                maturity_gaps.append(max(row["target_maturity"] - assessment.actual_maturity, 0))
        else:
            result = "UNTESTED"
        result_counts[result] += 1
        weighted_result_totals[result] += weight
        control_rows.append(
            {
                "id": str(control.pk),
                "code": control.control.code,
                "title": control.control.title,
                "program": control.baseline.program.name,
                "weight": weight,
                "result": result,
            }
        )
        # The row reads a unit's CENTRAL control cycle from the parent program it adopted.
        if row["retest_due"] if row else (control.next_due and control.next_due < today):
            overdue_count += 1

    return {
        "exposure": risk_exposure_posture(risk),
        "control_count": len(controls),
        "evaluated_count": evaluated_count,
        "origin_evaluated_count": origin_evaluated_count,
        "suspended_count": suspended_count,
        "result_counts": result_counts,
        "weighted_result_totals": weighted_result_totals,
        "untested_count": result_counts["UNTESTED"],
        "overdue_count": overdue_count,
        "exception_count": exception_count,
        "retired_count": result_counts["RETIRED"],
        "maturity": {
            "current": sum(current_maturity) / len(current_maturity) if current_maturity else None,
            "target": sum(target_maturity) / len(target_maturity) if target_maturity else None,
            "gap": sum(maturity_gaps) / len(maturity_gaps) if maturity_gaps else None,
        },
        "finding_count": finding_count,
        "controls": control_rows,
    }


def eligible_risk_owners(unit_id=None, *, any_unit=False):
    """Active users who can update risks in the unit, as validate_risk_owner requires."""
    read_scope = update_scope = Q() if any_unit else Q(unit__isnull=True)
    if unit_id and not any_unit:
        # Read held at an ancestor reaches the unit; update needs a grant at the unit itself.
        read_scope |= Q(unit_id__in=[unit_id, *unit_tree().ancestor_ids(unit_id)])
        update_scope |= Q(unit_id=unit_id)

    def holders(action, scope):
        return (
            RoleAssignment.objects.filter(
                scope,
                role__active=True,
                role__capabilities__code__in=action_capability_candidates(
                    CapabilityCode.GOVERNANCE_MANAGE, action
                ),
            )
            .exclude(role_id=Role.ADMIN)
            .values("user_id")
        )

    return (
        get_user_model()
        .objects.filter(is_active=True, pk__in=holders("update", update_scope))
        .filter(pk__in=holders("read", read_scope))
        .order_by("first_name", "last_name", "username")
    )


def validate_risk_owner(owner, unit_id):
    if owner and (
        not owner.is_active
        or not has_action_capability(
            owner,
            CapabilityCode.GOVERNANCE_MANAGE,
            "update",
            unit_id=str(unit_id or ""),
        )
    ):
        raise ValidationError(
            {"owner": gettext("The risk owner must be active and able to update risks in this unit.")}
        )


def risk_review_context(risk, user=None):
    """Reuse effective approved results; never execute tests or infer residual risk.

    ``pending`` and ``signature`` read every linked result whoever asks, so the owner's
    reassessment and the scheduler compare the same set. With a ``user``, ``rows`` and
    ``sources`` disclose only what that user may read; without one, ``sources`` is the full set
    recorded in the risk history and ``rows`` is empty.
    """
    import hashlib
    import json

    from compliance.permissions import scoped_assessments, scoped_programs

    findings = list(ComplianceFinding.objects.filter(risks=risk).prefetch_related("related_controls"))
    linked = Q(risk_links__risk=risk) | Q(assessments__risks=risk) | Q(assessments__findings__in=findings)
    for finding in findings:
        linked |= Q(baseline__program_id=finding.program_id, control__in=finding.related_controls.all())
    targets = set(ProgramControl.objects.filter(linked).values_list("baseline__program_id", "control__code"))
    programs = ComplianceProgram.objects.filter(pk__in={program for program, code in targets})

    def _row_assessment(row):
        return row.get("latest_assessment") or row["assessment"]

    found = []
    for row in effective_control_rows(programs) if targets else []:
        control = row["program_control"]
        assessment = _row_assessment(row)
        if (
            (control.baseline.program_id, control.control.code) in targets
            and assessment
            and assessment.approved_at
        ):
            found.append(row)

    def source(row):
        assessment = _row_assessment(row)
        return {
            "control_id": str(row["program_control"].pk),
            "assessment_id": str(assessment.pk),
            "result": assessment.result,
            "approved_at": assessment.approved_at.isoformat(),
            "exception": bool(row["exception"]),
        }

    found.sort(key=lambda row: str(row["program_control"].pk))
    sources = [source(row) for row in found]
    pending = bool(sources) and sources != recorded_review_sources(risk)
    signature = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:20]
    readable = []
    if user is not None and found:
        allowed = set(
            scoped_assessments(user)
            .filter(pk__in=[_row_assessment(row).pk for row in found])
            .values_list("pk", flat=True)
        )
        readable_programs = set(
            scoped_programs(user).filter(pk__in=programs.values("pk")).values_list("pk", flat=True)
        )
        readable = [
            row
            for row in found
            if _row_assessment(row).pk in allowed
            and row["program_control"].baseline.program_id in readable_programs
        ]
    return {
        "rows": [
            {
                "control": row["program_control"],
                "assessment": _row_assessment(row),
                "suspended": bool(row["exception"]),
            }
            for row in readable
        ],
        "sources": sources if user is None else [source(row) for row in readable],
        "pending": pending,
        "signature": signature,
    }


def recorded_review_sources(risk, previous=None):
    """The control results the owner last considered in a recorded assessment."""
    previous = previous or risk.assessments.first()
    return previous.reporting_snapshot.get("control_review_sources", []) if previous else []
