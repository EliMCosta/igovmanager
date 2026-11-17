"""Institutional admission and documented risk treatment decisions."""

import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import AssessmentState, ConformityResult
from core.holders import holder_label, holder_users, holds
from core.issues import Issue
from core.list_filters import filter_options, filter_values, query_params
from core.localization import localized_choice_label, localized_date
from core.models import CapabilityCode, NotificationSeverity
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    apply_active_unit_scope,
    authorized_queryset,
    has_action_capability,
)
from core.review import (
    notify,
    notify_holders,
    record_transition,
    request_subject,
    reviewer_queryset,
    settle_requests,
)
from core.visibility import Visibility
from governance.models import (
    GovernanceRisk,
    RiskInstitutionalOrigin,
    RiskManagementProgram,
    RiskTreatmentAction,
    RiskTreatmentReferral,
)
from governance.models.risk import late_treatment_action_exists, treatment_overdue_q
from governance.services.files import inspect_safe_pdf


def central_manager(user):
    return has_action_capability(user, CapabilityCode.GOVERNANCE_MANAGE, "update", unit_id="")


def readable_risks(user):
    """Risks the user reads, their visibility included (core.permissions.authorized_queryset)."""
    return authorized_queryset(GovernanceRisk.objects.all(), user)


def visible_risks(user):
    """``readable_risks`` in the page's unit analysis, and the risks of the findings the user reads."""
    base = apply_active_unit_scope(readable_risks(user), user)
    from compliance.permissions import scoped_findings

    # A restricted risk stays with its audience, whatever finding it came from.
    related = RiskInstitutionalOrigin.objects.filter(
        finding__in=scoped_findings(user), risk__visibility=Visibility.UNIT
    ).values("risk_id")
    return GovernanceRisk.objects.filter(Q(pk__in=base.values("pk")) | Q(pk__in=related)).distinct()


RISK_FOCUSES = {
    "open",
    "high",
    "critical",
    "overdue",
    "treatment_overdue",
    "acceptance_pending",
    "return_pending",
}


def filter_risks(queryset, params, user):
    """Apply the risk list filters (shared by the list and its export); returns (queryset, cleaned filters).

    The decision focuses keep the risks ``user`` may decide on.
    """
    from governance.models import RiskPolicy, RiskStatus

    params = query_params(params)
    # GovernanceRisk.treatment_overdue reads this instead of querying once per listed risk.
    queryset = queryset.annotate(late_treatment_action=late_treatment_action_exists())

    def clean(name, allowed):
        values = filter_values(params, name, allowed=allowed)
        return values[-1] if values else ""

    found = {
        "management_scope": clean(
            "management_scope", {"departmental", "sectoral", "institutional", "enterprise"}
        ),
        "q": str(params.get("q") or "").strip(),
        "focus": clean("focus", RISK_FOCUSES),
        "status": clean("status", set(RiskStatus.values)),
        "probability": clean("probability", set("12345")),
        "impact": clean("impact", set("12345")),
    }
    if found["management_scope"]:
        values = filter_values(
            params, "management_scope", allowed=("departmental", "sectoral", "institutional", "enterprise")
        )
        scope_q = Q()
        if "departmental" in values:
            scope_q |= Q(program__isnull=True)
        if "sectoral" in values or "institutional" in values:
            scope_q |= Q(program__isnull=False)
        if "enterprise" in values:
            scope_q |= Q(enterprise_matrix=True)
        queryset = queryset.filter(scope_q)
    if query := found["q"]:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(category__label__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
        )
    if found["status"]:
        queryset = queryset.filter(status__in=filter_values(params, "status", allowed=RiskStatus.values))
    if found["probability"]:
        queryset = queryset.filter(
            residual_probability__in=filter_values(params, "probability", allowed="12345")
        )
    if found["impact"]:
        queryset = queryset.filter(residual_impact__in=filter_values(params, "impact", allowed="12345"))
    focus = found["focus"]

    def _filter_focus(queryset, focus):
        if focus:
            queryset = queryset.exclude(status=RiskStatus.CLOSED)
        if focus in {"high", "critical"}:
            policy = RiskPolicy.current()
            threshold = (
                (policy.critical_threshold if focus == "critical" else policy.high_threshold)
                if policy
                else (20 if focus == "critical" else 12)
            )
            queryset = queryset.annotate(_residual=F("residual_probability") * F("residual_impact")).filter(
                _residual__gte=threshold
            )
        elif focus == "overdue":
            queryset = queryset.filter(next_review__lt=timezone.localdate())
        elif focus == "treatment_overdue":
            queryset = queryset.filter(treatment_overdue_q())
        elif focus == "acceptance_pending":
            from governance.services.risks import acceptances_awaiting_approval

            queryset = queryset.filter(
                pk__in=acceptances_awaiting_approval(user, RiskPolicy.current()).values("pk")
            )
        elif focus == "return_pending":
            queryset = queryset.filter(pk__in=returns_to_record(user).values("risk_id"))
        return queryset

    queryset = filter_options(queryset, params, "focus", focus, _filter_focus, allowed=RISK_FOCUSES)
    return queryset, found


def returns_to_record(user):
    """Due external returns this user may record (return_treatment): a risk manager other than the sender.

    Like the daily chase (schedule_referral_followups), closed risks are left out.
    """
    from governance.services.risks import can_manage_risk

    if not can_manage_risk(user):
        return RiskTreatmentReferral.objects.none()
    return (
        RiskTreatmentReferral.objects.filter(
            CapabilityGrants(user).scope_q(CapabilityCode.GOVERNANCE_MANAGE, "update", "risk__unit_id"),
            outcome="PENDING",
            expected_on__lte=timezone.localdate(),
        )
        .exclude(risk__status="CLOSED")
        .exclude(recorded_by=user)
    )


def who_records_return(risk, sender_id):
    """A sentence naming who may record the return of a referral the given person sent (return_treatment)."""
    from core.forms import person_label
    from governance.services.risks import risk_managers

    return format_lazy(
        gettext_lazy("Who records the return when it arrives: {value0}."),
        value0=", ".join(person_label(user) for user in risk_managers(risk, exclude=[sender_id]))
        or gettext_lazy("no other risk manager of the unit"),
    )


def editable_risk(actor, risk):
    from governance.services.risks import _ensure_risk_manager

    _ensure_risk_manager(actor, risk)
    if not holds(actor, risk, "owner"):
        raise ValidationError(gettext("Only the authorized owner can maintain the treatment of risk."))


def is_confirmed_deficiency(finding) -> bool:
    """Return True for approved MCR or DSR control deficiency findings."""
    if not finding.assessment_id:
        return False
    a = finding.assessment
    return (
        a.state == AssessmentState.APPROVED
        and a.snapshot.get("classification") in {"MCR", "DSR"}
        and (
            a.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
            or a.test_runs.filter(result="FAIL").exists()
        )
    )


def is_confirmed_mcr(finding):
    return is_confirmed_deficiency(finding)


@transaction.atomic
def institutionalize(risk, actor, *, finding=None, notify_managers=True, force_it_matrix=False):
    if finding is None and not force_it_matrix and not central_manager(actor):
        raise PermissionDenied(gettext("Only governance management can include risks manually."))
    if (
        finding is not None
        and not force_it_matrix
        and not is_confirmed_deficiency(finding)
        and not risk.program_id
    ):
        return risk
    from work.project_services import lock_graph

    # Graph before the risk row, as transition_task does: saving the risk syncs its tasks.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    program = RiskManagementProgram.objects.get(code="RISCOS-TI")
    admitted = risk.program_id is None
    if admitted:
        risk.program = program
        risk.institutional_id = f"RTI-{risk.pk.hex}"
        risk.institutionalized_at = timezone.now()
        risk.save(update_fields=["program", "institutional_id", "institutionalized_at", "updated_at"])
    origin_created = False
    if finding:
        _, origin_created = RiskInstitutionalOrigin.objects.get_or_create(
            risk=risk,
            finding=finding,
            defaults={"confirmed_at": finding.assessment.approved_at if finding.assessment_id else None},
        )
    if admitted or origin_created:
        record_transition(
            risk,
            actor,
            "RISK_INSTITUTIONAL_ADMISSION" if admitted else "RISK_ORIGIN_LINKED",
            metadata={
                "finding": str(finding.pk) if finding else "",
                "institutional_id": risk.institutional_id,
            },
        )
    if admitted:
        recipients = {person.pk: person for person in holder_users(risk, "owner")}
        if notify_managers:
            recipients.update({u.pk: u for u in reviewer_queryset(roles=[CapabilityCode.GOVERNANCE_MANAGE])})
        for user in recipients.values():
            notify(
                user,
                key=f"risk-institutional:{risk.pk}:{user.pk}",
                title=format_lazy(
                    gettext_lazy("Risk in the sectoral IT risk matrix (RISCOS-TI): {value0}"),
                    value0=f"{risk.code}",
                ),
                message=gettext_lazy("Follow the treatment and the next mitigation."),
                link=reverse("management:risk-detail", kwargs={"pk": risk.pk}),
            )
    return risk


@transaction.atomic
def set_enterprise_matrix(risk, actor, *, include: bool, reason: str = ""):
    """Mark or unmark a risk to appear in the Enterprise Risk Matrix (COSO ERM)."""
    if not central_manager(actor):
        raise PermissionDenied(
            gettext("Only governance management can mark risks for the enterprise risk matrix.")
        )
    if include and not risk.program_id:
        risk = institutionalize(risk, actor, notify_managers=True)
    from work.project_services import lock_graph

    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    if risk.enterprise_matrix == include:
        return risk
    risk.enterprise_matrix = include
    risk.enterprise_marked_at = timezone.now() if include else None
    risk.enterprise_marked_by = actor if include else None
    risk.save(
        update_fields=["enterprise_matrix", "enterprise_marked_at", "enterprise_marked_by", "updated_at"]
    )
    record_transition(
        risk,
        actor,
        "RISK_ENTERPRISE_MATRIX_INCLUDED" if include else "RISK_ENTERPRISE_MATRIX_REMOVED",
        metadata={
            "institutional_id": risk.institutional_id or "",
            "reason": str(reason or "").strip(),
        },
    )
    if include:
        recipients = {person.pk: person for person in holder_users(risk, "owner")}
        recipients.update({u.pk: u for u in reviewer_queryset(roles=[CapabilityCode.GOVERNANCE_MANAGE])})
        for user in recipients.values():
            notify(
                user,
                key=f"risk-enterprise:{risk.pk}:{user.pk}",
                title=format_lazy(
                    gettext_lazy("Risk marked for enterprise risk matrix (COSO ERM): {value0}"),
                    value0=f"{risk.code}",
                ),
                message=gettext_lazy("Follow governance treatment and executive reporting."),
                link=reverse("management:risk-detail", kwargs={"pk": risk.pk}),
                actor=actor,
            )
    return risk


def announce_inclusions(actor, included) -> None:
    """One notice per risk manager for a bulk inclusion, instead of one per risk."""
    ids = sorted(str(risk.pk) for risk in included)
    digest = hashlib.sha256(f"{timezone.now().isoformat()}{ids}".encode()).hexdigest()[:16]
    for user in reviewer_queryset(roles=[CapabilityCode.GOVERNANCE_MANAGE]):
        notify(
            user,
            key=f"risk-institutional-batch:{digest}:{user.pk}",
            title=format_lazy(
                gettext_lazy("Risks included in the sectoral IT risk matrix (RISCOS-TI): {value0}"),
                value0=len(ids),
            ),
            message=gettext_lazy("Follow the treatment and the next mitigation."),
            link=reverse("management:risk-list"),
            actor=actor,
        )


def inclusion_suggestions(user):
    """Departmental risks an external audit finding points at: candidates for the organizational program."""
    return (
        visible_risks(user)
        .select_related("owner")
        .filter(program__isnull=True, compliance_findings__external_report__isnull=False)
        .exclude(status="CLOSED")
        .annotate(_residual=F("residual_probability") * F("residual_impact"))
        .distinct()
        .order_by("-_residual", "code")
    )


def inclusion_blocker(risk, checked: dict | None = None) -> str:
    """Why a suggested risk cannot enter the organizational program now, or "": admission saves it.

    ``checked`` remembers the owner check per (owner, unit) across a list of suggestions.
    """
    from governance.services.risks import validate_risk_owner

    checked = {} if checked is None else checked
    key = (risk.owner_id, risk.unit_id)
    if key not in checked:
        try:
            validate_risk_owner(risk.owner, risk.unit_id)
            checked[key] = True
        except ValidationError:
            checked[key] = False
    if not checked[key]:
        return gettext(
            "{value0}: its owner {value1} is inactive or cannot update risks in its unit; "
            "change the risk owner first."
        ).format(value0=risk.code, value1=holder_label(risk, "owner"))
    return ""


def treatment_payload(risk):
    payload = {
        "response": risk.response,
        "plan": risk.treatment_plan,
        "owner": str(risk.owner_id),
        "event": risk.title,
        "description": risk.description,
        "unit": str(risk.unit_id),
        "due_date": str(risk.due_date or ""),
        "resources": risk.requested_resources,
        "actions": list(
            risk.treatment_actions.filter(task__isnull=False)
            .order_by("pk")
            .values(
                "task_id",
                "task__title",
                "task__description",
                "task__assignee_id",
                "task__unit_id",
                "task__project_id",
                "task__due_date",
            )
        ),
    }
    # Keep the treatment identity of existing standalone actions.
    shared = list(
        risk.treatment_actions.filter(finding_action__isnull=False)
        .exclude(finding_action__status="CANCELLED")
        .order_by("pk")
        .values(
            "finding_action_id",
            "finding_action__title",
            "finding_action__description",
            "finding_action__owner_id",
            "finding_action__due_date",
        )
    )
    if shared:
        payload["shared_actions"] = shared
    return payload


def treatment_hash(risk):
    return treatment_payload_hash(treatment_payload(risk))


def treatment_payload_hash(payload):
    """The external decision authorizes which finding actions make up the treatment.

    Their title, owner and deadline follow the finding's own workflow (edits, reassignment,
    deadline extensions) and stay in the sent snapshot, but do not reopen the decision.
    """
    payload = dict(payload)
    if payload.get("shared_actions"):
        payload["shared_actions"] = sorted(str(row["finding_action_id"]) for row in payload["shared_actions"])
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def requires_external_decision(risk):
    from governance.services.risks import risk_exposure_posture

    return bool(risk.external_decision_required or risk_exposure_posture(risk)["escalation_required"])


def treatment_issues(risk, *, show_reference=False, recorders=""):
    """What the external decision gate still lacks.

    ``show_reference`` is for viewers who may read the referrals: the protocol is restricted
    like the referral documents, so everyone else gets the same guidance without it. They are
    also told who records a pending return; ``recorders`` is that sentence (who_records_return)
    when the caller already has it.
    """
    if not requires_external_decision(risk):
        return []
    latest = risk.referrals.first()
    current = treatment_hash(risk)
    if latest and latest.outcome == "APPROVED" and latest.document and latest.treatment_hash == current:
        return []
    # Say which step is missing: each one is fixed in a different place on the treatment page.
    url = reverse("management:risk-treatment", kwargs={"pk": risk.pk})
    if latest is None:
        message = gettext("This treatment needs an approved external decision. Send it for decision.")
        anchor = "#treatment-send"
    elif latest.treatment_hash != current:
        message = gettext(
            "The treatment changed after it was sent for external decision. Send the current treatment for a new decision."
        )
        anchor = "#treatment-send"
    elif latest.outcome == "PENDING":
        if show_reference:
            waiting = gettext("Waiting for the external decision on protocol {value0}.").format(
                value0=latest.reference
            )
            message = f"{waiting} {recorders or who_records_return(risk, latest.recorded_by_id)}"
        else:
            message = gettext(
                "Waiting for the external decision. A risk manager other than the sender registers the return when it arrives."
            )
        anchor = "#treatment-referrals"
    elif latest.outcome != "APPROVED":
        message = gettext(
            "The external decision did not approve this treatment. Adjust the treatment and send it again."
        )
        anchor = "#treatment-send"
    else:
        message = gettext(
            "The current treatment requires approved and attached external decision. Register sending and return at risk."
        )
        anchor = "#treatment-referrals"
    return [Issue(message, url=url + anchor, anchor=anchor[1:])]


def awaiting_decision(risk) -> Issue:
    """What the people executing the treatment are told while its external decision is missing.

    No anchor: they cannot reach the owner's send or return forms.
    """

    return Issue(
        gettext(
            "The treatment of risk {value0} is awaiting the external decision (risk owner: {value1})."
        ).format(value0=risk.code, value1=holder_label(risk, "owner"))
    )


def require_treatment(risk):
    issues = treatment_issues(risk)
    if issues:
        raise ValidationError(issues)


@transaction.atomic
def send_treatment(risk, actor, *, authority, reference, expected_on, sent_on=None, sent_document=None):
    from work.project_services import lock_graph

    # Graph before risk, as transition_task does: replacing an older referral closes its follow-up task.
    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    from governance.services.risks import _ensure_risk_manager

    _ensure_risk_manager(actor, risk)
    if risk.status == "CLOSED":
        raise ValidationError(gettext("A closed risk is not sent for external decision."))
    sent_on = sent_on or timezone.localdate()
    if (
        not authority.strip()
        or not reference.strip()
        or expected_on < sent_on
        or sent_on > timezone.localdate()
    ):
        raise ValidationError(
            gettext("Enter the body, the protocol, and valid sending and expected return dates.")
        )
    if risk.referrals.filter(outcome="PENDING", treatment_hash=treatment_hash(risk)).exists():
        raise ValidationError(gettext("This treatment is already awaiting external return."))
    supersede_stale_referrals(risk, actor)
    sent_name, sent_sha = "", ""
    if sent_document:
        sent_name, _, _, sent_sha = inspect_safe_pdf(sent_document)
    referral = RiskTreatmentReferral.objects.create(
        risk=risk,
        authority=authority.strip(),
        reference=reference.strip(),
        sent_on=sent_on,
        sent_document=sent_document or "",
        sent_document_name=sent_name,
        sent_sha256=sent_sha,
        expected_on=expected_on,
        recorded_by=actor,
        treatment_hash=treatment_hash(risk),
        treatment_snapshot=json.loads(json.dumps(treatment_payload(risk), default=str)),
    )
    record_transition(risk, actor, "TREATMENT_SENT", metadata={"referral": str(referral.pk)})
    from governance.services.risks import risk_managers

    # The protocol is for the unit's risk managers only, so it stays out of the text.
    for user in risk_managers(risk, exclude=[actor.pk]):
        notify(
            user,
            key=f"risk-return-sent:{referral.pk}:{user.pk}",
            title=format_lazy(gettext_lazy("External return to record: {value0}"), value0=risk.code),
            message=format_lazy(
                gettext_lazy("Sent on {value0}; return expected by {value1}."),
                value0=localized_date(sent_on),
                value1=localized_date(expected_on),
            ),
            link=reverse("management:risk-treatment", kwargs={"pk": risk.pk}),
            actor=actor,
            about=referral,
        )
    return referral


def supersede_stale_referrals(risk, actor):
    """Pending referrals of an earlier treatment will not decide the current one: replace them."""
    from governance.services.grc_work import finish_task

    current = treatment_hash(risk)
    for referral in risk.referrals.filter(outcome="PENDING").exclude(treatment_hash=current):
        referral.outcome = "SUPERSEDED"
        referral.save(update_fields=["outcome", "updated_at"])
        # Nobody chases the return of a replaced referral.
        finish_task(referral, cancelled=True, actor=actor)
        settle_requests(request_subject(referral))
        record_transition(risk, actor, "TREATMENT_SUPERSEDED", metadata={"referral": str(referral.pk)})


@transaction.atomic
def return_treatment(referral, actor, *, outcome, decided_on, notes, document=None):
    from work.project_services import lock_graph

    # Graph before referral, as send_treatment does: closing the follow-up task takes the graph.
    lock_graph()
    referral = RiskTreatmentReferral.objects.select_for_update().select_related("risk").get(pk=referral.pk)
    from governance.services.risks import _ensure_risk_manager

    _ensure_risk_manager(actor, referral.risk)
    if referral.outcome != "PENDING" or outcome not in {"APPROVED", "RETURNED", "REJECTED"}:
        raise ValidationError(gettext("Unavailable return or invalid result."))
    if referral.recorded_by_id == actor.pk:
        raise ValidationError(
            gettext("The return must be recorded by someone other than the person who sent the treatment.")
        )
    if not notes.strip() or decided_on is None or not referral.sent_on <= decided_on <= timezone.localdate():
        raise ValidationError(gettext("Enter the guidance and a valid decision date."))
    if outcome == "APPROVED" and not document:
        raise ValidationError(gettext("Approval requires PDF document."))
    if document:
        name, _, _, digest = inspect_safe_pdf(document)
        referral.document = document
        referral.document_name = name
        referral.sha256 = digest
    referral.outcome, referral.decided_on, referral.notes, referral.returned_by = (
        outcome,
        decided_on,
        notes.strip(),
        actor,
    )
    referral.save()
    from governance.services.grc_work import finish_task

    finish_task(referral)
    # Its follow-up task opens only once the return is due: the request may be all there is.
    settle_requests(request_subject(referral))
    record_transition(
        referral.risk,
        actor,
        "TREATMENT_RETURNED",
        metadata={"referral": str(referral.pk), "outcome": outcome},
    )
    notify_holders(
        referral.risk,
        "owner",
        key=f"risk-return:{referral.pk}",
        # The outcome in the title, and anything but an approval asks for attention.
        title=format_lazy(
            gettext_lazy("External return on {value0}: {value1}"),
            value0=f"{referral.risk.code}",
            value1=localized_choice_label(referral, "outcome", lower=True),
        ),
        message=notes,
        link=reverse("management:risk-detail", kwargs={"pk": referral.risk_id}),
        severity=NotificationSeverity.INFO if outcome == "APPROVED" else NotificationSeverity.WARNING,
    )
    return referral


@transaction.atomic
def add_treatment_task(risk, actor, *, title, description, assignee, due_date):
    from governance.services.grc_work import pending_task
    from work.permissions import can_be_assigned, can_execute_task
    from work.project_services import lock_graph

    editable_risk(actor, risk)
    # Graph before risk, as transition_task does when it starts this risk's actions.
    lock_graph()
    # Locked like the closing edit, so an action cannot slip in while the risk is being closed.
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    if risk.status == "CLOSED":
        raise ValidationError(gettext("A closed risk does not accept new mitigation actions."))
    if not assignee.is_active or not due_date:
        raise ValidationError(gettext("Report responsibly active and deadline."))
    # The risk owns the action: its task opens the treatment and runs outside the planning gate.
    item = RiskTreatmentAction(risk=risk, created_by=actor)
    item.task = pending_task(
        item,
        assignee=assignee,
        title=format_lazy("{} {}: {}", gettext_lazy("Risk mitigation"), risk.code, title),
        description=description,
        url=reverse("management:risk-treatment", kwargs={"pk": risk.pk}),
        unit_id=risk.unit_id,
        due_date=due_date,
    )
    # Opening the task is not enough: the owner has to work it.
    if not (can_be_assigned(assignee, item.task) and can_execute_task(assignee, item.task)):
        raise ValidationError(gettext("The owner must be able to work on tasks in the risk unit."))
    item.save()
    notify(
        assignee,
        key=f"governance:risk:{risk.pk}:action:{item.pk}:assigned",
        title=format_lazy(gettext_lazy("Mitigation action assigned: {value0}"), value0=risk.code),
        message=format_lazy(
            gettext_lazy("{value0} — due {value1}."), value0=title, value1=localized_date(due_date)
        ),
        link=reverse("management:task-detail", kwargs={"pk": item.task.pk}),
        actor=actor,
        about=item,
    )
    return item.task


@transaction.atomic
def sync_finding_treatments(finding, actor, *, risks=None, actions=None):
    """Derive shared treatment links after an authorized finding mutation.

    Never duplicate execution, reopen closed risks, or silently re-add a deliberately
    removed association. Existing completed actions also remain useful evidence.
    """
    from compliance.models import ComplianceFinding
    from work.project_services import lock_graph

    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if finding.program.status == "ARCHIVED":
        return 0
    risk_ids = [r.pk for r in risks] if risks is not None else finding.risks.values_list("pk", flat=True)
    targets = finding.risks.filter(pk__in=risk_ids).exclude(status="CLOSED").order_by("pk")
    actions = actions if actions is not None else finding.actions.exclude(status="CANCELLED")
    count = 0
    for risk in GovernanceRisk.objects.select_for_update().filter(pk__in=targets.values("pk")).order_by("pk"):
        for action in actions:
            if action.finding_id != finding.pk or action.status == "CANCELLED":
                continue
            # Preserve the risk owner's explicit, justified exclusion during reconciliation.
            from core.models import AuditEvent

            if AuditEvent.objects.filter(
                action="WORKFLOW_TREATMENT_FINDING_ACTION_UNLINKED",
                object_id=str(risk.pk),
                metadata__action=str(action.pk),
            ).exists():
                continue
            link, created = RiskTreatmentAction.objects.get_or_create(
                risk=risk,
                finding_action=action,
                defaults={"created_by": actor},
            )
            if created:
                record_transition(
                    risk,
                    actor,
                    "TREATMENT_FINDING_ACTION_LINKED",
                    metadata={
                        "action": str(action.pk),
                        "finding": str(finding.pk),
                        "automatic": True,
                    },
                )
                # The treatment's composition changed: its owner reviews it (and any external decision).
                notify_holders(
                    risk,
                    "owner",
                    key=f"governance:risk:{risk.pk}:shared-action:{link.pk}:linked",
                    title=format_lazy(
                        gettext_lazy("Corrective action added to the treatment of {value0}"),
                        value0=risk.code,
                    ),
                    message=action.title,
                    link=reverse("management:risk-treatment", args=[risk.pk]),
                    actor=actor,
                    about=link,
                )
                count += 1
    return count


def detach_finding_risks(finding, actor, risk_ids):
    """Undo what linking derived: the shared actions and the origin of risks removed from the finding.

    A closed risk keeps its treatment history, so it cannot lose actions this way.
    """
    risks = list(GovernanceRisk.objects.select_for_update().filter(pk__in=risk_ids).order_by("pk"))
    links = RiskTreatmentAction.objects.filter(risk__in=risks, finding_action__finding=finding)
    if links.filter(risk__status="CLOSED").exists():
        raise ValidationError(
            gettext("A closed risk keeps the corrective actions of this finding in its treatment history.")
        )
    for risk in risks:
        removed = [str(pk) for pk in links.filter(risk=risk).values_list("finding_action_id", flat=True)]
        if removed:
            links.filter(risk=risk).delete()
            # Not the owner's deliberate exclusion: linking the risk again shares the actions again.
            record_transition(
                risk,
                actor,
                "TREATMENT_FINDING_RISK_UNLINKED",
                metadata={"finding": str(finding.pk), "actions": removed},
            )
            notify_holders(
                risk,
                "owner",
                key=f"governance:risk:{risk.pk}:finding-unlinked:{finding.pk}:{timezone.now().isoformat()}",
                title=format_lazy(gettext_lazy("Finding no longer linked to {value0}"), value0=risk.code),
                message=gettext_lazy(
                    "Its corrective actions left the treatment. Review the treatment and the residual risk."
                ),
                link=reverse("management:risk-treatment", args=[risk.pk]),
                actor=actor,
                about=risk,
            )
    RiskInstitutionalOrigin.objects.filter(finding=finding, risk__in=risks).delete()


def shareable_finding_actions(risk, actor):
    from compliance.models import CLOSED_ACTION_STATUSES, FindingAction
    from compliance.permissions import scoped_findings

    return (
        FindingAction.objects.filter(finding__in=scoped_findings(actor).filter(risks=risk))
        .exclude(status__in=CLOSED_ACTION_STATUSES)
        .exclude(finding__program__status="ARCHIVED")
        .exclude(risk_treatment_links__risk=risk)
        .select_related("finding__assessment__campaign", "finding__assessment__program_control__control")
    )


@transaction.atomic
def link_finding_treatment(risk, actor, *, finding_action):
    from work.project_services import lock_graph

    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    editable_risk(actor, risk)
    if risk.status == "CLOSED":
        raise ValidationError(gettext("A closed risk does not accept new mitigation actions."))
    if not shareable_finding_actions(risk, actor).filter(pk=finding_action.pk).exists():
        raise ValidationError(gettext("Select an open corrective action from a finding linked to this risk."))
    link = RiskTreatmentAction.objects.create(risk=risk, finding_action=finding_action, created_by=actor)
    record_transition(
        risk, actor, "TREATMENT_FINDING_ACTION_LINKED", metadata={"action": str(finding_action.pk)}
    )
    return link


def treatment_action_rows(actions, actor):
    from compliance.permissions import scoped_findings
    from work.permissions import can_view_task

    actions = list(actions)
    findings = {item.finding_action.finding_id for item in actions if item.finding_action_id}
    visible = (
        set(scoped_findings(actor).filter(pk__in=findings).values_list("pk", flat=True))
        if findings and actor
        else set()
    )
    for item in actions:
        item.link_url = ""
        item.label = item.display_title
        if item.finding_action_id:
            if item.finding_action.finding_id in visible:
                item.link_url = (
                    reverse("compliance:finding-detail", args=[item.finding_action.finding_id])
                    + f"#finding-action-{item.finding_action_id}"
                )
            else:
                item.label = gettext("Linked corrective action")
        elif actor and can_view_task(actor, item.task):
            item.link_url = reverse("management:task-detail", args=[item.task_id])
    return actions


def require_shared_action_decisions(finding_action, actor):
    waiting = [
        link.risk
        for link in finding_action.risk_treatment_links.select_related("risk__owner").exclude(
            risk__status="CLOSED"
        )
        if treatment_issues(link.risk)
    ]
    if waiting:
        # Keep the details of external deliberations in the risk workflow.
        visible = set(
            visible_risks(actor).filter(pk__in=[risk.pk for risk in waiting]).values_list("pk", flat=True)
        )
        raise ValidationError(
            [
                awaiting_decision(risk)
                if risk.pk in visible
                else gettext("A risk linked to this action is awaiting its treatment decision.")
                for risk in waiting
            ]
        )


def announce_shared_action_outcome(finding_action, actor):
    for link in finding_action.risk_treatment_links.select_related("risk__owner"):
        notify_holders(
            link.risk,
            "owner",
            key=f"governance:risk:{link.risk_id}:shared-action:{link.pk}:{finding_action.status}",
            title=format_lazy(
                gettext_lazy("Mitigation action {value0}: {value1}"),
                value0=localized_choice_label(finding_action, "status", lower=True),
                value1=link.risk.code,
            ),
            message=gettext_lazy(
                "Open the risk treatment to see the status of the shared corrective action."
            ),
            link=reverse("management:risk-treatment", args=[link.risk_id]),
            actor=actor,
            about=link,
        )


def announce_action_outcome(task):
    """Tell the risk owner that one of its mitigation actions was completed or cancelled."""
    item = RiskTreatmentAction.objects.select_related("risk__owner").filter(task=task).first()
    if item is None:
        return
    # Its assignee finished the action: the request to carry it out is answered.
    settle_requests(request_subject(item))
    notify_holders(
        item.risk,
        "owner",
        key=f"governance:risk:{item.risk_id}:action:{item.pk}:{task.status}:{task.updated_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Mitigation action {value0}: {value1}"),
            value0=localized_choice_label(task, "status", lower=True),
            value1=item.risk.code,
        ),
        # What was done, as the executor wrote it on finishing.
        message=format_lazy("{}: {}", task.title_text, task.status_note)
        if task.status == "DONE" and task.status_note
        else task.title_text,
        link=reverse("management:risk-treatment", kwargs={"pk": item.risk_id}),
        actor=task.updated_by,
    )


@transaction.atomic
def cancel_treatment_task(risk, actor, *, action, reason):
    from governance.services.grc_work import finish_task
    from work.project_services import lock_graph

    lock_graph()
    risk = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
    editable_risk(actor, risk)
    if risk.status == "CLOSED":
        raise ValidationError(gettext("A closed risk does not accept changes to its mitigation actions."))
    if not reason.strip():
        raise ValidationError(gettext("Give the reason for the cancellation."))
    action = risk.treatment_actions.select_related("finding_action", "task").filter(pk=action.pk).first()
    if action is None or action.is_terminal:
        raise ValidationError(gettext("This mitigation action is already finished."))
    if action.finding_action_id:
        record_transition(
            risk,
            actor,
            "TREATMENT_FINDING_ACTION_UNLINKED",
            metadata={"action": str(action.finding_action_id), "reason": reason.strip()},
        )
        action.delete()
        return
    # finish_task locks the graph and then the task, as transition_task does.
    if not finish_task(action, cancelled=True, actor=actor):
        raise ValidationError(gettext("This mitigation action is already finished."))
    record_transition(
        risk, actor, "TREATMENT_ACTION_CANCELLED", metadata={"action": str(action.pk), "reason": reason}
    )


def validate_risk_progress(risk, *, previous=None, rationale=""):
    previous = previous or risk.assessments.first()
    changed_state = previous is None or previous.status != risk.status
    if changed_state and risk.status in {"TREATING", "MONITORING", "CLOSED"}:
        require_treatment(risk)
    # Also when the risk stays in monitoring: a new acceptance or residual cleared the approval.
    if risk.status == "MONITORING":
        from governance.services.risks import acceptance_awaits_decision

        if acceptance_awaits_decision(risk):
            raise ValidationError(
                gettext(
                    "An acceptance above the risk appetite needs another risk manager's approval before the risk is in monitoring: keep it open until approved, or keep the approved terms."
                )
            )
    if risk.status == "CLOSED" and changed_state:
        if any(
            not action.is_terminal
            for action in risk.treatment_actions.select_related("task", "finding_action")
        ):
            raise ValidationError(gettext("Complete all mitigation actions before closing the risk."))
        if not rationale.strip():
            raise ValidationError(
                {"rationale": gettext("Justify the closure and register the updated residual assessment.")}
            )


def schedule_referral_followups():
    """Daily: a due external return becomes a decision for the risk managers who may record it.

    Its task waits in their (closed) pool and they hear of it once; whoever sent the treatment
    cannot record the return (return_treatment), so is neither told nor named.
    """
    from governance.services.grc_work import pending_task
    from governance.services.risks import risk_managers

    count = 0
    for referral in (
        RiskTreatmentReferral.objects.filter(outcome="PENDING", expected_on__lte=timezone.localdate())
        .exclude(risk__status="CLOSED")
        .select_related("risk")
    ):
        risk = referral.risk
        title = format_lazy(gettext_lazy("Charge external return: {value0}"), value0=risk.code)
        url = reverse("management:risk-treatment", kwargs={"pk": referral.risk_id})
        pending_task(
            referral,
            required_capability=action_capability_candidates(CapabilityCode.GOVERNANCE_MANAGE, "update")[0],
            kind="REVIEW",
            title=title,
            description=who_records_return(risk, referral.recorded_by_id),
            url=url,
            unit_id=risk.unit_id,
            due_date=referral.expected_on,
        )
        for user in risk_managers(risk, exclude=[referral.recorded_by_id]):
            notify(
                user,
                key=f"risk-return-due:{referral.pk}:{user.pk}",
                title=title,
                message=format_lazy(
                    gettext_lazy(
                        "The external return for risk {value0} was due on {value1}. Record it when it arrives."
                    ),
                    value0=risk.code,
                    value1=localized_date(referral.expected_on),
                ),
                link=url + "#treatment-referrals",
                severity=NotificationSeverity.WARNING,
                about=referral,
            )
        count += 1
    return count
