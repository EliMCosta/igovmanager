"""Planning coverage shared by interactive, API and scheduled execution."""

import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Count, Min, Q
from django.urls import reverse
from django.utils import timezone

from governance import models as m


def json_ready(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True))


def baseline_definition(baseline):
    """Only the planned definition: due dates and results are operational."""
    controls = []
    for item in (
        baseline.controls.select_related("control")
        .prefetch_related("responsibilities", "services", "processes", "contracts")
        .order_by("control__code")
    ):
        controls.append(
            {
                "code": item.control.code,
                "catalog_id": str(item.control_id),
                "catalog_hash": item.control.content_hash,
                "title": item.control.title,
                "description": item.control.description,
                "local_title": item.local_title,
                "implementation_guidance": item.implementation_guidance,
                "classification": item.classification,
                "origins": item.origins,
                "owner": item.owner_id,
                "target_maturity": item.target_maturity,
                "cadence": item.cadence,
                "execution_mode": item.execution_mode,
                "rasci": [
                    {"user_id": assignment.user_id, "responsibility": assignment.responsibility}
                    for assignment in sorted(
                        item.responsibilities.all(), key=lambda row: (row.user_id, row.responsibility)
                    )
                ],
                **{
                    field: sorted(str(target.pk) for target in getattr(item, field).all())
                    for field in ("services", "processes", "contracts")
                },
            }
        )
    return json_ready(
        {
            "id": str(baseline.pk),
            "program_id": str(baseline.program_id),
            "release": str(baseline.release_id),
            "version": baseline.release.version,
            "parent_revision": baseline.parent_revision_id,
            "controls": controls,
        }
    )


def visible_content(queryset, *, public=False, restricted=True):
    if public:
        queryset = queryset.filter(visibility="PUBLIC")
    elif not restricted:
        queryset = queryset.exclude(visibility="RESTRICTED")
    return queryset


def management_payload(revision, *, public=False, restricted=True):
    annexes = visible_content(
        m.PlanningAnnex.objects.filter(plan_revision=revision), public=public, restricted=restricted
    )
    commitments = visible_content(
        m.PlanningManagementCommitment.objects.filter(plan_revision=revision).select_related(
            "action__annex", "baseline__release", "baseline__program", "continuity_plan"
        ),
        public=public,
        restricted=restricted,
    )
    if not restricted or public:
        commitments = commitments.exclude(action__visibility="RESTRICTED").exclude(
            action__annex__visibility="RESTRICTED"
        )
    rows = []
    for item in commitments:
        continuity = item.continuity_plan
        rows.append(
            {
                "id": str(item.pk),
                "action_id": str(item.action_id),
                "action_code": item.action.code,
                "annex_id": str(item.action.annex_id or ""),
                "scope": item.scope,
                "expected_result": item.expected_result,
                "verification_method": item.verification_method,
                "resources": item.resources,
                "visibility": item.visibility,
                "baseline": baseline_definition(item.baseline) if item.baseline_id else None,
                "continuity": (
                    {
                        "id": str(continuity.pk),
                        "code": continuity.code,
                        "title": continuity.title,
                        "activation_criteria": continuity.activation_criteria,
                        "recovery_procedure": continuity.recovery_procedure,
                        "communication_plan": continuity.communication_plan,
                        "dependencies": continuity.dependencies,
                    }
                    if continuity
                    else None
                ),
            }
        )
    pending = []
    if not public:
        pending = list(
            visible_content(
                m.PlanningImprovementProposal.objects.filter(plan_revision=revision), restricted=restricted
            ).values("id", "description", "disposition", "rationale", "action_id", "improvement__due_date")
        )
    return json_ready(
        {
            "annexes": [{"id": str(a.pk), "title": a.title, "purpose": a.purpose} for a in annexes],
            "commitments": rows,
            "previous_improvements": pending,
        }
    )


def planning_issues(revision):
    from compliance.services.programs import baseline_readiness

    errors = []
    for risk in m.PlanningRisk.objects.filter(plan_revision=revision).select_related("linked_risk"):
        try:
            risk.validate_risk_register()
        except ValidationError as exc:
            errors.extend(exc.messages)
    if m.PlanningImprovementProposal.objects.filter(plan_revision=revision, disposition="PENDING").exists():
        errors.append("Reavalie as propostas de melhoria recebidas da revisão anterior.")
    for commitment in m.PlanningManagementCommitment.objects.filter(plan_revision=revision).select_related(
        "baseline", "action"
    ):
        try:
            commitment.full_clean()
        except ValidationError as exc:
            errors.extend(exc.messages)
        if commitment.baseline_id:
            for item in baseline_readiness(commitment.baseline, include_planning=False):
                parent_is_planned = (
                    item["label"] == "Revisão institucional ativa"
                    and m.PlanningManagementCommitment.objects.filter(
                        plan_revision=revision, baseline_id=commitment.baseline.parent_revision_id
                    ).exists()
                )
                if not item["ready"] and not parent_is_planned:
                    errors.append(f"{commitment.action.code}: {item['label']} — {item['guidance']}")
    return errors


def lock_management_definitions(revision):
    from compliance.models import BaselineRevision

    list(
        BaselineRevision.objects.select_for_update()
        .filter(planning_commitments__plan_revision=revision)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        m.ContinuityPlan.objects.select_for_update()
        .filter(planning_commitments__plan_revision=revision)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def approved_revision(revision, on_date):
    return (
        revision.state == "APPROVED"
        and revision.start_date <= on_date <= revision.end_date
        and revision.plan.current_revision_id == revision.pk
    )


def action_definition(action):
    return json_ready(
        {
            "action_id": action.pk,
            "revision_id": action.plan_revision_id,
            "title": action.title,
            "description": action.description,
            "owner_id": action.owner_id,
            "start": action.planned_start,
            "end": action.planned_end,
            "cost": action.estimated_cost,
            "commitments": [
                row
                for row in management_payload(action.plan_revision)["commitments"]
                if row["action_id"] == str(action.pk)
            ],
            "projects": sorted(str(pk) for pk in action.project_links.values_list("project_id", flat=True)),
            "risks": sorted(
                str(pk)
                for pk in set(action.governance_risks.values_list("pk", flat=True))
                | set(
                    action.plan_risks.filter(linked_risk__isnull=False).values_list(
                        "linked_risk_id", flat=True
                    )
                )
                | set(
                    action.plan_risks.filter(updates__linked_risk__isnull=False).values_list(
                        "updates__linked_risk_id", flat=True
                    )
                )
            ),
            "indicators": sorted(str(pk) for pk in action.linked_indicators.values_list("pk", flat=True)),
        }
    )


def action_authorized(action, *, on_date=None):
    today = timezone.localdate()
    on_date = on_date or today
    revision = action.plan_revision
    if not (action.planned_start <= on_date <= action.planned_end):
        return False
    if approved_revision(revision, today) and approved_revision(revision, on_date):
        return True
    if revision.state not in {"DRAFT", "RETURNED", "REVIEW"}:
        return False
    definition = action_definition(action)
    return any(
        auth.snapshot == definition
        for auth in action.execution_authorizations.filter(
            decision="APPROVED", regularize_by__gte=max(today, on_date)
        )
    )


def require_actions(actions, *, on_date=None):
    for action in actions.select_related("plan_revision__plan"):
        if action_authorized(action, on_date=on_date):
            return action
    raise ValidationError(
        "O início exige compromisso em plano aprovado e vigente ou autorização urgente válida. Regularize o planejamento."
    )


def action_coverage(action):
    if not action_authorized(action):
        return {
            "action_id": str(action.pk),
            "authorized": False,
            "reason": "Planejamento ou autorização vigente pendente.",
        }
    try:
        for commitment in action.management_commitments.select_related("baseline", "continuity_plan"):
            if commitment.baseline_id:
                require_baseline(commitment.baseline)
            else:
                require_continuity(commitment.continuity_plan)
    except ValidationError as exc:
        return {"action_id": str(action.pk), "authorized": False, "reason": " ".join(exc.messages)}
    return {"action_id": str(action.pk), "authorized": True, "reason": ""}


def require_baseline(baseline, *, on_date=None):
    commitments = m.PlanningManagementCommitment.objects.filter(baseline=baseline).select_related(
        "action__plan_revision__plan"
    )
    for commitment in commitments:
        action = commitment.action
        if not action_authorized(action, on_date=on_date):
            continue
        if action.plan_revision.state == "APPROVED":
            planned = (
                action.plan_revision.snapshot.get("restricted", {})
                .get("management", {})
                .get("commitments", [])
            )
            definition = baseline_definition(baseline)
            if not any(row.get("baseline") == definition for row in planned):
                continue
        return commitment
    raise ValidationError(
        "A linha de base exige configuração correspondente ao planejamento aprovado e vigente ou autorização urgente válida."
    )


def require_project(project):
    return require_actions(m.PlanningAction.objects.filter(project_links__project=project))


def require_continuity(plan, *, on_date=None):
    for commitment in plan.planning_commitments.select_related("action__plan_revision__plan"):
        if not action_authorized(commitment.action, on_date=on_date):
            continue
        revision = commitment.plan_revision
        if revision.state == "APPROVED":
            current = next(
                row["continuity"]
                for row in management_payload(revision)["commitments"]
                if row["id"] == str(commitment.pk)
            )
            if not any(
                row.get("continuity") == current
                for row in revision.snapshot.get("restricted", {})
                .get("management", {})
                .get("commitments", [])
            ):
                continue
        return commitment
    raise ValidationError(
        "O exercício exige compromisso de continuidade aprovado ou autorização urgente válida."
    )


def require_risk(risk):
    return require_actions(
        m.PlanningAction.objects.filter(
            Q(governance_risks=risk)
            | Q(plan_risks__linked_risk=risk)
            | Q(plan_risks__updates__linked_risk=risk)
        ).distinct()
    )


def require_indicator(indicator, *, monitoring_period=None):
    if monitoring_period is not None:
        from governance.services.planning import applicable_indicator_commitments

        revision = monitoring_period.plan_revision
        commitment = applicable_indicator_commitments(revision).filter(indicator=indicator).first()
        if (
            commitment is not None
            and monitoring_period.state in {"OPEN", "RETURNED", "REVIEW", "APPROVED"}
            and approved_revision(revision, monitoring_period.period_start)
            and approved_revision(revision, monitoring_period.period_end)
        ):
            return commitment
        raise ValidationError(
            "A medição exige compromisso em planejamento aprovado para o período acompanhado."
        )
    for commitment in m.PlanningIndicatorCommitment.objects.filter(indicator=indicator).select_related(
        "plan_revision__plan"
    ):
        if approved_revision(commitment.plan_revision, timezone.localdate()):
            return commitment
    return require_actions(m.PlanningAction.objects.filter(linked_indicators=indicator))


@transaction.atomic
def copy_catalog_controls(*, actor, revision, baseline, control_ids, rationale):
    from compliance.models import BaselineDirectControl, BaselineRevision, SCFControl
    from compliance.permissions import can_manage_program
    from compliance.services.programs import rebuild_baseline_controls
    from governance.services.planning import ensure_cycle_manager
    from governance.services.review_support import record_transition

    revision = m.ICTPlanRevision.objects.select_for_update().get(pk=revision.pk)
    baseline = BaselineRevision.objects.select_for_update().select_related("program").get(pk=baseline.pk)
    ensure_cycle_manager(actor, revision.plan.cycle)
    if not can_manage_program(actor, baseline.program):
        raise PermissionDenied("Você não pode elaborar a linha de base neste escopo.")
    if revision.state not in {"DRAFT", "RETURNED"} or baseline.state != "DRAFT":
        raise ValidationError("A cópia exige plano e linha de base em elaboração.")
    if not m.PlanningManagementCommitment.objects.filter(plan_revision=revision, baseline=baseline).exists():
        raise ValidationError("Vincule a linha de base a um compromisso desta revisão antes de copiar controles.")
    if not rationale.strip():
        raise ValidationError("Informe a justificativa de adoção dos controles.")
    selected = {str(pk) for pk in control_ids}
    controls = list(SCFControl.objects.filter(pk__in=selected, release_id=baseline.release_id))
    if not selected or {str(item.pk) for item in controls} != selected:
        raise ValidationError("Selecione controles da mesma versão SCF da linha de base.")
    created = 0
    for control in controls:
        _, added = BaselineDirectControl.objects.get_or_create(
            baseline=baseline, control=control, defaults={"rationale": rationale.strip()}
        )
        created += int(added)
    rebuild_baseline_controls(baseline)
    record_transition(
        revision,
        actor,
        "PLANNING_SCF_COPY",
        metadata={"baseline_id": str(baseline.pk), "controls": sorted(selected), "created": created},
    )
    return {"selected": len(selected), "created": created}


@transaction.atomic
def request_authorization(*, actor, action, justification, scope, regularize_by):
    from governance.services.planning import ensure_cycle_manager
    from governance.services.review_support import record_transition

    action = (
        m.PlanningAction.objects.select_for_update()
        .select_related("plan_revision__plan__cycle")
        .get(pk=action.pk)
    )
    ensure_cycle_manager(actor, action.plan_revision.plan.cycle)
    if action.plan_revision.state not in {"DRAFT", "RETURNED"}:
        raise ValidationError("A autorização urgente exige compromisso em rascunho.")
    item = m.PlanningExecutionAuthorization.objects.create(
        action=action,
        justification=justification,
        scope=scope,
        regularize_by=regularize_by,
        requested_by=actor,
        snapshot=action_definition(action),
    )
    record_transition(action, actor, "PLANNING_URGENCY_REQUEST", metadata={"authorization_id": str(item.pk)})
    return item


@transaction.atomic
def decide_authorization(*, actor, authorization, approve, reference, evidence_url):
    from governance.services.planning import _validate_decision_recorder
    from governance.services.review_support import record_transition

    item = (
        m.PlanningExecutionAuthorization.objects.select_for_update()
        .select_related("action__plan_revision__plan__cycle", "requested_by")
        .get(pk=authorization.pk)
    )
    cycle = item.action.plan_revision.plan.cycle
    _validate_decision_recorder(actor, item.requested_by, cycle, cycle.final_body)
    if item.decision != "PENDING":
        raise ValidationError("A autorização já foi deliberada.")
    if item.regularize_by < timezone.localdate() or item.snapshot != action_definition(item.action):
        raise ValidationError("A solicitação venceu ou o compromisso mudou. Registre nova solicitação.")
    if not reference.strip() or not evidence_url.strip():
        raise ValidationError("Informe referência e evidência da deliberação.")
    item.decision = "APPROVED" if approve else "REJECTED"
    item.recorded_by = actor
    item.reference = reference
    item.evidence_url = evidence_url
    item.decided_at = timezone.now()
    item.save()
    record_transition(
        item.action,
        actor,
        "PLANNING_URGENCY_DECISION",
        metadata={"authorization_id": str(item.pk), "decision": item.decision},
    )
    return item


def review_payload(period, *, restricted=True):
    reviews = period.management_reviews.select_related("action").prefetch_related("improvements")
    if not restricted:
        reviews = (
            reviews.exclude(action__visibility="RESTRICTED")
            .exclude(action__annex__visibility="RESTRICTED")
            .exclude(action__management_commitments__visibility="RESTRICTED")
        )
    return json_ready(
        [
            {
                "action_code": review.action.code,
                "analysis": review.analysis,
                "has_deviation": review.has_deviation,
                "disposition": review.disposition,
                "rationale": review.rationale,
                "improvements": list(
                    review.improvements.values(
                        "id", "description", "owner_id", "due_date", "task_id", "verification", "completed_at"
                    )
                ),
            }
            for review in reviews
        ]
    )


def monitoring_evidence(period, *, restricted=True):
    from compliance.models import ControlAssessment

    commitments = visible_content(
        m.PlanningManagementCommitment.objects.filter(plan_revision=period.plan_revision).select_related(
            "action", "baseline", "continuity_plan"
        ),
        restricted=restricted,
    )
    if not restricted:
        commitments = commitments.exclude(action__visibility="RESTRICTED").exclude(
            action__annex__visibility="RESTRICTED"
        )
    rows = []
    for item in commitments:
        assessments = []
        exercises = []
        if item.baseline_id:
            assessments = list(
                ControlAssessment.objects.filter(
                    campaign__baseline=item.baseline,
                    campaign__starts_on__lte=period.period_end,
                    campaign__due_date__gte=period.period_start,
                ).values(
                    "id", "program_control__control__code", "state", "result", "actual_maturity", "due_date"
                )
            )
        if item.continuity_plan_id:
            exercises = [
                {
                    "id": exercise.pk,
                    "scheduled_for": exercise.scheduled_for,
                    "outcome": exercise.outcome,
                    "findings": exercise.findings,
                    "corrective_actions": exercise.corrective_actions,
                    "action_due": exercise.action_due,
                    "met_rto": exercise.met_rto,
                    "met_rpo": exercise.met_rpo,
                }
                for exercise in item.continuity_plan.exercises.select_related(
                    "plan__service", "plan__process"
                ).filter(scheduled_for__range=(period.period_start, period.period_end))
            ]
        rows.append(
            {
                "action_id": str(item.action_id),
                "action_code": item.action.code,
                "assessments": assessments,
                "exercises": exercises,
                "continuity_plan_id": item.continuity_plan_id,
            }
        )
    return json_ready(rows)


def validate_monitoring(period):
    from compliance.models import AssessmentState, ConformityResult

    for update in period.risk_updates.select_related("risk", "linked_risk"):
        update.validate_risk_register()

    required = m.PlanningAction.objects.filter(
        plan_revision=period.plan_revision, management_commitments__isnull=False
    ).distinct()
    if required.exclude(pk__in=period.management_reviews.values("action_id")).exists():
        raise ValidationError("Registre a análise PDCA de todos os compromissos de controles e continuidade.")
    for review in period.management_reviews.all():
        if not review.disposition or not review.rationale.strip():
            raise ValidationError("Toda análise PDCA exige decisão e justificativa.")
        if review.disposition in {"CORRECT", "REPLAN"} and not review.improvements.exists():
            raise ValidationError("Correções e replanejamentos exigem providência com responsável e prazo.")
    for update in period.action_updates.filter(status="AT_RISK"):
        if not period.management_reviews.filter(action=update.action, has_deviation=True).exists():
            raise ValidationError(f"Registre a destinação do desvio da ação {update.action.code}.")
    for row in monitoring_evidence(period):
        failed = any(
            item["state"] == AssessmentState.APPROVED
            and item["result"] in {ConformityResult.NONCONFORMING, ConformityResult.PARTIAL}
            for item in row["assessments"]
        )
        failed = failed or any(
            item["outcome"] in {"PARTIAL", "FAILED"}
            or (item["outcome"] == "SUCCESS" and (item["met_rto"] is False or item["met_rpo"] is False))
            for item in row["exercises"]
        )
        if (
            failed
            and not period.management_reviews.filter(action_id=row["action_id"], has_deviation=True).exists()
        ):
            raise ValidationError(
                f"Registre a destinação dos resultados insatisfatórios de {row['action_code']}."
            )


@transaction.atomic
def verify_improvement(*, actor, improvement, verification):
    from governance.services.planning import ensure_cycle_monitor
    from governance.services.review_support import record_transition

    item = (
        m.PlanningImprovement.objects.select_for_update()
        .select_related("review__period__plan_revision__plan__cycle")
        .get(pk=improvement.pk)
    )
    ensure_cycle_monitor(actor, item.review.period.plan_revision.plan.cycle)
    if item.review.period.state != "APPROVED":
        raise ValidationError("A verificação exige deliberação aprovada do acompanhamento.")
    item.verification = verification.strip()
    item.verified_by = actor
    item.completed_at = timezone.now()
    item.save()
    record_transition(item, actor, "PLANNING_IMPROVEMENT_VERIFIED")
    return item


def schedule_authorization_alerts():
    from governance.services.planning import notify

    today = timezone.localdate()
    count = 0
    for item in m.PlanningExecutionAuthorization.objects.filter(
        decision="APPROVED", regularize_by__lte=today
    ).select_related("action__plan_revision__plan__cycle__final_body", "requested_by", "recorded_by"):
        if approved_revision(item.action.plan_revision, today):
            continue
        cycle = item.action.plan_revision.plan.cycle
        for recipient in {
            cycle.owner,
            item.action.owner,
            item.requested_by,
            item.recorded_by,
            cycle.final_body.chair,
        }:
            if recipient:
                notify(
                    recipient,
                    key=f"planning-urgency-expired:{item.pk}:{today}",
                    title=f"Regularização de planejamento: {item.action.code}",
                    message=f"Prazo de regularização: {item.regularize_by:%d/%m/%Y}. Novos inícios dependem de autorização vigente.",
                    link=reverse("management:planning-pdca", args=[item.action.plan_revision_id]),
                )
        count += 1
    return count


def baseline_references(baseline, user):
    from governance.services.planning import can_view_cycle, scoped_planning_cycles

    items = baseline.planning_commitments.filter(
        plan_revision__plan__cycle__in=scoped_planning_cycles(user)
    ).select_related("plan_revision__plan__cycle", "action__annex")
    return [
        item
        for item in items
        if can_view_cycle(user, item.plan_revision.plan.cycle, restricted=True)
        or (
            item.visibility != "RESTRICTED"
            and item.action.visibility != "RESTRICTED"
            and (not item.action.annex_id or item.action.annex.visibility != "RESTRICTED")
        )
    ]


def governance_attention(user, *, cycles, today=None):
    from governance.services.planning import can_view_cycle

    today = today or timezone.localdate()
    cycles = list(cycles)
    if not cycles:
        return []
    cycle_ids = [cycle.pk for cycle in cycles]
    restricted_ids = [cycle.pk for cycle in cycles if can_view_cycle(user, cycle, restricted=True)]
    revisions = m.ICTPlanRevision.objects.filter(
        plan__cycle_id__in=cycle_ids, state__in=["DRAFT", "REVIEW", "RETURNED", "APPROVED"]
    )
    actions = m.PlanningAction.objects.filter(plan_revision__in=revisions)
    internal_actions = (
        actions.exclude(visibility="RESTRICTED")
        .exclude(annex__visibility="RESTRICTED")
        .exclude(management_commitments__visibility="RESTRICTED")
    )
    actions = actions.filter(Q(plan_revision__plan__cycle_id__in=restricted_ids) | Q(pk__in=internal_actions))
    pending_filter = Q(decision="PENDING")
    expired_filter = Q(decision="APPROVED", regularize_by__lt=today) & ~Q(
        action__plan_revision__state="APPROVED"
    )
    authorizations = {
        row["action__plan_revision_id"]: row
        for row in m.PlanningExecutionAuthorization.objects.filter(action__in=actions)
        .filter(pending_filter | expired_filter)
        .order_by()
        .values("action__plan_revision_id")
        .annotate(
            pending=Count("pk", filter=pending_filter),
            expired=Count("pk", filter=expired_filter),
            due_date=Min("regularize_by"),
        )
    }
    improvements = {
        row["review__action__plan_revision_id"]: row
        for row in m.PlanningImprovement.objects.filter(review__action__in=actions, completed_at__isnull=True)
        .order_by()
        .values("review__action__plan_revision_id")
        .annotate(improvements=Count("pk"), due_date=Min("due_date"))
    }
    cycle_by_id = {cycle.pk: cycle for cycle in cycles}
    rows = []
    for revision in revisions.filter(pk__in=authorizations.keys() | improvements.keys()).select_related(
        "plan"
    ):
        authorization = authorizations.get(revision.pk, {})
        improvement = improvements.get(revision.pk, {})
        dates = [item["due_date"] for item in (authorization, improvement) if item.get("due_date")]
        # Keep the already authorized and prefetched cycle for scope labels and navigation.
        revision.plan.cycle = cycle_by_id[revision.plan.cycle_id]
        rows.append(
            {
                "revision": revision,
                "pending": authorization.get("pending", 0),
                "expired": authorization.get("expired", 0),
                "improvements": improvement.get("improvements", 0),
                "due_date": min(dates) if dates else None,
            }
        )
    return rows
