"""Explicit policies and service outcomes, shared by HTTP and management views."""

import hashlib
import json
import statistics
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext_lazy

from core.models import BackgroundJob, CapabilityCode
from core.permissions import has_action_capability, scope_queryset
from core.review import (
    notify,
    overdue_milestone,
    record_transition,
    request_subject,
    reviewer_queryset,
    settle_requests,
)
from governance.service_management_models import (
    CapacityMetric,
    CapacityObservation,
    ChangeAuthorization,
    ChangePolicy,
    ChangeReview,
    CollectedExecutionEvidence,
    ConfigurationObservation,
    ExecutionEvidenceCollection,
    ProcessCapabilityAssessment,
    ProcessPractice,
    ServiceAgreement,
    ServiceBenefit,
    ServiceImprovement,
    ServiceObservation,
)
from integrations.operational_models import OperationalRecord, OperationalRule
from work.project_services import lock_graph

CAPABILITIES = {
    OperationalRecord: CapabilityCode.SERVICES_MANAGE,
    OperationalRule: CapabilityCode.SERVICES_MANAGE,
    ConfigurationObservation: CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
    ExecutionEvidenceCollection: CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
    ProcessPractice: CapabilityCode.PROCESSES_MANAGE,
    ProcessCapabilityAssessment: CapabilityCode.PROCESSES_MANAGE,
    ServiceBenefit: CapabilityCode.SERVICES_MANAGE,
    ChangePolicy: CapabilityCode.CHANGES_MANAGE,
    ChangeReview: CapabilityCode.CHANGES_MANAGE,
    ServiceAgreement: CapabilityCode.SERVICES_MANAGE,
    ServiceObservation: CapabilityCode.INDICATORS_MANAGE,
    CapacityMetric: CapabilityCode.SERVICES_MANAGE,
    CapacityObservation: CapabilityCode.INDICATORS_MANAGE,
    ServiceImprovement: CapabilityCode.GOVERNANCE_MANAGE,
}


def require(actor, record, action):
    capability = CAPABILITIES[type(record)]
    if isinstance(record, (ChangePolicy, ChangeReview)) and action in {"approve", "review"}:
        capability = CapabilityCode.CHANGES_REVIEW
    elif isinstance(record, ServiceAgreement) and action == "approve":
        capability = CapabilityCode.GOVERNANCE_MANAGE
    if (
        not actor
        or not actor.is_active
        or not has_action_capability(actor, capability, action, unit_id=str(record.unit_id))
    ):
        raise PermissionDenied(_("You do not have permission for this action in this unit."))


# Approvers and follow-up owners read records they act on without managing them.
EXTRA_READERS = {
    ChangePolicy: (CapabilityCode.CHANGES_REVIEW,),
    ChangeReview: (CapabilityCode.CHANGES_REVIEW,),
    ServiceAgreement: (CapabilityCode.GOVERNANCE_MANAGE,),
    ServiceImprovement: (CapabilityCode.SERVICES_MANAGE,),
    CapacityMetric: (CapabilityCode.INDICATORS_MANAGE,),
    CapacityObservation: (CapabilityCode.SERVICES_MANAGE,),
}


def _readers(model):
    return (CAPABILITIES[model], *EXTRA_READERS.get(model, ()))


def can_read(actor, model):
    return any(has_action_capability(actor, role, "read") for role in _readers(model))


def visible(actor, model):
    return scope_queryset(model.objects.all(), actor, roles=_readers(model))


def visible_or_owned(actor, model):
    """Readable records, plus the improvements the actor owns (an exercise lead or recorder may own one)."""
    rows = visible(actor, model)
    if model is ServiceImprovement and actor and actor.is_authenticated:
        rows = model.objects.filter(Q(pk__in=rows.values("pk")) | Q(owner=actor))
    return rows


def next_actors(record, capability, action, *exclude_ids):
    """Who may take the next step on the record in its unit (technical accounts included, for tasks)."""
    from work.permissions import eligible_users

    # ponytail: mirrors the task candidates' has_action_capability check (grant at the unit or global;
    # unit-less records need a global grant) except that eligible_users never counts the
    # configuration-only Administrator role, which holds no approve/review capability anyway.

    units = {record.unit_id} if record.unit_id else set()
    return eligible_users(units, capability=capability, action=action, people_only=False).exclude(
        pk__in=[pk for pk in exclude_ids if pk]
    )


def _detail_link(kind, record):
    return reverse("management:service-management-detail", kwargs={"kind": kind, "pk": record.pk})


def hand_off(record, actors, *, key, title, message, link, actor=None, also=()):
    """Notify the people who take the next step and sync their tasks, and those of ``also``."""
    from core.people import people
    from work.reconciliation import reconcile_after_commit

    for person in people(actors):
        notify(
            person,
            key=f"{key}:{person.pk}",
            actor=actor,
            title=title,
            message=message,
            link=link,
            about=record,
        )
    reconcile_after_commit({*actors.values_list("pk", flat=True), *also})


def agreement_submitter_ids(record):
    """Everyone who ever asked to approve the agreement (request_agreement_approval records it) or
    edited it: none of them approves the targets they wrote.

    A resubmission by someone else does not clear an earlier submitter to approve it.
    """
    from core.models import AuditEvent

    return set(
        AuditEvent.objects.filter(
            object_type=record._meta.label_lower,
            object_id=str(record.pk),
            action__in=("WORKFLOW_REQUEST_APPROVAL", "UPDATE"),
        )
        .exclude(actor=None)
        .values_list("actor_id", flat=True)
    )


def request_agreement_approval(*, actor, record):
    """A new agreement revision reaches the independent approvers of its unit."""
    # The task candidates read who submitted the revision from this event.
    record_transition(record, actor, "REQUEST_APPROVAL")
    hand_off(
        record,
        # Neither the owner nor whoever submitted the revision approves it.
        next_actors(
            record,
            CapabilityCode.GOVERNANCE_MANAGE,
            "approve",
            record.owner_id,
            *agreement_submitter_ids(record),
        ),
        key=f"service-agreement-approval:{record.pk}",
        title=format_lazy(gettext_lazy("Approve service agreement: {value0}"), value0=record.title),
        message=record.service.name,
        link=_detail_link("agreements", record),
        actor=actor,
        also=[record.owner_id],
    )


def _verifiers(record):
    return next_actors(record, CapabilityCode.GOVERNANCE_MANAGE, "review", record.owner_id)


def open_improvement(*, source_key, defaults, actor=None):
    """Open an improvement once per source and hand it to its owner."""
    item, created = ServiceImprovement.objects.get_or_create(source_key=source_key, defaults=defaults)
    if created:
        announce_improvement(item, actor=actor)
    return item, created


def announce_improvement(item, *, actor=None):
    hand_off(
        item,
        type(item.owner).objects.filter(pk=item.owner_id),
        key=f"service-improvement-owner:{item.pk}",
        title=format_lazy(gettext_lazy("Improvement to treat: {value0}"), value0=item.title),
        message=item.expected_result,
        link=_detail_link("improvements", item),
        actor=actor,
    )


def _require_owner(actor, record):
    if not actor or not actor.is_active or actor.pk != record.owner_id:
        raise PermissionDenied(_("Only the improvement owner records its treatment."))
    if record.effective is True:
        raise ValidationError(_("This improvement is already verified."))


@transaction.atomic
def start_treatment(*, actor, record):
    lock_graph()
    record = ServiceImprovement.objects.select_for_update().get(pk=record.pk)
    _require_owner(actor, record)
    if record.started_at:
        raise ValidationError(_("The treatment has already started."))
    record.started_at = timezone.now()
    record.save()
    record_transition(record, actor, "START_TREATMENT")
    from work.reconciliation import reconcile_after_commit

    reconcile_after_commit({record.owner_id})
    return record


@transaction.atomic
def record_improvement_action(*, actor, record, notes):
    lock_graph()
    record = ServiceImprovement.objects.select_for_update().get(pk=record.pk)
    _require_owner(actor, record)
    if not notes.strip():
        raise ValidationError(_("Describe the action taken."))
    if record.awaiting_verification:
        raise ValidationError(_("The recorded action is already awaiting verification."))
    now = timezone.now()
    record.started_at = record.started_at or now
    record.action_taken, record.action_recorded_at = notes.strip(), now
    record.save()
    record_transition(record, actor, "RECORD_ACTION", metadata={"notes": notes.strip()})
    hand_off(
        record,
        _verifiers(record),
        key=f"service-improvement-verify:{record.pk}:{now.isoformat()}",
        title=format_lazy(gettext_lazy("Verify the improvement: {value0}"), value0=record.title),
        message=record.action_taken,
        link=_detail_link("improvements", record),
        actor=actor,
        also=[record.owner_id],
    )
    return record


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def change_context(change):
    from governance.models import TopologyNode, TopologyReachability
    from governance.services.oversight import CRITICALITY_SCORE

    targets = list(change.target_nodes.select_related("service", "process"))
    ancestors = TopologyReachability.objects.filter(descendant__in=targets).values("ancestor_id")
    impacted = TopologyNode.objects.filter(
        Q(pk__in=ancestors) | Q(pk__in=[n.pk for n in targets])
    ).select_related("service", "process")
    from governance.services.releases import stage_versions

    stages = [
        {
            "id": str(stage.pk),
            "target": str(stage.target_id),
            "environment": stage.target.environment,
            "audience": stage.target.audience,
            "executor": str(stage.executor_id),
            "endpoint": stage.executor.endpoint,
            "start": stage.planned_start.isoformat(),
            "end": stage.planned_end.isoformat(),
            "required": stage.required,
            "activation_required": stage.activation_required,
            "versions": sorted((str(v.pk), v.sha256) for v in stage_versions(stage)),
        }
        for stage in change.release_stages.select_related("target", "executor").order_by("pk")
    ]
    return {
        "stages": stages,
        "class": change.operational_class,
        "policy": str(change.policy_id or ""),
        "owner": change.owner_id,
        "requester": change.requester_id,
        "start": change.planned_start.isoformat(),
        "end": change.planned_end.isoformat(),
        "likelihood": change.likelihood,
        "impact": change.impact_score,
        "targets": sorted(str(node.pk) for node in targets),
        "criticality": sorted(
            (str(n.pk), CRITICALITY_SCORE.get((n.service or n.process).criticality, 1))
            for n in targets
            if n.service_id or n.process_id
        ),
        "dependencies": sorted(
            (str(n.pk), (n.service or n.process).criticality if n.service_id or n.process_id else "")
            for n in impacted
        ),
        "preconditions": change.precondition_evidence,
        "tests": change.test_evidence,
        "emergency": change.emergency_reason,
        "review_due": str(change.review_due or ""),
    }


def policy_blockers(change, *, authorization=False):
    errors = []
    policy = change.policy
    now = timezone.now()
    if not policy or not policy.approved_at or policy.revoked_at:
        return [_("Select an approved, active change policy.")]
    if policy.unit_id != change.unit_id:
        return [_("The policy belongs to another unit.")]
    if not policy.valid_from <= now < policy.valid_until or policy.review_due < timezone.localdate():
        errors.append(_("The change policy has expired or requires review."))
    if change.planned_start < policy.valid_from or change.planned_end > policy.valid_until:
        errors.append(_("The change window is outside policy validity."))
    try:
        require(policy.approved_by, policy, "approve")
    except PermissionDenied:
        errors.append(_("The policy authority no longer has permission."))
    if policy.approved_by_id in {change.owner_id, change.requester_id, change.assessed_by_id}:
        errors.append(_("The policy authority must be independent of this change."))
    if not change.precondition_evidence.strip() or not change.test_evidence.strip():
        errors.append(_("Record evidence of preconditions and successful tests."))
    targets = set(change.target_nodes.values_list("pk", flat=True))
    if not targets or not targets <= set(policy.allowed_nodes.values_list("pk", flat=True)):
        errors.append(_("The change exceeds the authorized scope."))
    if change.risk_score is None or change.risk_score > policy.max_risk_score:
        errors.append(_("The assessed risk exceeds the policy limit."))
    if (change.planned_end - change.planned_start).total_seconds() > policy.max_duration_minutes * 60:
        errors.append(_("The change window exceeds the policy duration limit."))
    from governance.services.oversight import _overlapping_changes

    conflicts = _overlapping_changes(
        change,
        {str(item.get("id")) for item in change.impact_snapshot.get("services", [])},
        {str(item.get("id")) for item in change.impact_snapshot.get("processes", [])},
        {str(pk) for pk in targets},
        policy.approved_by,
    )
    if conflicts:
        errors.append(_("Resolve conflicting changes before automatic authorization."))
    if authorization:
        uses = policy.authorizations.exclude(change=change).values("change_id").distinct().count()
        if uses >= policy.max_uses:
            errors.append(_("The policy usage limit has been reached."))
    return errors


@transaction.atomic
def approve_record(*, actor, record):
    record = type(record).objects.select_for_update().get(pk=record.pk)
    require(actor, record, "approve")
    # Already approved first: the approval's own save records its approver as an editor.
    if record.approved_at:
        raise ValidationError(_("This revision is already approved."))
    if record.owner_id == actor.pk or (
        isinstance(record, ServiceAgreement) and actor.pk in agreement_submitter_ids(record)
    ):
        raise ValidationError(_("Approval requires an independent authority."))
    record.full_clean()
    if isinstance(record, ChangePolicy):
        nodes = list(record.allowed_nodes.all())
        if not nodes or any(str(node.unit_id or "") != str(record.unit_id) for node in nodes):
            raise ValidationError(_("Select an explicit scope belonging to the policy unit."))
        if record.valid_until <= timezone.now() or record.review_due < timezone.localdate():
            raise ValidationError(_("Approve a policy with current validity and review date."))
    record.approved_by, record.approved_at = actor, timezone.now()
    record.save()
    record_transition(record, actor, "APPROVE")
    if isinstance(record, ServiceAgreement):
        from work.reconciliation import reconcile_after_commit

        # Close the approval task of every approver who had it.
        approvers = next_actors(record, CapabilityCode.GOVERNANCE_MANAGE, "approve")
        reconcile_after_commit({record.owner_id, *approvers.values_list("pk", flat=True)})
    return record


@transaction.atomic
def revoke_policy(*, actor, record, notes):
    from governance.services.releases import lock_releases

    lock_releases()
    record = ChangePolicy.objects.select_for_update().get(pk=record.pk)
    require(actor, record, "approve")
    if record.revoked_at:
        raise ValidationError(_("This policy is already revoked."))
    if not notes.strip() or not record.approved_at:
        raise ValidationError(_("Revocation requires an approved policy and a reason."))
    record.revoked_at = timezone.now()
    record.save()
    record_transition(record, actor, "REVOKE", metadata={"notes": notes})
    return record


def capture_authorization(change, actor, *, automatic=False):
    if change.policy_id:
        ChangePolicy.objects.select_for_update().get(pk=change.policy_id)
    if change.policy_id and (
        not change.policy.approved_at
        or change.policy.revoked_at
        or not change.policy.valid_from <= timezone.now() < change.policy.valid_until
    ):
        raise ValidationError(_("Select an approved, active change policy."))
    if change.operational_class == "EMERGENCY":
        if (
            not change.emergency_reason.strip()
            or not change.review_due
            or change.review_due < timezone.localdate()
        ):
            raise ValidationError(_("Emergency changes require a reason and a post-change review deadline."))
    if change.operational_class == "STANDARD":
        errors = policy_blockers(change, authorization=True)
        if errors:
            raise ValidationError(errors)
    context = change_context(change)
    change.authorization_snapshot = {
        "context": context,
        "digest": digest(context),
        "authority": actor.pk,
        "policy_revision": change.policy.revision if change.policy_id else None,
        "automatic": automatic,
        "at": timezone.now().isoformat(),
    }
    change.save(update_fields=["authorization_snapshot", "updated_at"])
    ChangeAuthorization.objects.create(
        change=change, policy=change.policy, authority=actor, snapshot=change.authorization_snapshot
    )


@transaction.atomic
def authorize_standard(*, actor, change):
    from governance.models import ChangeAssessment
    from governance.services.oversight import assess_change
    from governance.services.releases import lock_releases

    lock_releases()
    change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
    if change.operational_class != "STANDARD" or not change.policy_id:
        raise ValidationError(_("Select a standard change and its policy."))
    policy = ChangePolicy.objects.select_for_update().get(pk=change.policy_id)
    if not policy.approved_by_id:
        raise ValidationError(_("The policy has not been approved."))
    change = assess_change(change, actor, policy.approved_by)
    errors = policy_blockers(change, authorization=True)
    if errors:
        raise ValidationError(errors)
    if policy.mode == "OBSERVE":
        record_transition(
            change, actor, "POLICY_OBSERVATION", metadata={"policy": str(policy.pk), "eligible": True}
        )
        return change
    capture_authorization(change, policy.approved_by, automatic=True)
    change.status, change.decision_by, change.decision_at = "APPROVED", policy.approved_by, timezone.now()
    change.decision_notes = _("Authorized by the approved standard change policy.")
    change.save()
    record_transition(change, actor, "AUTOMATIC_AUTHORIZATION", metadata=change.authorization_snapshot)
    return change


def _scope(context):
    """The authorized scope: the context without stage windows, which readiness bounds by the change's."""
    return digest(
        {
            **context,
            "stages": [
                {key: value for key, value in stage.items() if key not in {"start", "end"}}
                for stage in context["stages"]
            ],
        }
    )


_STAGE_SCOPE = (
    (("target", "environment", "audience"), pgettext_lazy("authorization scope", "environment")),
    (("executor", "endpoint"), pgettext_lazy("authorization scope", "executor")),
    (("versions",), pgettext_lazy("authorization scope", "items")),
    (("required", "activation_required"), gettext_lazy("mandatory/activation flags")),
)


def _joined(parts, separator):
    return format_lazy(separator.join(["{}"] * len(parts)), *parts)


def scope_changes(stored, current, viewer=None):
    """What left the authorized scope (_scope) since ``stored``: stages added or removed, a stage's
    environment, executor, items or flags, or the change's own record (R3-XCUT-02). Lazy texts.

    Any difference it cannot name still reads as one, so the gate stays closed. Stage titles are those
    ``viewer`` may read ("—" for the others); without a viewer, all of them."""
    from core.localization import percent_lazy
    from governance.release_models import ReleaseStage

    if _scope(stored) == _scope(current):
        return []
    current = json.loads(json.dumps(current, default=str))  # tuples read back as the stored lists
    before = {stage["id"]: stage for stage in stored["stages"]}
    after = {stage["id"]: stage for stage in current["stages"]}
    stages = ReleaseStage.objects.all()
    if viewer is not None:
        from governance.release_api import scoped

        stages = scoped(viewer, ReleaseStage)
    titles = {
        str(pk): title for pk, title in stages.filter(pk__in=[*before, *after]).values_list("pk", "title")
    }
    changes = []
    for key in [*after, *(key for key in before if key not in after)]:
        stage = titles.get(key, "—")
        if key not in before:
            changes.append(percent_lazy(gettext_lazy("stage “%(stage)s” added"), stage=stage))
        elif key not in after:
            changes.append(percent_lazy(gettext_lazy("stage “%(stage)s” removed"), stage=stage))
        elif fields := [
            label
            for keys, label in _STAGE_SCOPE
            if any(before[key].get(name) != after[key].get(name) for name in keys)
        ]:
            changes.append(
                percent_lazy(
                    gettext_lazy("stage “%(stage)s”: %(fields)s"), stage=stage, fields=_joined(fields, ", ")
                )
            )
    if {**stored, "stages": None} != {**current, "stages": None}:
        changes.append(gettext_lazy("the change's own window, targets, risk or evidence"))
    return changes or [gettext_lazy("details of the authorized scope")]


def authorization_blockers(change, viewer=None):
    if not change.authorization_snapshot:
        if change.operational_class != "NORMAL" or change.policy_id:
            return [_("The change has no recorded authorization.")]
        if change.decision_by_id and (
            not change.decision_by.is_active
            or not has_action_capability(
                change.decision_by, CapabilityCode.CHANGES_REVIEW, "approve", unit_id=str(change.unit_id)
            )
        ):
            return [_("The change authority no longer has permission.")]
        return []
    errors = []
    stored, current = change.authorization_snapshot.get("context"), change_context(change)
    if stored and (changes := scope_changes(stored, current, viewer)):
        from core.issues import Issue
        from core.localization import percent_lazy

        # Say what moved the scope, so the owner and the decider read the same reasons (R3-XCUT-02).
        errors.append(
            Issue(
                percent_lazy(
                    gettext_lazy(
                        "The scope changed since the approval: %(changes)s. Obtain a new authorization."
                    ),
                    changes=_joined(changes, "; "),
                )
            )
        )
    elif not stored and change.authorization_snapshot.get("digest") != digest(current):
        errors.append(_("The change context changed; obtain a new authorization."))
    if change.operational_class == "STANDARD":
        errors.extend(policy_blockers(change))
    elif change.policy_id and (change.policy.revoked_at or change.policy.valid_until <= timezone.now()):
        errors.append(_("The authorizing policy is no longer valid."))
    if change.decision_by_id and (
        not change.decision_by.is_active
        or not has_action_capability(
            change.decision_by, CapabilityCode.CHANGES_REVIEW, "approve", unit_id=str(change.unit_id)
        )
    ):
        errors.append(_("The change authority no longer has permission."))
    return errors


def ensure_change_review(change):
    if (
        change.operational_class != "EMERGENCY"
        and change.status != "FAILED"
        and not change.release_stages.filter(state__in=["FAILED", "ROLLED_BACK"]).exists()
    ):
        return None
    review_owner = (
        next(
            (
                candidate
                for candidate in (
                    change.owner,
                    change.decision_by,
                    change.assessed_by,
                    change.requester,
                )
                if candidate is not None and candidate.is_active
            ),
            None,
        )
        or reviewer_queryset(roles=[CapabilityCode.CHANGES_MANAGE], unit_id=change.unit_id).first()
        or change.owner
    )
    review, created = ChangeReview.objects.get_or_create(
        change=change,
        defaults={
            "title": change.title,
            "unit": change.unit,
            "owner": review_owner,
            "due_date": change.review_due or timezone.localdate() + timedelta(days=2),
        },
    )
    if created:
        for reviewer in reviewer_queryset(
            roles=[CapabilityCode.CHANGES_REVIEW], unit_id=review.unit_id, exclude_user_ids={review.owner_id}
        ):
            notify(
                reviewer,
                key=f"service-change-review:{review.pk}:{reviewer.pk}",
                title=gettext_lazy("Post-change review pending"),
                message=review.title,
                link=reverse(
                    "management:service-management-detail", kwargs={"kind": "reviews", "pk": review.pk}
                ),
                about=review,
            )
    return review


def consolidate_change(change):
    from governance.models import ChangeAssessment

    lock_graph()
    change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
    stages = change.release_stages.filter(required=True)
    if (
        change.status == "APPROVED"
        and stages.exists()
        and not stages.exclude(state__in=["ACCEPTED", "FAILED", "ROLLED_BACK"]).exists()
    ):
        change.status = (
            "FAILED" if stages.filter(state__in=["FAILED", "ROLLED_BACK"]).exists() else "IMPLEMENTED"
        )
        change.save(update_fields=["status", "updated_at"])
        record_transition(change, None, "CONSOLIDATE", metadata={"outcome": change.status})
    ensure_change_review(change)


@transaction.atomic
def verify_record(*, actor, record, notes, effective=True):
    record = type(record).objects.select_for_update().get(pk=record.pk)
    require(actor, record, "review")
    if actor.pk == record.owner_id or not notes.strip():
        raise ValidationError(_("Verification requires an independent reviewer and evidence."))
    if isinstance(record, ChangeReview):
        if record.verified_at:
            raise ValidationError(_("This review is already complete."))
        if record.change.status not in {"IMPLEMENTED", "FAILED", "CANCELLED"}:
            raise ValidationError(_("Complete the change before its post-change review."))
        record.evidence = notes.strip()
    else:
        if not record.awaiting_verification:
            raise ValidationError(
                _("The owner records the action taken before its effectiveness is verified.")
            )
        record.verification, record.effective = notes.strip(), effective
    record.verified_by, record.verified_at = actor, timezone.now()
    record.save()
    settle_requests(request_subject(record))
    record_transition(record, actor, "VERIFY", metadata={"effective": effective, "evidence": notes})
    if isinstance(record, ServiceImprovement):
        # Not effective: the improvement returns to its owner for another action.
        owner = type(record.owner).objects.filter(pk=record.owner_id)
        hand_off(
            record,
            owner.none() if effective else owner,
            key=f"service-improvement-returned:{record.pk}:{record.verified_at.isoformat()}",
            title=format_lazy(gettext_lazy("Further improvement required: {value0}"), value0=record.title),
            message=record.verification,
            link=_detail_link("improvements", record),
            actor=actor,
            also=[record.owner_id, *_verifiers(record).values_list("pk", flat=True)],
        )
    return record


def _observation_measurement_values(observations):
    """Weight comparable, disjoint intervals by duration, retaining their evidence."""
    ordered = sorted(observations, key=lambda item: item.period_start)
    durations = [(item.period_end - item.period_start) // timedelta(microseconds=1) for item in ordered]
    actual = sum(
        item.availability * duration for item, duration in zip(ordered, durations, strict=False)
    ) / sum(durations)
    if len(ordered) == 1:
        source = f"{ordered[0].source}:{ordered[0].external_id}"[:180]
        notes = ordered[0].evidence
    else:
        source = f"service-agreement:{ordered[0].agreement_id}"
        notes = "\n\n".join(
            f"{item.source}:{item.external_id} [{item.period_start.astimezone(UTC).isoformat()} / "
            f"{item.period_end.astimezone(UTC).isoformat()}]\n{item.method}\n{item.evidence}"
            for item in ordered
        )
    return actual.quantize(Decimal("0.0001")), source, notes


def _project_observation(record, actor):
    from governance.models import IndicatorMeasurement, PerformanceIndicator

    # Different agreement revisions may share the same indicator and date period.
    PerformanceIndicator.objects.select_for_update().get(pk=record.agreement.indicator_id)
    period = {
        "indicator_id": record.agreement.indicator_id,
        "period_start": timezone.localdate(record.period_start),
        # Observation windows are half-open: [d1, d2) is the measurement of the days before d2.
        "period_end": timezone.localdate(record.period_end - timedelta(microseconds=1)),
    }
    measurement = (
        IndicatorMeasurement.objects.select_for_update().filter(**period).exclude(state="CANCELLED").first()
    )
    observations = []
    if measurement:
        observations = list(measurement.service_observations.all())
        if (
            measurement.state != "DRAFT"
            or measurement.source_monitoring_period_id
            or not observations
            or any(
                item.agreement_id != record.agreement_id
                or item.source != record.source
                or item.method != record.method
                or (item.period_start < record.period_end and record.period_start < item.period_end)
                for item in observations
            )
            or _observation_measurement_values(observations)
            != (measurement.actual_value, measurement.source_reference, measurement.notes)
        ):
            # Keep the source event for reconciliation, without changing reviewed or manual evidence.
            return
    else:
        if (
            IndicatorMeasurement.objects.select_for_update()
            .filter(
                indicator_id=period["indicator_id"],
                period_start__lte=period["period_end"],
                period_end__gte=period["period_start"],
            )
            .exclude(state="CANCELLED")
            .exists()
        ):
            # Keep the source event for reconciliation instead of failing on an overlapping period.
            return
        measurement = IndicatorMeasurement(**period, measured_by=actor)
    measurement.actual_value, measurement.source_reference, measurement.notes = (
        _observation_measurement_values([*observations, record])
    )
    measurement.full_clean()
    measurement.save()
    record.measurement = measurement
    record.save(update_fields=["measurement", "updated_at"])


@transaction.atomic
def ingest_observation(*, actor, values):
    lock_graph()
    agreement = ServiceAgreement.objects.select_for_update().get(pk=values["agreement"].pk)
    record = ServiceObservation(**values)
    require(actor, record, "create")
    if not agreement.approved_at:
        raise ValidationError(_("Measurements require an approved agreement."))
    if (
        timezone.localdate(record.period_start) < agreement.valid_from
        or timezone.localdate(record.period_end - timedelta(microseconds=1)) > agreement.valid_until
    ):
        raise ValidationError(_("The measurement period is outside the agreement validity."))
    record.digest = digest({k: getattr(v, "pk", v) for k, v in values.items()})
    prior = ServiceObservation.objects.filter(
        unit=record.unit, source=record.source, external_id=record.external_id
    ).first()
    if prior:
        if prior.digest != record.digest:
            raise ValidationError(_("This source event was already received with different content."))
        return prior
    record.save()
    if record.quality == "COMPLETE":
        _project_observation(record, actor)
    breach = (
        (record.availability is not None and record.availability < agreement.availability_target)
        or (record.response_minutes is not None and record.response_minutes > agreement.response_minutes)
        or (
            record.resolution_minutes is not None and record.resolution_minutes > agreement.resolution_minutes
        )
    )
    if breach:
        improvement_owner = agreement.owner if agreement.owner.is_active else record.owner
        open_improvement(
            source_key=f"observation:{record.pk}",
            actor=actor,
            defaults={
                "title": _("Investigate service level breach: {value0}").format(value0=agreement.service)[
                    :220
                ],
                "unit": record.unit,
                "owner": improvement_owner,
                "service": agreement.service,
                "observation": record,
                "due_date": timezone.localdate() + timedelta(days=7),
                "expected_result": _("Restore the agreed service level and verify effectiveness."),
            },
        )
    record_transition(
        record,
        actor,
        "RECEIVE",
        metadata={
            "source": record.source,
            "digest": record.digest,
            "measurement_pending": record.measurement_pending,
        },
    )
    return record


def forecast_capacity(metric):
    """Date the warning threshold is reached on the recent trend, or None without a rising trend."""
    latest = metric.observations.order_by("-measured_at").values_list("measured_at", flat=True).first()
    if not latest:
        return None
    points = list(
        metric.observations.filter(
            measured_at__gte=latest - timedelta(days=metric.forecast_days)
        ).values_list("measured_at", "value")
    )
    if len(points) < 3:
        return None
    # ponytail: straight-line trend; model seasonality when real series show it.
    try:
        slope, intercept = statistics.linear_regression(
            [moment.timestamp() / 86400 for moment, _value in points],
            [float(value) for _moment, value in points],
        )
    except statistics.StatisticsError:
        return None
    # A flat series leaves floating-point noise (about 1e-27) instead of a zero slope.
    if slope <= 1e-9:
        return None
    threshold = float(metric.capacity * metric.warning_percent / 100)
    try:
        return datetime.fromtimestamp((threshold - intercept) / slope * 86400, tz=latest.tzinfo)
    except (OverflowError, OSError, ValueError):
        return None  # projected beyond the representable dates: no foreseeable crossing


@transaction.atomic
def ingest_capacity(*, actor, values):
    lock_graph()
    metric = CapacityMetric.objects.select_for_update().get(pk=values["metric"].pk)
    record = CapacityObservation(**values)
    require(actor, record, "create")
    record.digest = digest({k: getattr(v, "pk", v) for k, v in values.items()})
    prior = CapacityObservation.objects.filter(
        unit=record.unit, source=record.source, external_id=record.external_id
    ).first()
    if prior:
        if prior.digest != record.digest:
            raise ValidationError(_("This source event was already received with different content."))
        return prior
    record.capacity = metric.capacity
    try:
        utilization = (record.value / metric.capacity * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (ArithmeticError, InvalidOperation) as exc:
        raise ValidationError(
            {"value": _("The observed value exceeds the representable utilization range.")}
        ) from exc
    if utilization > Decimal("9999999.99"):
        raise ValidationError({"value": _("The observed value exceeds the representable utilization range.")})
    record.utilization = utilization
    record.save()
    if record.utilization >= metric.critical_percent:
        title, priority = _("Capacity at critical level"), "HIGH"
    elif record.utilization >= metric.warning_percent:
        title, priority = _("Capacity above the warning threshold"), "NORMAL"
    else:
        reached = forecast_capacity(metric)
        if reached and reached <= record.measured_at + timedelta(days=metric.forecast_days):
            title, priority = _("Capacity forecast to exceed the warning threshold"), "NORMAL"
        else:
            title = None
    if title:
        open_item = (
            ServiceImprovement.objects.filter(capacity_observation__metric=metric)
            .exclude(effective=True)
            .first()
        )
        if not open_item:
            improvement_owner = metric.owner if metric.owner.is_active else record.owner
            open_improvement(
                source_key=f"capacity:{record.pk}",
                actor=actor,
                defaults={
                    "title": title,
                    "unit": record.unit,
                    "owner": improvement_owner,
                    "service": metric.service,
                    "capacity_observation": record,
                    "priority": priority,
                    "due_date": timezone.localdate() + timedelta(days=7),
                    "expected_result": _("Restore capacity headroom and verify effectiveness."),
                },
            )
        elif priority == "HIGH" and open_item.priority != "HIGH":
            open_item.priority = "HIGH"
            open_item.save()
    record_transition(record, actor, "RECEIVE", metadata={"source": record.source, "digest": record.digest})
    return record


def schedule_reviews():
    today = timezone.localdate()
    for model, field, kind, title_template in (
        (ChangePolicy, "review_due", "policies", gettext_lazy("Change policy review overdue: {value0}")),
        (ChangeReview, "due_date", "reviews", gettext_lazy("Post-change review overdue: {value0}")),
        (
            ServiceImprovement,
            "due_date",
            "improvements",
            gettext_lazy("Improvement action overdue: {value0}"),
        ),
    ):
        records = model.objects.filter(**{f"{field}__lte": today})
        if model is ChangePolicy:
            records = records.filter(approved_at__isnull=False, revoked_at__isnull=True)
        elif model is ServiceImprovement:
            records = records.exclude(effective=True)
        else:
            records = records.filter(verified_at__isnull=True)
        for record in records:
            milestone = overdue_milestone((today - getattr(record, field)).days)
            if milestone is None:
                continue
            notify(
                record.owner,
                key=(
                    f"service-review:{record._meta.model_name}:{record.pk}:overdue:"
                    f"{getattr(record, field)}:{milestone}:{record.owner_id}"
                ),
                title=format_lazy(title_template, value0=record.title),
                message=record.title,
                link=reverse("management:service-management-detail", kwargs={"kind": kind, "pk": record.pk}),
            )
    for practice in ProcessPractice.objects.all():
        assessed_on = (
            practice.assessments.order_by("-assessed_on").values_list("assessed_on", flat=True).first()
        )
        due = (assessed_on or timezone.localdate(practice.created_at)) + timedelta(
            days=practice.review_interval_days
        )
        if due <= today:
            notify(
                practice.owner,
                key=f"process-practice-review:{practice.pk}:{due}",
                title=gettext_lazy("Service governance review due"),
                message=practice.title,
                link=reverse(
                    "management:service-management-detail", kwargs={"kind": "practices", "pk": practice.pk}
                ),
            )
    return {"date": str(today)}


@transaction.atomic
def create_improvement_task(*, actor, record):
    from work.services import create_task

    lock_graph()
    record = ServiceImprovement.objects.select_for_update().get(pk=record.pk)
    require(actor, record, "update")
    if record.effective is True:
        raise ValidationError(_("This improvement is already verified."))
    if not record.task_id:
        record.task = create_task(
            actor=actor,
            title=record.title,
            assignee=record.owner,
            project=record.project,
            unit=record.unit,
            description=record.expected_result,
            priority=record.priority,
            due_date=record.due_date,
        )
        record.save()
        record_transition(record, actor, "CREATE_TASK", metadata={"task": str(record.task_id)})
    return record


@transaction.atomic
def observe_configuration(*, actor, values):
    from governance.release_models import DeploymentState
    from governance.services.releases import lock_releases

    lock_releases()
    record = ConfigurationObservation(**values)
    require(actor, record, "create")
    previous = ConfigurationObservation.objects.filter(
        unit=record.unit, source=record.source, external_id=record.external_id
    ).first()
    if previous:
        if any(getattr(previous, name) != value for name, value in values.items()):
            raise ValidationError(_("This source event was already received with different content."))
        return previous
    record.deployment = DeploymentState.objects.select_for_update().get(pk=record.deployment_id)
    record.expected_version_id = record.deployment.installed_id
    record.drift = record.observed_version_id != record.expected_version_id
    record.save()
    if record.drift:
        open_improvement(
            source_key=f"configuration:{record.pk}",
            actor=actor,
            defaults={
                "title": _("Reconcile observed configuration"),
                "owner": record.owner,
                "unit": record.unit,
                "expected_result": record.evidence,
                "due_date": timezone.localdate() + timedelta(days=2),
            },
        )
    record_transition(record, actor, "OBSERVE_CONFIGURATION", metadata={"drift": record.drift})
    return record


def queue_execution_evidence(operation):
    for collection in ExecutionEvidenceCollection.objects.filter(stage=operation.stage, enabled=True):
        BackgroundJob.enqueue(
            "service_management.collect_evidence",
            {"collection_id": str(collection.pk), "execution_id": str(operation.pk)},
            unique_key=f"execution-evidence:{collection.pk}:{operation.pk}",
        )
    if operation.action == "DEPLOY" and operation.state == "FAILED" and operation.stage.change_id:
        policy = operation.stage.change.policy
        if policy and policy.automatic_rollback:
            BackgroundJob.enqueue(
                "service_management.rollback",
                {"execution_id": str(operation.pk)},
                unique_key=f"policy-rollback:{operation.pk}",
            )


@transaction.atomic
def collect_execution_evidence(collection_id, execution_id):
    from compliance.services.evidence import create_evidence
    from governance.services.releases import require as require_release
    from integrations.release_models import ReleaseExecution

    collection = ExecutionEvidenceCollection.objects.select_for_update().get(pk=collection_id, enabled=True)
    operation = ReleaseExecution.objects.get(pk=execution_id, stage=collection.stage)
    previous = CollectedExecutionEvidence.objects.filter(collection=collection, execution=operation).first()
    if previous:
        return {"evidence_id": str(previous.evidence_id)}
    require_release(collection.owner, "governance.release_execution.manage", "read", collection.unit_id)
    if operation.state not in {"SUCCEEDED", "FAILED"} or not operation.result:
        raise ValidationError(_("Evidence collection requires a confirmed execution result."))
    assessment = collection.test_execution.assessment
    evidence_context = {
        "execution": str(operation.pk),
        "action": operation.action,
        "destination": operation.payload.get("destination"),
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item.get("version_id"),
                "sha256": item.get("sha256") or item.get("artifact", {}).get("sha256"),
            }
            for item in operation.payload.get("items", [])
        ],
        "result": operation.result,
    }
    evidence_digest = digest(evidence_context)
    evidence = create_evidence(
        actor=collection.owner,
        program=assessment.campaign.program,
        assessment=assessment,
        test_execution=collection.test_execution,
        title=collection.title,
        description=json.dumps(
            {**evidence_context, "sha256": evidence_digest},
            ensure_ascii=False,
        ),
        record_url=(
            settings.RELEASE_CALLBACK_BASE_URL
            or getattr(settings, "GOVTIC_PUBLIC_URL", "")
            or "https://igovmanager.local"
        ).rstrip("/")
        + reverse("management:release-record", kwargs={"kind": "stages", "pk": collection.stage_id}),
    )
    CollectedExecutionEvidence.objects.create(
        collection=collection, execution=operation, evidence=evidence, digest=evidence_digest
    )
    return {"evidence_id": str(evidence.pk)}


def continuity_improvement(exercise, actor):
    if (
        exercise.outcome not in {"PARTIAL", "FAILED"}
        and exercise.met_rto is not False
        and exercise.met_rpo is not False
    ):
        return None
    from core.localization import format_date, format_time

    improvement_owner = (
        next(
            (
                candidate
                for candidate in (exercise.led_by, exercise.plan.owner, actor)
                if candidate is not None and candidate.is_active
            ),
            None,
        )
        or exercise.led_by
    )
    item, _created = open_improvement(
        source_key=f"continuity:{exercise.pk}",
        actor=actor,
        defaults={
            # Named after its plan and exercise, with the time its result was recorded: an owner tells it
            # from the ones of other exercises, of the same day too (R5-XCUT-02).
            "title": _("Investigate continuity deviation — %(plan)s, exercise %(date)s · %(time)s")
            % {
                "plan": exercise.plan.code,
                "date": format_date(exercise.occurred_on or exercise.scheduled_for),
                "time": format_time(exercise.updated_at),
            },
            "unit": exercise.plan.unit,
            "owner": improvement_owner,
            "service": exercise.plan.service,
            "continuity_exercise": exercise,
            "expected_result": exercise.corrective_actions
            or _("Restore recovery objectives and verify them in a new exercise."),
            "due_date": exercise.action_due or timezone.localdate() + timedelta(days=7),
        },
    )
    record_transition(item, actor, "CONTINUITY_DEVIATION", metadata={"exercise": str(exercise.pk)})
    return item


@transaction.atomic
def prepare_contract_review(*, actor, agreement, reference_month, gross_amount, recommendation, notes):
    from governance.models import Contract, ContractPerformanceReview, IndicatorMeasurement, MonitoringKind
    from governance.services.contracts import ensure_contract_open
    from governance.services.oversight import CONTRACT_WRITE_ROLES, _contract_review_totals, _require_action

    require(actor, agreement, "read")
    if (
        not agreement.approved_at
        or not agreement.contract_id
        or not reference_month
        or gross_amount is None
        or not notes.strip()
    ):
        raise ValidationError(
            _(
                "Select an approved contracted agreement and provide the month, gross amount and review rationale."
            )
        )
    _require_action(actor, CONTRACT_WRITE_ROLES, "create", agreement.unit_id)
    lock_graph()
    ensure_contract_open(Contract.objects.select_for_update().get(pk=agreement.contract_id))
    # Agreement-driven monitoring is periodic over the calendar month.
    period_start = reference_month.replace(day=1)
    period_end = (period_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    measurements = IndicatorMeasurement.objects.filter(
        serviceobservation__agreement=agreement,
        state="APPROVED",
        indicator__contract_id=agreement.contract_id,
        period_end__gte=period_start,
        period_end__lte=period_end,
    ).distinct()
    if not measurements.exists():
        raise ValidationError(
            _("Approve contract-linked service measurements before preparing the monitoring record.")
        )
    if (
        ContractPerformanceReview.objects.filter(
            contract=agreement.contract,
            kind=MonitoringKind.PERIODIC,
            period_start__lte=period_end,
            period_end__gte=period_start,
        )
        .exclude(state="CANCELLED")
        .exists()
    ):
        raise ValidationError(
            _("A monitoring record already exists for this contract and month. Open the existing record.")
        )
    review = ContractPerformanceReview(
        contract=agreement.contract,
        kind=MonitoringKind.PERIODIC,
        period_start=period_start,
        period_end=period_end,
        prepared_by=actor,
        gross_amount=gross_amount,
        summary=notes.strip(),
        recommendation=recommendation,
    )
    review.full_clean()
    review.save()
    review.measurements.set(measurements)
    _contract_review_totals(review)
    record_transition(review, actor, "PREPARE_FROM_SERVICE", metadata={"agreement": str(agreement.pk)})
    return review
