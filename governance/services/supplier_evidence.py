"""Measured facts about a supplier for a period, shown next to the evaluator's scores."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal

from django.db.models import Case, OuterRef, Subquery, When

from core.models import CapabilityCode
from core.permissions import has_action_capability, scope_queryset, unit_tree
from governance.models import (
    ContractObligation,
    ContractPerformanceReview,
    EvaluationState,
    MeasurementResult,
    MeasurementState,
    ObligationStatus,
    SupplierEvaluation,
)
from governance.services.oversight import visible_contract_reviews


def latest_approved_evaluations(queryset):
    latest = SupplierEvaluation.objects.filter(
        supplier_id=OuterRef("supplier_id"), unit_id=OuterRef("unit_id"), state=EvaluationState.APPROVED
    ).order_by("-period_end", "-approved_at", "-pk")
    return queryset.filter(
        state=EvaluationState.APPROVED,
        pk=Case(
            When(contract__isnull=True, then=Subquery(latest.filter(contract__isnull=True).values("pk")[:1])),
            default=Subquery(latest.filter(contract_id=OuterRef("contract_id")).values("pk")[:1]),
        ),
    )


def supplier_period_evidence(evaluation, user) -> dict:
    """Approved monitoring records and obligations of the supplier's contracts in the evaluation period.

    Limited to the contracts (and review measurements) the user may see, and to the evaluated
    contract when one is set. The evaluator, and whoever manages evaluations in the unit, still
    get the aggregates of the evaluation unit's contracts without contract read access, but no
    contract detail.
    """
    contracts = scope_queryset(evaluation.supplier.contracts.all(), user)
    if evaluation.contract_id:
        contracts = contracts.filter(pk=evaluation.contract_id)
    elif evaluation.unit_id:
        contracts = contracts.filter(unit_id__in=unit_tree().descendant_ids([evaluation.unit_id]))
    else:
        contracts = contracts.none()
    visible_units = {str(unit_id) for unit_id in contracts.values_list("unit_id", flat=True)}
    unit_scope = str(evaluation.unit_id) if evaluation.unit_id else ""
    aggregates_only = not visible_units and (
        evaluation.evaluator_id == user.pk
        or getattr(evaluation, "reviewer_id", None) == user.pk
        or (
            bool(evaluation.unit_id)
            and (
                has_action_capability(
                    user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "update", unit_id=unit_scope
                )
                or has_action_capability(
                    user, CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW, "review", unit_id=unit_scope
                )
                or has_action_capability(
                    user, CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW, "approve", unit_id=unit_scope
                )
            )
        )
    )
    if aggregates_only:
        # Only the evaluation unit's own contracts (and its subunits'), never another unit's.
        if evaluation.unit_id:
            contracts = evaluation.supplier.contracts.filter(
                unit_id__in=unit_tree().descendant_ids([evaluation.unit_id])
            )
            if evaluation.contract_id:
                contracts = contracts.filter(pk=evaluation.contract_id)
        else:
            contracts = evaluation.supplier.contracts.none()
    start, end = evaluation.period_start, evaluation.period_end
    reviews = ContractPerformanceReview.objects.filter(
        contract__in=contracts, state=MeasurementState.APPROVED, period_start__lte=end, period_end__gte=start
    )
    if not aggregates_only:
        reviews = visible_contract_reviews(reviews, user, visible_units)
    reviews = list(
        reviews.select_related("contract").prefetch_related("measurements__indicator").order_by("period_end")
    )
    results = Counter()
    deductions = Decimal("0")
    for review in reviews:
        # Approved reviews keep the deduction frozen at approval, whatever the bands say today.
        deductions += review.calculated_deduction_amount or Decimal("0")
        results.update(measurement.result for measurement in review.measurements.all())
    obligations = ContractObligation.objects.filter(
        contract__in=contracts, due_date__range=(start, end)
    ).exclude(status=ObligationStatus.WAIVED)
    obligation_counts = Counter(obligations.values_list("status", flat=True))
    labels = dict(MeasurementResult.choices)
    return {
        "contracts_visible": bool(visible_units),
        "aggregates_only": aggregates_only,
        "reviews": [] if aggregates_only else reviews,
        "results": [(labels[key], results[key]) for key in MeasurementResult.values if results[key]],
        "measured": sum(results.values()),
        "met": results[MeasurementResult.MET],
        "deductions": deductions,
        "obligations_total": sum(obligation_counts.values()),
        "obligations_compliant": obligation_counts[ObligationStatus.COMPLIANT],
        "noncompliant_obligations": []
        if aggregates_only
        else list(obligations.filter(status=ObligationStatus.NONCOMPLIANT).select_related("contract")[:10]),
    }
