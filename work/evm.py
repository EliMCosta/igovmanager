"""Earned value management over the costs registered per delivery or work package."""

from datetime import date
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .permissions import task_queryset_for_user
from .project_services import WorkCalendar


def _planned_fraction(calendar, start, end, status_date):
    if not start or not end or status_date < start:
        return 0.0
    if status_date >= end:
        return 1.0
    return calendar.duration(start, status_date) / max(calendar.duration(start, end), 1)


def earned_value(project, actor, rows, *, status_date=None):
    """PV, EV and AC with their indices at the status date, or None without estimated costs.

    Each package's budget is planned over its leaf tasks' dates in the latest baseline (current
    dates for tasks added after it), weighted by estimated hours, and earned by its rolled-up
    progress, which already counts partly complete work."""
    status_date = status_date or timezone.localdate()
    costs = {
        str(item["delivery_id"]): item
        for item in project.costs.filter(delivery__in=task_queryset_for_user(actor))
        .values("delivery_id")
        .annotate(estimated=Sum("estimated"), actual=Sum("actual"))
    }
    if not costs or not any(item["estimated"] for item in costs.values()):
        return None
    baseline = project.schedule_baselines.order_by("-created_at").first()
    planned = {
        row["id"]: (row["start"], row["end"]) for row in (baseline.snapshot["tasks"] if baseline else [])
    }
    by_id = {row["id"]: row for row in rows}
    children = {}
    for row in rows:
        children.setdefault(row["parent"], []).append(row)
    calendar = WorkCalendar(project)

    def dates(row):
        start, end = planned.get(row["id"], (row["start"], row["end"]))
        return (date.fromisoformat(start) if start else None, date.fromisoformat(end) if end else None)

    def leaves(row):
        pending, found = list(children.get(row["id"], [])), []
        while pending:
            item = pending.pop()
            if item["status"] == "CANCELLED":
                continue
            if children.get(item["id"]):
                pending.extend(children[item["id"]])
            elif item["type"] == "ACTIVITY":
                found.append(item)
        return found

    budget = planned_value = earned = actual = Decimal(0)
    for package_id, cost in costs.items():
        package = by_id.get(package_id)
        if package is None:
            continue
        estimated, spent = cost["estimated"] or Decimal(0), cost["actual"] or Decimal(0)
        budget += estimated
        actual += spent
        work = leaves(package) or [package]
        # Match leaf_done_share: missing and zero estimates weigh the average positive estimate.
        estimates = [row["estimated_hours"] for row in work if row.get("estimated_hours")]
        default_weight = sum(estimates) / len(estimates) if estimates else 1
        weights = [row.get("estimated_hours") or default_weight for row in work]
        share = sum(
            weight * _planned_fraction(calendar, *dates(row), status_date)
            for weight, row in zip(weights, work, strict=True)
        ) / sum(weights)
        planned_value += estimated * Decimal(str(round(share, 6)))
        earned += estimated * Decimal(package["progress"]) / 100
    if budget == 0:
        return None

    CENT = Decimal("0.01")

    def ratio(numerator, denominator):
        return round(numerator / denominator, 2) if denominator else None

    cpi = ratio(earned, actual)
    estimate_at_completion = (budget * actual / earned).quantize(CENT) if earned and actual else None
    budget_display = budget.quantize(CENT)
    return {
        "status_date": status_date,
        "baseline": baseline,
        "budget": budget_display,
        "planned_value": planned_value.quantize(CENT),
        "earned_value": earned.quantize(CENT),
        "actual_cost": actual.quantize(CENT),
        "schedule_variance": (earned - planned_value).quantize(CENT),
        "cost_variance": (earned - actual).quantize(CENT),
        "spi": ratio(earned, planned_value),
        "cpi": cpi,
        "estimate_at_completion": estimate_at_completion,
        "variance_at_completion": (budget_display - estimate_at_completion).quantize(CENT)
        if estimate_at_completion is not None
        else None,
    }
