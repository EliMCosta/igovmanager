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
from governance.services.oversight import visible_contract_reviews


def supplier_period_evidence(evaluation, user) -> dict:
    """Approved contract reviews and obligations of the supplier's contracts in the evaluation period.

    Limited to the contracts (and review measurements) the user may see, and to the evaluated
    contract when one is set.
    """
    contracts = scope_queryset(evaluation.supplier.contracts.all(), user)
    if evaluation.contract_id:
        contracts = contracts.filter(pk=evaluation.contract_id)
    visible_units = {str(unit_id) for unit_id in contracts.values_list("unit_id", flat=True)}
    start, end = evaluation.period_start, evaluation.period_end
    # reference_month is the first day of the month: a period starting mid-month includes it.
    reviews = list(
        visible_contract_reviews(
            ContractPerformanceReview.objects.filter(
                contract__in=contracts,
                state=MeasurementState.APPROVED,
                reference_month__gte=start.replace(day=1),
                reference_month__lte=end,
            ),
            user,
            visible_units,
        )
        .select_related("contract")
        .prefetch_related("measurements__indicator")
        .order_by("reference_month")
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
