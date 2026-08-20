from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.permissions import scope_queryset
from governance.models import (
    AcceptanceRecommendation,
    ChangeAssessment,
    ChangeStatus,
    ContinuityPlan,
    ContinuityPlanStatus,
    ContractPerformanceReview,
    Criticality,
    EvaluationState,
    IndicatorMeasurement,
    MeasurementState,
    NodeKind,
    SupplierEvaluation,
    TopologyReachability,
)
from governance.services.topology import impacted_business_services, impacted_it_processes

CRITICALITY_SCORE = {
    Criticality.LOW: 1,
    Criticality.MEDIUM: 2,
    Criticality.HIGH: 4,
    Criticality.CRITICAL: 5,
}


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
def assess_change(change: ChangeAssessment, actor) -> ChangeAssessment:
    change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
    if change.status not in {ChangeStatus.DRAFT, ChangeStatus.ASSESSED}:
        raise ValidationError("Somente uma mudança em rascunho ou avaliada pode ser reavaliada.")
    targets = list(change.target_nodes.select_related("service", "process", "contract", "supplier"))
    if not targets:
        raise ValidationError("Selecione ao menos um processo, componente, serviço ou contrato afetado.")
    if any(node.unit_id and node.unit_id != change.unit_id for node in targets):
        raise ValidationError("Todos os alvos com unidade definida devem pertencer à unidade da mudança.")

    from governance.services.topology import scoped_topology_nodes

    visible_nodes = scoped_topology_nodes(actor)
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
            "decision_by",
            "decision_at",
            "decision_notes",
            "updated_at",
        ]
    )
    return change


@transaction.atomic
def decide_change(change: ChangeAssessment, actor, *, approve: bool, notes: str) -> ChangeAssessment:
    change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
    if change.status != ChangeStatus.ASSESSED:
        raise ValidationError("Somente uma mudança avaliada pode receber decisão.")
    if actor.pk in {change.requester_id, change.assessed_by_id}:
        raise ValidationError("O solicitante ou avaliador não pode decidir a própria mudança.")
    if not notes.strip():
        raise ValidationError("Registre a justificativa da decisão.")
    change.status = ChangeStatus.APPROVED if approve else ChangeStatus.REJECTED
    change.decision_by = actor
    change.decision_at = timezone.now()
    change.decision_notes = notes.strip()
    change.save(update_fields=["status", "decision_by", "decision_at", "decision_notes", "updated_at"])
    return change


@transaction.atomic
def approve_measurement(measurement: IndicatorMeasurement, actor) -> IndicatorMeasurement:
    measurement = IndicatorMeasurement.objects.select_for_update().get(pk=measurement.pk)
    if measurement.state != MeasurementState.DRAFT:
        raise ValidationError("A medição já foi aprovada.")
    if measurement.measured_by_id == actor.pk:
        raise ValidationError("Quem registra a medição não pode aprová-la.")
    measurement.state = MeasurementState.APPROVED
    measurement.approved_by = actor
    measurement.approved_at = timezone.now()
    measurement.full_clean()
    measurement.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    return measurement


@transaction.atomic
def approve_contract_review(review: ContractPerformanceReview, actor) -> ContractPerformanceReview:
    review = ContractPerformanceReview.objects.select_for_update().get(pk=review.pk)
    if review.state != MeasurementState.DRAFT:
        raise ValidationError("A fiscalização já foi aprovada.")
    if review.prepared_by_id == actor.pk:
        raise ValidationError("Quem prepara a fiscalização não pode aprová-la.")
    measurements = list(review.measurements.select_related("indicator", "approved_by"))
    if any(item.state != MeasurementState.APPROVED for item in measurements):
        raise ValidationError("Todas as medições vinculadas devem estar aprovadas.")
    if any(item.indicator.contract_id != review.contract_id for item in measurements):
        raise ValidationError("Todas as medições devem pertencer a indicadores deste contrato.")
    deduction = sum((item.deduction_amount for item in measurements), start=0)
    if deduction > review.gross_amount:
        raise ValidationError("A soma das glosas não pode superar o valor bruto.")
    if deduction and review.recommendation == AcceptanceRecommendation.ACCEPT:
        raise ValidationError("Uma fiscalização com glosa não pode recomendar aceite integral.")
    if not deduction and review.recommendation == AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION:
        raise ValidationError("A recomendação de aceite com glosa exige uma glosa apurada.")
    review.deduction_amount = deduction
    review.evidence_snapshot = {
        "captured_at": timezone.now().isoformat(),
        "measurements": [
            {
                "id": str(item.pk),
                "indicator_code": item.indicator.code,
                "period_start": item.period_start.isoformat(),
                "period_end": item.period_end.isoformat(),
                "actual_value": str(item.actual_value),
                "result": item.result,
                "deduction_amount": str(item.deduction_amount),
                "evidence_url": item.evidence_url,
                "source_reference": item.source_reference,
            }
            for item in measurements
        ],
        "gross_amount": str(review.gross_amount),
        "deduction_amount": str(deduction),
        "accepted_amount": str(review.accepted_amount),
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
    return review


@transaction.atomic
def approve_continuity_plan(plan: ContinuityPlan, actor) -> ContinuityPlan:
    plan = ContinuityPlan.objects.select_for_update().get(pk=plan.pk)
    if plan.status not in {ContinuityPlanStatus.DRAFT, ContinuityPlanStatus.REVIEW_REQUIRED}:
        raise ValidationError("Somente planos em rascunho ou revisão podem ser aprovados.")
    if plan.owner_id == actor.pk:
        raise ValidationError("O responsável pelo plano não pode aprová-lo.")
    plan.status = ContinuityPlanStatus.APPROVED
    plan.approved_by = actor
    plan.approved_at = timezone.now()
    plan.last_review = timezone.localdate()
    plan.full_clean()
    plan.save(update_fields=["status", "approved_by", "approved_at", "last_review", "updated_at"])
    return plan


@transaction.atomic
def approve_supplier_evaluation(evaluation: SupplierEvaluation, actor) -> SupplierEvaluation:
    evaluation = SupplierEvaluation.objects.select_for_update().get(pk=evaluation.pk)
    if evaluation.state != EvaluationState.DRAFT:
        raise ValidationError("A avaliação já foi aprovada.")
    if evaluation.evaluator_id == actor.pk:
        raise ValidationError("Quem avalia o fornecedor não pode aprovar a própria avaliação.")
    evaluation.state = EvaluationState.APPROVED
    evaluation.approved_by = actor
    evaluation.approved_at = timezone.now()
    evaluation.full_clean()
    evaluation.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    return evaluation
