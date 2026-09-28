"""Measured facts about a supplier for a period, shown next to the evaluator's scores."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal

from core.permissions import scope_queryset
from governance.models import (
    ContractObligation,
    ContractPerformanceReview,
    MeasurementResult,
    MeasurementState,
    ObligationStatus,
)


def supplier_period_evidence(evaluation, user) -> dict:
    """Approved contract reviews and obligations of the supplier's contracts in the evaluation period.

    Limited to the contracts the user may see, and to the evaluated contract when one is set.
    """
    contracts = scope_queryset(evaluation.supplier.contracts.all(), user)
    if evaluation.contract_id:
        contracts = contracts.filter(pk=evaluation.contract_id)
    start, end = evaluation.period_start, evaluation.period_end
    reviews = list(
        ContractPerformanceReview.objects.filter(
            contract__in=contracts, state=MeasurementState.APPROVED, reference_month__range=(start, end)
        )
        .select_related("contract")
        .prefetch_related("measurements__indicator")
        .order_by("reference_month")
    )
    results = Counter()
    deductions = Decimal("0")
    for review in reviews:
        rows = review.deduction_rows()
        deductions += review.total_deduction(rows)
        results.update(measurement.result for measurement in review.measurements.all())
    obligations = ContractObligation.objects.filter(contract__in=contracts, due_date__range=(start, end))
    obligation_counts = Counter(obligations.values_list("status", flat=True))
    labels = dict(MeasurementResult.choices)
    return {
        "reviews": reviews,
        "results": [(labels[key], results[key]) for key in MeasurementResult.values if results[key]],
        "measured": sum(results.values()),
        "met": results[MeasurementResult.MET],
        "deductions": deductions,
        "obligations_total": sum(obligation_counts.values()),
        "obligations_compliant": obligation_counts[ObligationStatus.COMPLIANT],
        "noncompliant_obligations": list(
            obligations.filter(status=ObligationStatus.NONCOMPLIANT).select_related("contract")[:10]
        ),
    }
