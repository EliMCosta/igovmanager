from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from functools import cache
from urllib.parse import urlencode, urlsplit

from django.db.models import (
    Avg,
    Case,
    Count,
    DateField,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext, npgettext

from compliance.models import (
    CLOSED_ASSESSMENT_STATES,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ControlAssessment,
    ExternalAuditDiligenceStatus,
    FindingSeverity,
)
from compliance.permissions import scoped_external_audit_engagements
from compliance.services.dashboard import compliance_chart, compliance_posture
from core.jobs import visible_jobs
from core.models import CapabilityCode, JobStatus
from core.module_access import current_availability
from core.navigation import (
    ITEMS,
    OVERVIEW_SECTIONS,
    ROUTES,
    SECTION_ICONS,
    SECTIONS,
    can_read_navigation,
    navigation_readable,
    route_read_key,
    user_allows,
)
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    CapabilityGrants,
    UnitTree,
    has_action_capability,
)
from core.unit_scope import (
    apply_analysis_scope,
    available_management_units,
    collection_scope,
    unit_scope_query,
)
from governance.models import (
    CONTRACT_EFFECTIVE_STATUSES,
    CONTRACT_EXPIRED_STATUS,
    ChangeAssessment,
    ChangeStatus,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractObligation,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    DecisionStatus,
    EvaluationState,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    GRCReport,
    GuidingDocumentRevisionState,
    ICTPlan,
    ITProcess,
    Lifecycle,
    MeasurementResult,
    ObjectiveStatus,
    ObligationStatus,
    PerformanceIndicator,
    PlanningScope,
    PublicationState,
    RenewalState,
    RiskPolicy,
    RiskStatus,
    Service,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyReachability,
    contract_effective_status,
)
from governance.services.attention import (
    ATTENTION_HORIZON_DAYS,
    RECENT_EXPIRY_DAYS,
    _dashboard_findings,
    _DashboardAccess,
    _finding_priority_details,
    _high_risk_level,
    _present_priorities,
    _priority_item,
    _priority_sort,
    _resolve_unit,
    _risk_policy_thresholds,
    _scoped,
    _scoped_guiding_documents,
    _with_contract_renewal_state,
    _with_indicator_result,
)
from governance.services.contracts import suppliers_for_units
from governance.services.objectives import objective_dashboard_summary
from governance.services.pdca import governance_attention
from governance.services.planning import planning_cycles_in_attention
from governance.services.planning_access import planning_cycles_for_units
from governance.services.planning_workspace import execution_panel as planning_execution_panel

SCOPE_PRIORITY_LIMIT = 12


CHART_COLORS = {
    "success": "var(--dashboard-success)",
    "warning": "var(--dashboard-warning)",
    "danger": "var(--dashboard-danger)",
    "info": "var(--dashboard-info)",
    "neutral": "var(--dashboard-neutral)",
}


CONTRACT_ACTION_STATES = (
    RenewalState.START,
    RenewalState.URGENT,
    RenewalState.EXPIRED,
    RenewalState.NO_DATE,
)


def _filtered_url(route_name: str, **filters) -> str:
    query = urlencode({key: value for key, value in filters.items() if value is not None})
    url = reverse(route_name)
    return f"{url}?{query}" if query else url


def _segments(definitions: list[tuple[str, str, int, str]]) -> list[dict]:
    total = sum(count for _, _, count, _ in definitions)
    return [
        {
            "key": key,
            "label": label,
            "count": count,
            "tone": tone,
            "percent": round(count * 100 / total, 1) if total else 0,
        }
        for key, label, count, tone in definitions
    ]


def _donut_style(segments: list[dict]) -> str:
    if not sum(item["count"] for item in segments):
        return "background: var(--gov-bg-strong)"
    stops = []
    current = Decimal("0")
    for item in segments:
        start = current
        current += Decimal(str(item["percent"]))
        stops.append(f"{CHART_COLORS[item['tone']]} {start}% {min(current, Decimal('100'))}%")
    if current < 100:
        stops.append(f"{CHART_COLORS['neutral']} {current}% 100%")
    return "background: conic-gradient({value0})".format(value0=f"{', '.join(stops)}")


def _donut_chart(
    segments: list[dict], *, url: str, title: str, eyebrow: str, center: Callable[[int], str], empty: str
) -> dict:
    total = sum(item["count"] for item in segments)
    return {
        "title": title,
        "eyebrow": eyebrow,
        # The noun under the total agrees with it: "1 decision", "3 decisions".
        "center": center(total),
        "empty": empty,
        "total": total,
        "segments": segments,
        "style": _donut_style(segments),
        "url": url,
    }


def _status_donut(counts, choices, tones: dict, *, route: str, parameter: str, **labels) -> dict:
    """Donut of one record type by status; each slice opens the list filtered to it."""
    segments = _segments([(value, label, counts.get(value, 0), tones[value]) for value, label in choices])
    for segment in segments:
        segment["url"] = _filtered_url(route, **{parameter: segment["key"]})
    return _donut_chart(segments, url=_filtered_url(route, **{parameter: ""}), **labels)


def _balanced_priorities(items: list[dict], *, limit: int, per_domain: int = 2) -> list[dict]:
    # The viewer's own decisions come first, their decision lists before single records: balancing
    # the domains must never drop them.
    selected = sorted(
        (item for item in items if item.get("group") == "review"),
        key=lambda item: (item.get("kind") != "decision-list", _priority_sort(item)),
    )[:limit]
    selected_keys = {item["_key"] for item in selected}
    if len(selected) == limit:
        return selected
    ordered = sorted((item for item in items if item["_key"] not in selected_keys), key=_priority_sort)
    seen_keys = set()
    items_by_domain = defaultdict(list)
    for item in ordered:
        if item["_key"] in seen_keys:
            continue
        seen_keys.add(item["_key"])
        items_by_domain[item["domain"]].append(item)

    for index in range(per_domain):
        round_items = [
            domain_items[index] for domain_items in items_by_domain.values() if len(domain_items) > index
        ]
        for item in sorted(round_items, key=_priority_sort):
            selected.append(item)
            selected_keys.add(item["_key"])
            if len(selected) == limit:
                return selected
    for item in ordered:
        if item["_key"] in selected_keys:
            continue
        selected.append(item)
        selected_keys.add(item["_key"])
        if len(selected) == limit:
            break
    return selected


def _bounded_records(
    queryset,
    priority_filter: Q,
    *,
    ordering: tuple,
) -> list:
    return list(queryset.filter(priority_filter).order_by(*ordering)[:SCOPE_PRIORITY_LIMIT])


def _critical_contracts_requiring_action(queryset, *, services):
    critical_service_ids = (
        services.filter(
            lifecycle=Lifecycle.ACTIVE,
            criticality=Criticality.CRITICAL,
        )
        .order_by()
        .values("pk")
    )
    supports_critical_service = TopologyReachability.objects.filter(
        ancestor__service_id__in=critical_service_ids,
        descendant__contract_id=OuterRef("pk"),
    )
    return (
        queryset.exclude(
            Q(renewal_decision=ContractRenewalDecision.RENEW) | Q(renewal_started_at__isnull=False)
        )
        .annotate(_dashboard_supports_critical_service=Exists(supports_critical_service))
        .filter(
            _dashboard_supports_critical_service=True,
            _dashboard_renewal_state__in=CONTRACT_ACTION_STATES,
        )
    )


def _unit_key(unit_id) -> str | None:
    return str(unit_id) if unit_id else None


def _unit_totals(queryset, **aggregates) -> tuple[dict, dict]:
    """One grouped query: each aggregate's total and its non-zero values by unit."""
    totals = dict.fromkeys(aggregates, 0)
    by_unit = {name: Counter() for name in aggregates}
    # Prefixed names cannot clash with model fields such as ``active``.
    rows = (
        queryset.order_by()
        .values("unit_id")
        .annotate(**{f"_by_unit_{name}": value for name, value in aggregates.items()})
    )
    for row in rows:
        for name in aggregates:
            if count := row[f"_by_unit_{name}"]:
                totals[name] += count
                by_unit[name][_unit_key(row["unit_id"])] += count
    return totals, by_unit


def _breakdown_rows(unit_rows, selected_id: str = "") -> list[dict]:
    """Rows of the "By unit" table in tree order, from (pk, parent_id, code, name) rows.

    Organizational records, the analyzed unit's own records and one row per
    child subtree. Without a selection, the analyzed unit is the only top of
    the user's units; several tops get one row each.
    """
    labels = {str(pk): f"{code} — {name}" for pk, _, code, name in unit_rows}
    tree = UnitTree((pk, parent_id) for pk, parent_id, *_ in unit_rows)
    tops = [str(pk) for pk, parent_id, *_ in unit_rows if str(parent_id) not in labels]
    parent = selected_id or (tops[0] if len(tops) == 1 else "")
    rows = [{"label": gettext("Organizational"), "unit_ids": {None}, "unit": ""}]
    if parent:
        own = gettext("{value0} (own records)").format(value0=labels[parent])
        rows.append({"label": own, "unit_ids": {parent}, "unit": ""})
    return rows + [
        {"label": labels[child], "unit_ids": tree.descendant_ids([child]), "unit": child}
        for child in (tree.children.get(parent, []) if parent else tops)
    ]


def _unit_breakdown(kpis, rows) -> dict | None:
    """The cards' counts per row; None unless a child row has counts beside another row.

    A leaf unit has no child rows, so its users never see the table.
    """
    columns = [
        (kpi["label"], kpi.pop("by_unit"), kpi.pop("by_unit_note", "")) for kpi in kpis if "by_unit" in kpi
    ]
    if not columns or not any(row["unit"] for row in rows):
        return None
    owner = {unit_id: index for index, row in enumerate(rows) for unit_id in row["unit_ids"]}
    values = [[0] * len(columns) for _ in rows]
    for column, (_, by_unit, _) in enumerate(columns):
        # A callable column costs a query, spent only when the table can show.
        for unit_id, count in (by_unit() if callable(by_unit) else by_unit).items():
            if unit_id in owner:
                values[owner[unit_id]][column] += count
    labels = [label for label, _, _ in columns]
    body = [
        {**row, "cells": list(zip(labels, counts, strict=True))}
        for row, counts in zip(rows, values, strict=True)
        if any(counts)
    ]
    if len(body) < 2 or not any(row["unit"] for row in body):
        return None
    return {
        "columns": labels,
        "rows": body,
        "notes": [note for _, _, note in columns if note],
    }


def _decision_overview(*, horizon, resource_unit_ids, selected_unit, today):
    """Open and overdue governance decisions, by unit, and the ones due soon."""
    decision_queryset = _scoped(
        GovernanceDecision.objects.all(),
        selected_unit,
        resource_unit_ids(CapabilityCode.GOVERNANCE_MANAGE),
    )
    open_decision_filter = ~Q(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
    decision_priority_filter = open_decision_filter & Q(due_date__lte=horizon)
    decision_metrics, decisions_by_unit = _unit_totals(
        decision_queryset,
        open=Count("pk", filter=open_decision_filter),
        overdue=Count("pk", filter=open_decision_filter & Q(due_date__lt=today)),
    )
    decisions_open = decision_metrics["open"]
    decisions_overdue = decision_metrics["overdue"]
    decisions = (
        _bounded_records(
            decision_queryset.select_related("unit", "owner", "decision_body"),
            decision_priority_filter,
            ordering=(F("due_date").asc(nulls_last=True), "reference", "title"),
        )
        if decisions_open
        else []
    )
    return decision_queryset, decisions, decisions_by_unit, decisions_open, decisions_overdue


def _risk_overview(*, high_threshold, resource_unit_ids, selected_unit, today):
    """Open risks on the probability/impact grid and the high ones, by unit."""
    risk_queryset = _scoped(
        GovernanceRisk.objects.all(),
        selected_unit,
        resource_unit_ids(CapabilityCode.GOVERNANCE_MANAGE),
    ).exclude(status=RiskStatus.CLOSED)
    risk_queryset = risk_queryset.annotate(
        _dashboard_score=ExpressionWrapper(
            F("residual_probability") * F("residual_impact"),
            output_field=IntegerField(),
        )
    )
    risk_priority_filter = Q(_dashboard_score__gte=high_threshold) | Q(next_review__lt=today)
    risks = _bounded_records(
        risk_queryset.select_related("unit", "owner", "category"),
        risk_priority_filter,
        ordering=("next_review", "code", "title"),
    )
    risk_cells = Counter()
    high_risks_by_unit = Counter()
    for unit_id, probability, impact, count in (
        risk_queryset.values("unit_id", "residual_probability", "residual_impact")
        .annotate(total=Count("pk"))
        .values_list("unit_id", "residual_probability", "residual_impact", "total")
    ):
        risk_cells[(probability, impact)] += count
        if probability * impact >= high_threshold:
            high_risks_by_unit[_unit_key(unit_id)] += count
    open_risk_count = sum(risk_cells.values())
    high_risk_count = sum(high_risks_by_unit.values())
    return high_risk_count, high_risks_by_unit, open_risk_count, risk_cells, risks


def _indicator_overview(*, access, resource_unit_ids, selected_unit, user):
    """Indicator results, by unit, and the indicators needing attention."""
    indicator_queryset = _with_indicator_result(
        _scoped(
            PerformanceIndicator.objects.filter(active=True),
            selected_unit,
            resource_unit_ids(CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW),
        ),
        user,
        access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES),
    )
    indicator_counts = Counter()
    indicators_attention_by_unit = Counter()
    for unit_id, result, count in (
        indicator_queryset.values("unit_id", "_dashboard_result")
        .annotate(total=Count("pk"))
        .values_list("unit_id", "_dashboard_result", "total")
    ):
        indicator_counts[result] += count
        if result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            indicators_attention_by_unit[_unit_key(unit_id)] += count
    active_indicator_count = sum(indicator_counts.values())
    indicator_priority_filter = Q(
        _dashboard_result__in=[
            MeasurementResult.WARNING,
            MeasurementResult.MISSED,
            "NO_DATA",
        ]
    )
    indicators = (
        _bounded_records(
            indicator_queryset.select_related("unit", "owner", "unit_of_measure"),
            indicator_priority_filter,
            ordering=(
                "_dashboard_urgency",
                F("_dashboard_period_end").asc(nulls_last=True),
                "code",
                "name",
            ),
        )
        if indicator_counts[MeasurementResult.WARNING]
        + indicator_counts[MeasurementResult.MISSED]
        + indicator_counts["NO_DATA"]
        else []
    )
    indicators_without_data = indicator_counts["NO_DATA"]
    indicators_attention = (
        indicator_counts[MeasurementResult.WARNING] + indicator_counts[MeasurementResult.MISSED]
    )
    return (
        active_indicator_count,
        indicator_counts,
        indicators,
        indicators_attention,
        indicators_attention_by_unit,
        indicators_without_data,
    )


def _change_overview(*, resource_unit_ids, selected_unit):
    """Change assessments waiting for a decision."""
    change_queryset = _scoped(
        ChangeAssessment.objects.all(),
        selected_unit,
        resource_unit_ids(CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    ).annotate(
        _dashboard_urgency=Case(
            When(status=ChangeStatus.ASSESSED, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    )
    changes_waiting = change_queryset.filter(status=ChangeStatus.ASSESSED).count()
    changes = (
        _bounded_records(
            change_queryset.select_related("unit", "owner", "change_type"),
            Q(status=ChangeStatus.ASSESSED),
            ordering=("_dashboard_urgency", "planned_start", "external_reference", "title"),
        )
        if changes_waiting
        else []
    )
    return changes, changes_waiting


def _continuity_overview(*, horizon, resource_unit_ids, selected_unit, today):
    """Continuity plans in force and the ones due for review."""
    plan_queryset = _scoped(
        ContinuityPlan.objects.filter(
            status__in=[
                ContinuityPlanStatus.APPROVED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
            ]
        ),
        selected_unit,
        resource_unit_ids(CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW),
    ).annotate(
        _dashboard_urgency=Case(
            When(next_review__lt=today, then=Value(0)),
            When(status=ContinuityPlanStatus.REVIEW_REQUIRED, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    )
    plan_attention_filter = Q(next_review__lt=today) | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
    plan_metrics, plans_by_unit = _unit_totals(
        plan_queryset,
        active=Count("pk"),
        attention=Count("pk", filter=plan_attention_filter),
    )
    active_plan_count = plan_metrics["active"]
    attention_plan_count = plan_metrics["attention"]
    plan_candidates = plan_attention_filter | Q(next_review__lte=horizon)
    plans = (
        _bounded_records(
            plan_queryset.select_related("unit", "owner", "service", "process", "strategy"),
            plan_candidates,
            ordering=("_dashboard_urgency", "next_review", "code", "title"),
        )
        if active_plan_count
        else []
    )
    return active_plan_count, attention_plan_count, plans, plans_by_unit


def _service_process_overview(*, horizon, resource_unit_ids, selected_unit, today):
    """Services and processes, by unit, and the processes due for review."""
    service_queryset = _scoped(
        Service.objects.all(), selected_unit, resource_unit_ids(CapabilityCode.SERVICES_MANAGE)
    )
    service_counts, services_by_unit = _unit_totals(
        service_queryset,
        active=Count("pk", filter=Q(lifecycle=Lifecycle.ACTIVE)),
        critical=Count(
            "pk",
            filter=Q(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"]),
        ),
    )

    process_queryset = _scoped(
        ITProcess.objects.all(), selected_unit, resource_unit_ids(CapabilityCode.PROCESSES_MANAGE)
    )
    process_counts, processes_by_unit = _unit_totals(
        process_queryset,
        active=Count("pk", filter=Q(lifecycle=Lifecycle.ACTIVE)),
        critical=Count(
            "pk",
            filter=Q(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"]),
        ),
        overdue=Count(
            "pk",
            filter=~Q(lifecycle=Lifecycle.RETIRED) & Q(next_review__lt=today),
        ),
    )
    process_priority_filter = ~Q(lifecycle=Lifecycle.RETIRED) & Q(next_review__lte=horizon)
    processes = _bounded_records(
        process_queryset.select_related("unit", "owner", "category"),
        process_priority_filter,
        ordering=("next_review", "code", "name"),
    )
    return process_counts, processes, processes_by_unit, service_counts, service_queryset, services_by_unit


def _contract_overview(*, horizon, resource_unit_ids, selected_unit, service_queryset, today):
    """Contracts in force, their renewal state and the obligations pending."""
    contract_unit_ids = resource_unit_ids(
        CapabilityCode.CONTRACTS_MANAGE,
        CapabilityCode.CONTRACTS_INSPECT,
    )
    contract_queryset = _scoped(Contract.objects.all(), selected_unit, contract_unit_ids)
    renewal_settings = GovernanceSettings.load()
    active_contract_queryset = _with_contract_renewal_state(
        contract_queryset.filter(active=True),
        today=today,
        settings=renewal_settings,
    )
    money_field = DecimalField(max_digits=20, decimal_places=4)
    renewal_rows = (
        active_contract_queryset.annotate(_effective_status=contract_effective_status(today))
        .values("_dashboard_renewal_state", "_effective_status")
        .annotate(
            total=Count("pk"),
            value=Coalesce(Sum("current_value"), Value(Decimal("0")), output_field=money_field),
        )
    )
    renewal_counts = Counter()
    status_counts = Counter()
    # Active means in force: expired contracts pending closure are not counted.
    contract_metrics = {"in_force": 0, "in_force_value": Decimal("0")}
    for row in renewal_rows:
        renewal_counts[row["_dashboard_renewal_state"]] += row["total"]
        status_counts[row["_effective_status"]] += row["total"]
        if row["_effective_status"] != CONTRACT_EXPIRED_STATUS:
            contract_metrics["in_force"] += row["total"]
            contract_metrics["in_force_value"] += row["value"]
    critical_action_contract_queryset = _critical_contracts_requiring_action(
        active_contract_queryset,
        services=service_queryset,
    )
    critical_action_counts = Counter()
    critical_contracts_by_unit = Counter()
    for unit_id, state, count in (
        critical_action_contract_queryset.values("unit_id", "_dashboard_renewal_state")
        .annotate(total=Count("pk"))
        .values_list("unit_id", "_dashboard_renewal_state", "total")
    ):
        critical_action_counts[state] += count
        critical_contracts_by_unit[_unit_key(unit_id)] += count
    critical_action_total = sum(critical_action_counts.values())
    contract_candidates = active_contract_queryset.select_related("unit", "supplier").prefetch_related(
        "assignments"
    )
    action_contracts = (
        _bounded_records(
            contract_candidates,
            Q(_dashboard_renewal_state__in=CONTRACT_ACTION_STATES),
            ordering=(F("current_end_date").asc(nulls_last=True), "number", "year"),
        )
        if sum(renewal_counts[state] for state in CONTRACT_ACTION_STATES)
        else []
    )

    contract_ids = contract_queryset.order_by().values("pk")
    obligation_queryset = ContractObligation.objects.filter(contract_id__in=contract_ids)
    pending_obligation_filter = Q(status=ObligationStatus.PENDING)
    obligations = _bounded_records(
        obligation_queryset.select_related("contract__unit", "owner"),
        pending_obligation_filter & Q(due_date__lte=horizon),
        ordering=(F("due_date").asc(nulls_last=True), "title"),
    )
    return (
        action_contracts,
        active_contract_queryset,
        contract_metrics,
        critical_action_counts,
        critical_action_total,
        critical_contracts_by_unit,
        obligations,
        renewal_counts,
        status_counts,
    )


def _supplier_overview(*, access, selected_unit):
    """Suppliers in scope and the blocked ones."""
    selected_scope = collection_scope(selected_unit)
    # As in scoped_suppliers: the registry is common to supplier readers.
    supplier_queryset = suppliers_for_units(
        None
        if access.has_capability(CapabilityCode.SUPPLIERS_MANAGE)
        else access.capability_unit_ids(CapabilityCode.CONTRACTS_INSPECT),
        selected_scope,
    )
    supplier_metrics = supplier_queryset.aggregate(
        total=Count("pk", distinct=True),
        # An expired sanction no longer counts as a block.
        blocked=Count(
            "pk",
            filter=Q(status=SupplierStatus.BLOCKED)
            & (Q(blocked_until__isnull=True) | Q(blocked_until__gte=timezone.localdate())),
            distinct=True,
        ),
    )
    supplier_count = supplier_metrics["total"]
    blocked_supplier_count = supplier_metrics["blocked"]
    return blocked_supplier_count, selected_scope, supplier_count, supplier_queryset


def _guiding_document_overview(*, access, selected_unit, today, user):
    """Guiding documents, by unit, and the ones needing attention."""
    guiding_document_queryset = _scoped_guiding_documents(user, selected_unit, access)
    guiding_document_attention_filter = Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__next_review__lte=today,
    ) | Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__effective_to__lt=today,
    )
    guiding_document_metrics, guiding_documents_by_unit = _unit_totals(
        guiding_document_queryset,
        total=Count("pk"),
        attention=Count("pk", filter=guiding_document_attention_filter),
    )
    guiding_documents_attention = guiding_document_metrics["attention"]
    guiding_document_total = guiding_document_metrics["total"]
    guiding_documents = _bounded_records(
        guiding_document_queryset.annotate(
            _dashboard_due_date=Case(
                When(
                    current_revision__state=GuidingDocumentRevisionState.APPROVED,
                    current_revision__effective_to__lt=today,
                    then=F("current_revision__effective_to"),
                ),
                default=F("current_revision__next_review"),
                output_field=DateField(),
            )
        ),
        guiding_document_attention_filter,
        ordering=("_dashboard_due_date", "code"),
    )
    return guiding_document_total, guiding_documents, guiding_documents_attention, guiding_documents_by_unit


def _supplier_evaluation_overview(*, horizon, resource_unit_ids, selected_unit, today):
    """Supplier evaluation scores and overdue improvement actions."""
    from governance.services.supplier_evidence import latest_approved_evaluations

    approved_evaluation_queryset = _scoped(
        SupplierEvaluation.objects.filter(state=EvaluationState.APPROVED),
        selected_unit,
        resource_unit_ids(
            CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
            CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
        ),
    )
    latest_evaluation_queryset = latest_approved_evaluations(approved_evaluation_queryset)
    supplier_score = ExpressionWrapper(
        (F("quality_score") + F("timeliness_score") + F("support_score") + F("compliance_score"))
        * Value(Decimal("0.25")),
        output_field=DecimalField(max_digits=4, decimal_places=2),
    )
    average_supplier_score = latest_evaluation_queryset.aggregate(average=Avg(supplier_score))["average"]
    supplier_actions_overdue = approved_evaluation_queryset.filter(
        ~Q(action_plan=""), action_due__lt=today, action_completed_at__isnull=True
    ).count()
    evaluation_priority_filter = (
        ~Q(action_plan="") & Q(action_due__lte=horizon) & Q(action_completed_at__isnull=True)
    )
    evaluations = _bounded_records(
        approved_evaluation_queryset.select_related("unit", "supplier", "evaluator"),
        evaluation_priority_filter,
        ordering=("action_due", "supplier__legal_name"),
    )
    return average_supplier_score, evaluations, supplier_actions_overdue


def _objective_chart(*, objective_counts):
    """Objective status segments for the overview chart."""
    objective_segments = _segments(
        [
            (
                ObjectiveStatus.PLANNED,
                ObjectiveStatus.PLANNED.label,
                objective_counts[ObjectiveStatus.PLANNED],
                "neutral",
            ),
            (
                ObjectiveStatus.ACTIVE,
                ObjectiveStatus.ACTIVE.label,
                objective_counts[ObjectiveStatus.ACTIVE],
                "info",
            ),
            (
                ObjectiveStatus.AT_RISK,
                ObjectiveStatus.AT_RISK.label,
                objective_counts[ObjectiveStatus.AT_RISK],
                "warning",
            ),
            (
                ObjectiveStatus.ACHIEVED,
                ObjectiveStatus.ACHIEVED.label,
                objective_counts[ObjectiveStatus.ACHIEVED],
                "success",
            ),
            (
                ObjectiveStatus.CANCELLED,
                ObjectiveStatus.CANCELLED.label,
                objective_counts[ObjectiveStatus.CANCELLED],
                "neutral",
            ),
        ]
    )
    for segment in objective_segments:
        segment["url"] = _filtered_url(
            "management:objective-list",
            focus="current",
            status=segment["key"],
        )
    return objective_segments


def _risk_matrix(*, critical_threshold, high_threshold, medium_threshold, risk_cells):
    """The probability/impact matrix cells."""
    risk_matrix = []
    for impact in range(5, 0, -1):
        cells = []
        for probability in range(1, 6):
            score = probability * impact
            tone = (
                "danger"
                if score >= critical_threshold
                else "warning"
                if score >= high_threshold
                else "info"
                if score >= medium_threshold
                else "success"
            )
            cells.append(
                {
                    "probability": probability,
                    "impact": impact,
                    "score": score,
                    "count": risk_cells[(probability, impact)],
                    "tone": tone,
                    "url": _filtered_url(
                        "management:risk-list",
                        focus="open",
                        probability=probability,
                        impact=impact,
                    ),
                }
            )
        risk_matrix.append({"impact": impact, "cells": cells})
    return risk_matrix


def _indicator_chart(*, indicator_counts, indicators_without_data):
    """Indicator result segments for the overview chart."""
    indicator_segments = _segments(
        [
            (
                MeasurementResult.MET,
                MeasurementResult.MET.label,
                indicator_counts[MeasurementResult.MET],
                "success",
            ),
            (
                MeasurementResult.WARNING,
                MeasurementResult.WARNING.label,
                indicator_counts[MeasurementResult.WARNING],
                "warning",
            ),
            (
                MeasurementResult.MISSED,
                MeasurementResult.MISSED.label,
                indicator_counts[MeasurementResult.MISSED],
                "danger",
            ),
            ("NO_DATA", gettext("No measurement approved"), indicators_without_data, "neutral"),
        ]
    )
    for segment in indicator_segments:
        segment["url"] = _filtered_url(
            "management:indicator-list",
            result=segment["key"],
        )
    return indicator_segments


def _compliance_overview(*, access, horizon, selected_scope, selected_unit, today):
    """Compliance assessments and programs in scope."""
    assessment_candidates = None
    compliance_results = None
    compliance_state = None
    findings = None
    posture = None
    rasci_gaps = None
    compliance_unit_ids = access.capability_unit_ids(CapabilityCode.COMPLIANCE_VIEW)
    all_scoped_assessments = ControlAssessment.objects.select_related(
        "campaign__program__unit",
        "program_control__control",
        "executor",
        "reviewer",
    )
    if compliance_unit_ids is not None:
        all_scoped_assessments = all_scoped_assessments.filter(
            campaign__program__unit_id__in=compliance_unit_ids
        ).distinct()
    all_scoped_assessments = apply_analysis_scope(
        all_scoped_assessments, selected_scope, "campaign__program__unit_id"
    )
    compliance_access = access.has_capability_in_scope(
        CapabilityCode.COMPLIANCE_VIEW, selected_unit
    ) or access.has_capability_in_scope(CapabilityCode.COMPLIANCE_ASSURANCE_READ, selected_unit)
    programs = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    if compliance_unit_ids is not None:
        programs = programs.filter(unit_id__in=compliance_unit_ids)
    programs = apply_analysis_scope(programs, selected_scope)
    if compliance_access:
        posture = compliance_posture(programs)
        compliance_results = Counter()
        for row in posture["classification_rows"]:
            compliance_results.update(row["results"])
        finding_priority_filter = Q(
            response_due_date__lt=today,
            _dashboard_response_sent=False,
        ) | Q(risks__isnull=True)
        findings = _bounded_records(
            _dashboard_findings(ComplianceFinding.objects.filter(program__in=programs)).select_related(
                "program__unit",
                "assessment__program_control__control",
                "assessment__campaign",
                "external_report",
                "owner",
            ),
            finding_priority_filter,
            ordering=(F("_dashboard_due_date").asc(nulls_last=True), "title"),
        )
        assessment_candidates = _bounded_records(
            all_scoped_assessments.filter(campaign__status=CampaignStatus.ACTIVE)
            .exclude(state__in=CLOSED_ASSESSMENT_STATES)
            .select_related("campaign__program__unit", "program_control__control"),
            Q(due_date__lte=horizon),
            ordering=("due_date", "program_control__control__code"),
        )
        compliance_state = "ready" if posture["control_count"] else "empty"
        rasci_gaps = posture["rasci_gap_count"]
    else:
        posture = {
            "control_count": 0,
            "evaluated_count": 0,
            "coverage": 0,
            "classification_rows": [],
        }
        compliance_results = Counter()
        findings = []
        assessment_candidates = []
        compliance_state = "restricted"
        rasci_gaps = None
    return (
        assessment_candidates,
        compliance_access,
        compliance_results,
        compliance_state,
        findings,
        posture,
        rasci_gaps,
    )


def _renewal_chart(*, active_contract_queryset, renewal_counts, today):
    """Contract renewal segments for the overview chart."""
    chart_counts = Counter(renewal_counts)
    recently_expired = 0
    for state, count in (
        active_contract_queryset.filter(
            current_end_date__gte=today - timedelta(days=RECENT_EXPIRY_DAYS), current_end_date__lt=today
        )
        .values("_dashboard_renewal_state")
        .annotate(total=Count("pk"))
        .values_list("_dashboard_renewal_state", "total")
    ):
        recently_expired += count
        chart_counts[state] -= count
    renewal_segments = _segments(
        [
            (
                RenewalState.ON_TRACK,
                RenewalState.ON_TRACK.label,
                chart_counts[RenewalState.ON_TRACK],
                "success",
            ),
            (RenewalState.RENEWING, RenewalState.RENEWING.label, chart_counts[RenewalState.RENEWING], "info"),
            (
                RenewalState.NEW_PROCUREMENT,
                RenewalState.NEW_PROCUREMENT.label,
                chart_counts[RenewalState.NEW_PROCUREMENT],
                "info",
            ),
            (RenewalState.START, RenewalState.START.label, chart_counts[RenewalState.START], "warning"),
            (RenewalState.URGENT, RenewalState.URGENT.label, chart_counts[RenewalState.URGENT], "danger"),
            ("EXPIRED_RECENT", gettext("Expired in the last 30 days"), recently_expired, "danger"),
            (
                RenewalState.EXPIRED,
                gettext("Expired more than 30 days ago"),
                chart_counts[RenewalState.EXPIRED],
                "danger",
            ),
            (RenewalState.NO_DATE, RenewalState.NO_DATE.label, chart_counts[RenewalState.NO_DATE], "neutral"),
            (
                RenewalState.NO_RENEWAL,
                RenewalState.NO_RENEWAL.label,
                chart_counts[RenewalState.NO_RENEWAL],
                "neutral",
            ),
        ]
    )
    for segment in renewal_segments:
        if segment["key"] == "EXPIRED_RECENT":
            segment["url"] = _filtered_url(
                "management:contract-list", focus="renewals", status="", horizon="expired-recent"
            )
        else:
            segment["url"] = _filtered_url(
                "management:contract-list",
                focus="renewals",
                status="",
                state=segment["key"],
                horizon="expired-older" if segment["key"] == RenewalState.EXPIRED else None,
            )
    return renewal_segments


def _planning_overview(*, access, section, selected_scope, today, user):
    """Planning cycles in scope and their PDCA attention."""
    planning_cycles = planning_cycles_for_units(
        user, access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES), selected_scope
    )
    visible_cycles = list(planning_cycles)
    pdca_attention = governance_attention(user, cycles=visible_cycles, today=today)
    planning_route = "management:planning-list"
    planning_overview = [
        {
            "label": gettext("Accessible planning cycles"),
            "value": len(visible_cycles),
            "url": reverse(planning_route),
        },
        {
            "label": gettext("Approved plans"),
            "value": ICTPlan.objects.filter(
                cycle_id__in=[cycle.pk for cycle in visible_cycles],
                current_revision__isnull=False,
            ).count(),
            "url": _filtered_url(planning_route, focus="approved-plans"),
        },
        {
            "label": gettext("Cycles needing attention"),
            "value": planning_cycles_in_attention(planning_cycles, today=today).count(),
            "url": _filtered_url(planning_route, focus="attention-cycles"),
        },
        *[
            {
                "label": label,
                "value": sum(row[key] for row in pdca_attention),
                "url": reverse(f"management:{section}-overview") + "#scope-priorities-title",
            }
            for key, label in [
                ("pending", gettext("Pending authorizations")),
                ("expired", gettext("Overdue planning regularizations")),
                ("improvements", gettext("Open improvements")),
            ]
        ],
    ]
    if can_read_navigation(user, "planning-value"):
        from governance.services.planning_access import visible_demands

        planning_overview.append(
            {
                "label": gettext("Demands awaiting triage"),
                "value": visible_demands(user)
                .filter(triage="PENDING")
                .exclude(state__in=["SATISFIED", "WITHDRAWN"])
                .count(),
                "url": reverse("management:planning-value-list", args=["needs"]) + "?triage=PENDING",
            }
        )
    for metric in planning_overview[2:]:
        metric["attention"] = bool(metric["value"])
    return pdca_attention, planning_overview, visible_cycles


def _attention_priorities(
    *,
    action_contracts,
    assessment_candidates,
    attention_objectives,
    changes,
    compliance_access,
    critical_threshold,
    decisions,
    evaluations,
    findings,
    guiding_documents,
    high_threshold,
    horizon,
    indicators,
    obligations,
    pdca_attention,
    plans,
    processes,
    risks,
    today,
):
    """The records needing attention, one priority row each."""
    priorities = []
    for row in pdca_attention:
        revision = row["revision"]
        due_date = row["due_date"]
        item = _priority_item(
            identity=revision.pk,
            domain="pdca",
            title=format_lazy(
                gettext_lazy("{value0} · revision {value1}"),
                value0=f"{revision.plan.code}",
                value1=f"{revision.revision}",
            ),
            unit=None,
            state=" · ".join(
                (
                    ngettext(
                        "{value0} pending authorization", "{value0} pending authorizations", row["pending"]
                    ).format(value0=row["pending"]),
                    ngettext(
                        "{value0} overdue regularization", "{value0} overdue regularizations", row["expired"]
                    ).format(value0=row["expired"]),
                    ngettext(
                        "{value0} open improvement", "{value0} open improvements", row["improvements"]
                    ).format(value0=row["improvements"]),
                )
            ),
            url=reverse("management:planning-pdca", args=[revision.pk]),
            urgency=0 if due_date and due_date < today else 1,
            due_date=due_date,
        )
        if revision.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
            item["unit"] = ", ".join(unit.code for unit in revision.plan.cycle.covered_units.all())
        priorities.append(item)
    for item in attention_objectives:
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="estrategia",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext("Time limit expired") if item.is_overdue else item.get_status_display(),
                url=reverse("management:objective-detail", args=[item.pk]),
                urgency=0 if item.is_overdue else 1,
                due_date=item.target_date,
                assignees=[item.owner_id],
            )
        )
    for item in decisions:
        if item.status in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}:
            continue
        if item.is_overdue or (item.due_date and item.due_date <= horizon):
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="decisoes",
                    title=f"{item.reference} · {item.title}",
                    unit=item.unit,
                    state=gettext("Time limit expired") if item.is_overdue else item.get_status_display(),
                    url=reverse("management:decision-detail", args=[item.pk]),
                    urgency=0 if item.is_overdue else 2,
                    due_date=item.due_date,
                    assignees=[item.owner_id],
                )
            )
    for item in risks:
        if item.residual_score < high_threshold and not item.review_overdue:
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="riscos",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext("Review overdue")
                if item.review_overdue
                else gettext("Risk: {value0}").format(
                    value0=_high_risk_level(item.residual_score, critical_threshold)
                ),
                url=reverse("management:risk-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 1,
                due_date=item.next_review,
                assignees=[item.owner_id],
            )
        )
    for item in indicators:
        if item._dashboard_result == "NO_DATA":
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="indicadores",
                    title=f"{item.code} · {item.name}",
                    unit=item.unit,
                    state=gettext("No measurement approved"),
                    url=reverse("management:indicator-detail", args=[item.pk]),
                    urgency=2,
                    assignees=[item.owner_id],
                )
            )
        elif item._dashboard_result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="indicadores",
                    title=f"{item.code} · {item.name}",
                    unit=item.unit,
                    state=MeasurementResult(item._dashboard_result).label,
                    url=reverse("management:indicator-detail", args=[item.pk]),
                    urgency=0 if item._dashboard_result == MeasurementResult.MISSED else 1,
                    due_date=item._dashboard_period_end,
                    assignees=[item.owner_id],
                )
            )
    for item in action_contracts:
        renewal_state = item._dashboard_renewal_state
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="contratos",
                title=format_lazy(gettext_lazy("Contract {value0}"), value0=f"{item.display_number}"),
                unit=item.unit,
                state=RenewalState(renewal_state).label,
                url=reverse("management:contract-detail", args=[item.pk]),
                urgency=0
                if renewal_state == RenewalState.EXPIRED
                else 1
                if renewal_state == RenewalState.URGENT
                else 2,
                due_date=item.current_end_date,
                assignees=[
                    assignment.user_id
                    for assignment in item.assignments.all()
                    if assignment.is_current(today)
                ],
            )
        )
    for item in obligations:
        if item.status != ObligationStatus.PENDING or not item.due_date or item.due_date > horizon:
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="obrigacoes",
                title=item.title,
                unit=item.contract.unit,
                state=gettext("Time limit expired") if item.is_overdue else item.get_status_display(),
                url=reverse("management:contract-detail", args=[item.contract_id]),
                urgency=0 if item.is_overdue else 2,
                due_date=item.due_date,
                assignees=[item.owner_id],
            )
        )
    for item in processes:
        if item.lifecycle == Lifecycle.RETIRED:
            continue
        if not item.review_overdue and item.next_review > horizon:
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="processos",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state=gettext("Review overdue") if item.review_overdue else gettext("Next revision"),
                url=reverse("management:process-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 2,
                due_date=item.next_review,
                assignees=[item.owner_id],
            )
        )
    for item in plans:
        if (
            not item.review_overdue
            and item.status != ContinuityPlanStatus.REVIEW_REQUIRED
            and item.next_review > horizon
        ):
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="continuidade",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext("Review overdue") if item.review_overdue else item.get_status_display(),
                url=reverse("management:continuity-detail", args=[item.pk]),
                urgency=0
                if item.review_overdue
                else 1
                if item.status == ContinuityPlanStatus.REVIEW_REQUIRED
                else 2,
                due_date=item.next_review,
                assignees=[item.owner_id],
            )
        )
    for item in guiding_documents:
        revision = item.current_revision
        if not revision or not (revision.review_due or revision.effective_status == "EXPIRED"):
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="documentos-direcionadores",
                title=f"{item.code} · {revision.title}",
                unit=item.unit,
                state=gettext("Validity expired")
                if revision.effective_status == "EXPIRED"
                else gettext("Review overdue"),
                url=reverse("management:guiding-document-detail", args=[item.pk]),
                urgency=0,
                due_date=revision.effective_to
                if revision.effective_status == "EXPIRED"
                else revision.next_review,
                assignees=[item.owner_id],
            )
        )
    for item in changes:
        if item.status != ChangeStatus.ASSESSED:
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="mudancas",
                title=f"{item.external_reference} · {item.title}",
                unit=item.unit,
                state=gettext("Awaiting decision"),
                url=reverse("management:change-detail", args=[item.pk]),
                urgency=1,
                due_date=timezone.localdate(item.planned_start),
                assignees=[item.owner_id],
            )
        )
    for item in evaluations:
        if (
            not item.action_plan
            or not item.action_due
            or item.action_due > horizon
            or item.action_completed_at
        ):
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="fornecedores",
                title=format_lazy(
                    gettext_lazy("Action plan · {value0}"), value0=f"{item.supplier.legal_name}"
                ),
                unit=item.unit,
                state=gettext("Time limit expired") if item.action_due < today else gettext("Next deadline"),
                url=reverse("management:supplier-evaluation-detail", args=[item.pk]),
                urgency=0 if item.action_due < today else 2,
                due_date=item.action_due,
                assignees=[item.evaluator_id],
            )
        )
    if compliance_access:
        for item in assessment_candidates:
            if item.due_date > horizon:
                continue
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="conformidade",
                    title=format_lazy(
                        gettext_lazy("Assessment · {value0}"), value0=f"{item.program_control.control.code}"
                    ),
                    unit=item.campaign.program.unit,
                    state=gettext("Time limit expired") if item.overdue else item.get_state_display(),
                    url=reverse("compliance:assessment-detail", args=[item.pk]),
                    urgency=0 if item.overdue else 2,
                    due_date=item.due_date,
                    assignees=[item.executor_id, item.reviewer_id],
                )
            )
        for item in findings:
            severe = item.severity in {FindingSeverity.HIGH, FindingSeverity.CRITICAL}
            state, urgency, due_date = _finding_priority_details(item, today=today)
            if urgency != 0 and not severe:
                continue
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="conformidade",
                    title=format_lazy(gettext_lazy("Finding · {value0}"), value0=item.display_title_lazy),
                    unit=item.program.unit,
                    state=state,
                    url=reverse("compliance:finding-detail", args=[item.pk]),
                    urgency=urgency,
                    due_date=due_date,
                    assignees=[item.owner_id],
                )
            )
    return priorities


def _grc_decision_priorities(user, *, today, risk_policy) -> list[dict]:
    """GRC items waiting on this user: their decision lists, overdue audit requests, reports to review."""
    from governance.services.grc_work import waiting_decisions

    # One row per list of decisions, whatever unit they are in: they are this user's to take.
    priorities = [
        {
            **_priority_item(
                identity=entry["url"],
                domain=entry["domain"],
                title=entry["label"],
                unit=None,
                state=ngettext("{count} waiting", "{count} waiting", entry["count"]).format(
                    count=entry["count"]
                ),
                url=entry["url"],
                urgency=1,
                group="review",
                kind="decision-list",
            ),
            "unit": "—",
        }
        for entry in waiting_decisions(user, risk_policy=risk_policy)
    ]
    if has_action_capability(user, CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE, "update"):
        # Only the audits of units where the user manages external audits, not every one they read.
        managed = CapabilityGrants(user).scope_q(
            CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE, "update", "program__unit_id"
        )
        engagements = scoped_external_audit_engagements(user).filter(
            managed,
            diligences__status__in=(
                ExternalAuditDiligenceStatus.RECEIVED,
                ExternalAuditDiligenceStatus.IN_PROGRESS,
                ExternalAuditDiligenceStatus.UNDER_REVIEW,
            ),
            diligences__response_due_date__lt=today,
        )
        for item in engagements.distinct().order_by("reference")[:SCOPE_PRIORITY_LIMIT]:
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="conformidade",
                    title=f"{item.reference} · {item.title}",
                    unit=item.program.unit,
                    state=gettext("Overdue audit requests"),
                    url=reverse("compliance:external-audit-engagement-detail", args=[item.pk]),
                    urgency=0,
                )
            )
    # Only who may prepare reports is ever designated to review one (grc_reports.review_report).
    if has_action_capability(user, CapabilityCode.GOVERNANCE_MANAGE, "export"):
        reports = GRCReport.objects.filter(state="REVIEW", reviewer=user).select_related("unit")
        for item in reports.order_by("due_date")[:SCOPE_PRIORITY_LIMIT]:
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="riscos",
                    title=f"{item.get_kind_display()} · {item.recipients}",
                    unit=item.unit,
                    state=item.get_state_display(),
                    url=reverse("management:grc-report-detail", args=[item.pk]),
                    urgency=1,
                    due_date=item.due_date,
                    group="review",
                )
            )
    return priorities


def _dashboard_kpis(
    *,
    active_plan_count,
    attention_objective_count,
    attention_plan_count,
    blocked_supplier_count,
    compliance_results,
    compliance_state,
    critical_action_counts,
    critical_action_total,
    critical_contracts_by_unit,
    decisions_by_unit,
    decisions_open,
    decisions_overdue,
    guiding_document_total,
    guiding_documents_attention,
    guiding_documents_by_unit,
    high_risk_count,
    high_risks_by_unit,
    indicators_attention,
    indicators_attention_by_unit,
    indicators_without_data,
    objective_summary,
    open_objective_count,
    open_risk_count,
    plans_by_unit,
    posture,
    process_counts,
    processes_by_unit,
    service_counts,
    services_by_unit,
    supplier_count,
    supplier_queryset,
):
    """Headline indicators for the selected unit."""
    kpis = [
        {
            "label": gettext("Objectives needing attention"),
            "value": attention_objective_count,
            "detail": ngettext(
                "of {value0} open objective", "of {value0} open objectives", open_objective_count
            ).format(value0=f"{open_objective_count}"),
            "icon": "target",
            "tone": "attention" if attention_objective_count else "default",
            "url": reverse("management:objective-list"),
            "value_url": _filtered_url("management:objective-list", focus="attention"),
            "detail_url": _filtered_url("management:objective-list", focus="open"),
            "format": "number",
            "by_unit": objective_summary["attention_by_unit"],
        },
        {
            "label": gettext("High or critical risks"),
            "value": high_risk_count,
            "detail": ngettext("of {value0} open risk", "of {value0} open risks", open_risk_count).format(
                value0=f"{open_risk_count}"
            ),
            "icon": "risk",
            "tone": "danger" if high_risk_count else "default",
            "url": reverse("management:risk-list"),
            "value_url": _filtered_url("management:risk-list", focus="high"),
            "detail_url": _filtered_url("management:risk-list", focus="open"),
            "format": "number",
            "by_unit": high_risks_by_unit,
        },
        {
            "label": gettext("Indicators needing attention"),
            "value": indicators_attention,
            "detail": gettext("{value0} without approved measurement").format(
                value0=f"{indicators_without_data}"
            ),
            "icon": "indicator",
            "tone": "attention" if indicators_attention or indicators_without_data else "default",
            "url": reverse("management:indicator-list"),
            "value_url": _filtered_url("management:indicator-list", focus="attention"),
            "detail_url": _filtered_url("management:indicator-list", result="NO_DATA"),
            "format": "number",
            "by_unit": indicators_attention_by_unit,
        },
        {
            "label": gettext("Compliance coverage"),
            "value": posture["coverage"] if compliance_state != "restricted" else None,
            "detail": (
                ngettext(
                    "{value0} result needs attention",
                    "{value0} results need attention",
                    compliance_results["PARCIAL"] + compliance_results["NAO_CONFORME"],
                ).format(value0=f"{compliance_results['PARCIAL'] + compliance_results['NAO_CONFORME']}")
                if compliance_state == "ready"
                else gettext("No effective controls")
                if compliance_state == "empty"
                else gettext("Unauthorized module")
            ),
            "icon": "check-circle",
            "tone": "attention"
            if compliance_results["PARCIAL"] or compliance_results["NAO_CONFORME"]
            else "default",
            "url": reverse("compliance:program-list"),
            "value_url": _filtered_url("compliance:effective-control-list", evaluation="evaluated"),
            "detail_url": _filtered_url("compliance:effective-control-list", result="attention"),
            "format": "percent",
            "state": compliance_state,
        },
        {
            "label": gettext("Continuity plans needing attention"),
            "value": attention_plan_count,
            "detail": ngettext(
                "of {value0} active plan", "of {value0} active plans", active_plan_count
            ).format(value0=f"{active_plan_count}"),
            "icon": "continuity",
            "tone": "attention" if attention_plan_count else "default",
            "url": reverse("management:continuity-list"),
            "value_url": _filtered_url("management:continuity-list", focus="attention"),
            "detail_url": _filtered_url("management:continuity-list", focus="active"),
            "format": "number",
            "by_unit": plans_by_unit["attention"],
        },
        {
            "label": gettext("Critical contracts requiring action"),
            "value": critical_action_total,
            "detail": " · ".join(
                [
                    ngettext(
                        "{count} urgent contract",
                        "{count} urgent contracts",
                        critical_action_counts[RenewalState.URGENT],
                    ).format(count=critical_action_counts[RenewalState.URGENT]),
                    ngettext(
                        "{count} expired contract",
                        "{count} expired contracts",
                        critical_action_counts[RenewalState.EXPIRED],
                    ).format(count=critical_action_counts[RenewalState.EXPIRED]),
                    ngettext(
                        "{count} contract without an end date",
                        "{count} contracts without an end date",
                        critical_action_counts[RenewalState.NO_DATE],
                    ).format(count=critical_action_counts[RenewalState.NO_DATE]),
                ]
            ),
            "icon": "contracts",
            "tone": "danger" if critical_action_total else "default",
            "url": _filtered_url("management:contract-list", focus="critical-action", status=""),
            "value_url": _filtered_url("management:contract-list", focus="critical-action", status=""),
            "detail_url": _filtered_url("management:contract-list", focus="critical-action", status=""),
            "format": "number",
            "by_unit": critical_contracts_by_unit,
        },
        {
            "label": gettext("Overdue decisions"),
            "value": decisions_overdue,
            "detail": ngettext(
                "of {value0} open decision", "of {value0} open decisions", decisions_open
            ).format(value0=f"{decisions_open}"),
            "icon": "decision",
            "tone": "attention" if decisions_overdue else "default",
            "url": reverse("management:decision-list"),
            "value_url": _filtered_url("management:decision-list", focus="overdue"),
            "detail_url": _filtered_url("management:decision-list", focus="open"),
            "format": "number",
            "by_unit": decisions_by_unit["overdue"],
        },
        {
            "label": gettext("Guiding documents in attention"),
            "value": guiding_documents_attention,
            "detail": ngettext(
                "of {value0} guiding document", "of {value0} guiding documents", guiding_document_total
            ).format(value0=f"{guiding_document_total}"),
            "icon": "normative",
            "tone": "attention" if guiding_documents_attention else "default",
            "url": reverse("management:guiding-document-list"),
            "value_url": _filtered_url("management:guiding-document-list", focus="attention"),
            "detail_url": reverse("management:guiding-document-list"),
            "format": "number",
            "by_unit": guiding_documents_by_unit["attention"],
        },
        {
            "label": gettext("Critical or high-criticality services"),
            "value": service_counts["critical"],
            "detail": ngettext(
                "of {value0} active service", "of {value0} active services", service_counts["active"]
            ).format(value0=f"{service_counts['active']}"),
            "icon": "services",
            "tone": "attention" if service_counts["critical"] else "default",
            "url": reverse("management:service-list"),
            "value_url": _filtered_url("management:service-list", focus="high"),
            "detail_url": _filtered_url("management:service-list", focus="active"),
            "format": "number",
            "by_unit": services_by_unit["critical"],
        },
        {
            "label": gettext("Overdue process reviews"),
            "value": process_counts["overdue"],
            "detail": ngettext(
                "of {value0} active process", "of {value0} active processes", process_counts["active"]
            ).format(value0=f"{process_counts['active']}"),
            "icon": "processes",
            "tone": "attention" if process_counts["overdue"] else "default",
            "url": reverse("management:process-list"),
            "value_url": _filtered_url("management:process-list", focus="overdue", lifecycle=""),
            "detail_url": _filtered_url("management:process-list", focus="active"),
            "format": "number",
            "by_unit": processes_by_unit["overdue"],
        },
        {
            "label": gettext("Blocked suppliers"),
            "value": blocked_supplier_count,
            "detail": ngettext(
                "of {value0} displayed supplier", "of {value0} displayed suppliers", supplier_count
            ).format(value0=f"{supplier_count}"),
            "icon": "suppliers",
            "tone": "danger" if blocked_supplier_count else "default",
            "url": reverse("management:supplier-list"),
            "value_url": _filtered_url(
                "management:supplier-list", focus="blocked", status=SupplierStatus.BLOCKED
            ),
            "detail_url": _filtered_url("management:supplier-list", focus="visible", status=""),
            "format": "number",
            "by_unit": lambda: Counter(
                _unit_key(unit_id)
                for unit_id, _ in supplier_queryset.filter(
                    pk__in=Supplier.objects.currently_blocked().values("pk")
                )
                .order_by()
                .values_list("contracts__unit_id", "pk")
                .distinct()
            ),
            "by_unit_note": gettext(
                "A supplier counts in each unit where it has a contract; without a contract, "
                "it counts in the Organizational row."
            ),
        },
    ]
    return kpis


def _domain_overview(
    *,
    attention_plan_count,
    average_supplier_score,
    blocked_supplier_count,
    changes_waiting,
    compliance_state,
    contract_metrics,
    decisions_open,
    decisions_overdue,
    guiding_documents_attention,
    priorities,
    process_counts,
    rasci_gaps,
    selected_unit,
    service_counts,
    supplier_actions_overdue,
    supplier_count,
    today,
    user,
):
    """Per-domain summary cards, including active projects and finance."""
    from work.models import ProjectStatus as WorkProjectStatus
    from work.permissions import project_queryset_for_user

    work_projects = project_queryset_for_user(user).filter(status=WorkProjectStatus.ACTIVE)
    if selected_unit is not None:
        work_projects = work_projects.filter(unit_scope_query(selected_unit, "unit"))
    active_projects = list(work_projects)

    domain_overview = [
        {
            "title": gettext_lazy("Directorate and governance"),
            "icon": "governance",
            "url": reverse("management:planning-list"),
            "items": [
                {
                    "label": gettext("Open decisions"),
                    "value": decisions_open,
                    "url": _filtered_url("management:decision-list", focus="open"),
                    "details": [
                        {
                            "value": decisions_overdue,
                            "label": gettext("overdue"),
                            "url": _filtered_url("management:decision-list", focus="overdue"),
                        }
                    ],
                },
                {
                    "label": gettext("Guiding documents in attention"),
                    "value": guiding_documents_attention,
                    "url": _filtered_url("management:guiding-document-list", focus="attention"),
                },
                {
                    "label": gettext("RASCI gaps"),
                    "value": rasci_gaps,
                    "state": compliance_state,
                    "url": _filtered_url("compliance:effective-control-list", issue="rasci-gap"),
                },
            ],
        },
        {
            "title": gettext_lazy("Portfolio"),
            "icon": "briefcase",
            "url": reverse("management:service-list"),
            "items": [
                {
                    "label": gettext("Active projects"),
                    "value": len(active_projects),
                    "url": _filtered_url("management:project-list", status=WorkProjectStatus.ACTIVE),
                },
                {
                    "label": gettext("Projects at attention"),
                    "value": sum(project.health in {"OVERDUE", "ATTENTION"} for project in active_projects),
                    "url": _filtered_url(
                        "management:project-list",
                        status=WorkProjectStatus.ACTIVE,
                        automatic_health="ACTION_REQUIRED",
                    ),
                },
                {
                    "label": gettext("Active services"),
                    "value": service_counts["active"],
                    "url": _filtered_url("management:service-list", focus="active"),
                    "details": [
                        {
                            "value": service_counts["critical"],
                            "label": gettext("critical/high"),
                            "url": _filtered_url("management:service-list", focus="high"),
                        }
                    ],
                },
                {
                    "label": gettext("Active processes"),
                    "value": process_counts["active"],
                    "url": _filtered_url("management:process-list", focus="active"),
                    "details": [
                        {
                            "value": process_counts["critical"],
                            "label": gettext("critical/high"),
                            "url": _filtered_url("management:process-list", focus="high"),
                        },
                        {
                            "value": process_counts["overdue"],
                            "label": gettext("overdue reviews"),
                            "url": _filtered_url("management:process-list", focus="overdue", lifecycle=""),
                        },
                    ],
                },
                {
                    "label": gettext("Displayed suppliers"),
                    "value": supplier_count,
                    "detail": gettext("%(count)s blocked") % {"count": blocked_supplier_count},
                    "url": _filtered_url("management:supplier-list", focus="visible", status=""),
                    "details": [
                        {
                            "value": blocked_supplier_count,
                            "label": gettext("blocked"),
                            "url": _filtered_url(
                                "management:supplier-list", focus="blocked", status=SupplierStatus.BLOCKED
                            ),
                        }
                    ],
                },
                {
                    "label": gettext("Active contracts"),
                    "value": contract_metrics["in_force"],
                    "detail": contract_metrics["in_force_value"],
                    "detail_format": "currency",
                    "url": _filtered_url("management:contract-list", focus="active", status=""),
                    "details": [
                        {
                            "value": contract_metrics["in_force_value"],
                            "format": "currency",
                            "label": gettext("under management"),
                            "url": _filtered_url("management:contract-list", focus="active", status=""),
                        }
                    ],
                },
            ],
        },
        {
            "title": gettext_lazy("Operation and resilience"),
            "icon": "continuity",
            "url": reverse("management:continuity-list"),
            "items": [
                {
                    "label": gettext("Changes awaiting decision"),
                    "value": changes_waiting,
                    "url": _filtered_url("management:change-list", focus="action-required"),
                },
                {
                    "label": gettext("Continuity Plans in Attention"),
                    "value": attention_plan_count,
                    "url": _filtered_url("management:continuity-list", focus="attention"),
                },
                {
                    "label": gettext("Overdue supplier actions"),
                    "value": supplier_actions_overdue,
                    "url": _filtered_url("management:supplier-evaluation-list", focus="overdue"),
                },
                {
                    "label": gettext("Average supplier score"),
                    "value": average_supplier_score,
                    "format": "decimal",
                    "state": "ready" if average_supplier_score is not None else "empty",
                    "url": _filtered_url("management:supplier-evaluation-list", focus="latest-approved"),
                },
            ],
        },
    ]

    # Finance alerts call for action: only those who may act on the budget compute them. Overdue
    # payments link to the contract, so the module switch is checked here, not by the card's URL.
    if current_availability().enabled("finance") and has_action_capability(
        user, CapabilityCode.BUDGET_MANAGE, "update"
    ):
        from core.permissions import unit_tree
        from governance.services import finance

        finance_alerts = finance.alerts(user, today.year)
        if selected_unit is not None:
            selected = unit_tree().descendant_ids({str(selected_unit.pk)})
            finance_alerts = [
                alert
                for alert in finance_alerts
                if alert["unit_id"] is None or str(alert["unit_id"]) in selected
            ]
        states = {
            "appropriation": gettext("Planned above authorized"),
            "commitment": gettext("Commitment short of the projection"),
            "overdue": gettext("Payment overdue"),
        }
        for index, alert in enumerate(finance_alerts):
            target = alert["object"]
            priorities.append(
                _priority_item(
                    identity=f"{alert['kind']}:{getattr(target, 'pk', index)}",
                    domain="finance",
                    title=alert["message"],
                    unit=getattr(target, "unit", None),
                    state=states[alert["kind"]],
                    url=reverse("management:finance-appropriation-detail", args=[target.pk])
                    if alert["kind"] == "appropriation"
                    else reverse("management:contract-detail", args=[target.pk])
                    if target is not None
                    else reverse("management:finance"),
                    urgency=0 if alert["kind"] == "overdue" else 1,
                )
            )
        domain_overview.append(
            {
                "title": gettext_lazy("Budget and finance"),
                "icon": "finance",
                "url": reverse("management:finance"),
                "items": [
                    {
                        "label": gettext("Budget and finance alerts"),
                        "value": len(finance_alerts),
                        "url": reverse("management:finance"),
                    }
                ],
            }
        )
    return domain_overview


def build_management_dashboard(user, raw_unit: str = "", *, section: str) -> dict:
    if section not in OVERVIEW_SECTIONS:
        raise ValueError(f"Unknown overview section: {section}")
    if section == "operation":
        return _operation_overview(user, raw_unit)
    today = timezone.localdate()
    horizon = today + timedelta(days=ATTENTION_HORIZON_DAYS)
    risk_policy = RiskPolicy.current()
    medium_threshold, high_threshold, critical_threshold = _risk_policy_thresholds(risk_policy)
    access = _DashboardAccess(user)
    unit_rows = list(available_management_units(user).values_list("pk", "parent_id", "code", "name"))
    units, selected_unit = _resolve_unit(raw_unit.strip(), {pk for pk, *_ in unit_rows}, user)

    def resource_unit_ids(*capabilities):
        return access.capability_unit_ids(*capabilities)

    objective_summary = objective_dashboard_summary(
        user,
        selected_unit=selected_unit,
        today=today,
        limit=SCOPE_PRIORITY_LIMIT,
    )
    objective_counts = Counter(objective_summary["counts"])
    open_objective_count = objective_summary["open"]
    attention_objective_count = objective_summary["attention"]
    attention_objectives = objective_summary["items"]

    decision_queryset, decisions, decisions_by_unit, decisions_open, decisions_overdue = _decision_overview(
        horizon=horizon, resource_unit_ids=resource_unit_ids, selected_unit=selected_unit, today=today
    )

    high_risk_count, high_risks_by_unit, open_risk_count, risk_cells, risks = _risk_overview(
        high_threshold=high_threshold,
        resource_unit_ids=resource_unit_ids,
        selected_unit=selected_unit,
        today=today,
    )

    (
        active_indicator_count,
        indicator_counts,
        indicators,
        indicators_attention,
        indicators_attention_by_unit,
        indicators_without_data,
    ) = _indicator_overview(
        access=access, resource_unit_ids=resource_unit_ids, selected_unit=selected_unit, user=user
    )

    changes, changes_waiting = _change_overview(
        resource_unit_ids=resource_unit_ids, selected_unit=selected_unit
    )

    active_plan_count, attention_plan_count, plans, plans_by_unit = _continuity_overview(
        horizon=horizon, resource_unit_ids=resource_unit_ids, selected_unit=selected_unit, today=today
    )

    process_counts, processes, processes_by_unit, service_counts, service_queryset, services_by_unit = (
        _service_process_overview(
            horizon=horizon, resource_unit_ids=resource_unit_ids, selected_unit=selected_unit, today=today
        )
    )

    (
        action_contracts,
        active_contract_queryset,
        contract_metrics,
        critical_action_counts,
        critical_action_total,
        critical_contracts_by_unit,
        obligations,
        renewal_counts,
        status_counts,
    ) = _contract_overview(
        horizon=horizon,
        resource_unit_ids=resource_unit_ids,
        selected_unit=selected_unit,
        service_queryset=service_queryset,
        today=today,
    )

    blocked_supplier_count, selected_scope, supplier_count, supplier_queryset = _supplier_overview(
        access=access, selected_unit=selected_unit
    )

    guiding_document_total, guiding_documents, guiding_documents_attention, guiding_documents_by_unit = (
        _guiding_document_overview(access=access, selected_unit=selected_unit, today=today, user=user)
    )

    average_supplier_score, evaluations, supplier_actions_overdue = _supplier_evaluation_overview(
        horizon=horizon, resource_unit_ids=resource_unit_ids, selected_unit=selected_unit, today=today
    )

    objective_segments = _objective_chart(objective_counts=objective_counts)

    risk_matrix = _risk_matrix(
        critical_threshold=critical_threshold,
        high_threshold=high_threshold,
        medium_threshold=medium_threshold,
        risk_cells=risk_cells,
    )

    indicator_segments = _indicator_chart(
        indicator_counts=indicator_counts, indicators_without_data=indicators_without_data
    )
    (
        assessment_candidates,
        compliance_access,
        compliance_results,
        compliance_state,
        findings,
        posture,
        rasci_gaps,
    ) = _compliance_overview(
        access=access,
        horizon=horizon,
        selected_scope=selected_scope,
        selected_unit=selected_unit,
        today=today,
    )
    # Open contracts that expired recently get their own slice; closed ones stay off the dashboard.
    renewal_segments = _renewal_chart(
        active_contract_queryset=active_contract_queryset, renewal_counts=renewal_counts, today=today
    )

    pdca_attention, planning_overview, visible_cycles = _planning_overview(
        access=access, section=section, selected_scope=selected_scope, today=today, user=user
    )

    priorities = _attention_priorities(
        action_contracts=action_contracts,
        assessment_candidates=assessment_candidates,
        attention_objectives=attention_objectives,
        changes=changes,
        compliance_access=compliance_access,
        critical_threshold=critical_threshold,
        decisions=decisions,
        evaluations=evaluations,
        findings=findings,
        guiding_documents=guiding_documents,
        high_threshold=high_threshold,
        horizon=horizon,
        indicators=indicators,
        obligations=obligations,
        pdca_attention=pdca_attention,
        plans=plans,
        processes=processes,
        risks=risks,
        today=today,
    )
    priorities += _grc_decision_priorities(user, today=today, risk_policy=risk_policy)

    kpis = _dashboard_kpis(
        active_plan_count=active_plan_count,
        attention_objective_count=attention_objective_count,
        attention_plan_count=attention_plan_count,
        blocked_supplier_count=blocked_supplier_count,
        compliance_results=compliance_results,
        compliance_state=compliance_state,
        critical_action_counts=critical_action_counts,
        critical_action_total=critical_action_total,
        critical_contracts_by_unit=critical_contracts_by_unit,
        decisions_by_unit=decisions_by_unit,
        decisions_open=decisions_open,
        decisions_overdue=decisions_overdue,
        guiding_document_total=guiding_document_total,
        guiding_documents_attention=guiding_documents_attention,
        guiding_documents_by_unit=guiding_documents_by_unit,
        high_risk_count=high_risk_count,
        high_risks_by_unit=high_risks_by_unit,
        indicators_attention=indicators_attention,
        indicators_attention_by_unit=indicators_attention_by_unit,
        indicators_without_data=indicators_without_data,
        objective_summary=objective_summary,
        open_objective_count=open_objective_count,
        open_risk_count=open_risk_count,
        plans_by_unit=plans_by_unit,
        posture=posture,
        process_counts=process_counts,
        processes_by_unit=processes_by_unit,
        service_counts=service_counts,
        services_by_unit=services_by_unit,
        supplier_count=supplier_count,
        supplier_queryset=supplier_queryset,
    )

    domain_overview = _domain_overview(
        attention_plan_count=attention_plan_count,
        average_supplier_score=average_supplier_score,
        blocked_supplier_count=blocked_supplier_count,
        changes_waiting=changes_waiting,
        compliance_state=compliance_state,
        contract_metrics=contract_metrics,
        decisions_open=decisions_open,
        decisions_overdue=decisions_overdue,
        guiding_documents_attention=guiding_documents_attention,
        priorities=priorities,
        process_counts=process_counts,
        rasci_gaps=rasci_gaps,
        selected_unit=selected_unit,
        service_counts=service_counts,
        supplier_actions_overdue=supplier_actions_overdue,
        supplier_count=supplier_count,
        today=today,
        user=user,
    )

    availability = current_availability()
    allows = user_allows(user)

    @cache  # belongs() asks twice per card; resolve() walks the URL patterns
    def route(url):
        match = resolve(urlsplit(str(url)).path)
        return match.namespace, match.url_name

    def readable(url):
        # A card the user cannot open would show a zero that means "no access".
        return availability.url_enabled(url) and navigation_readable(route_read_key(*route(url)), allows)

    def belongs(item):
        # A restricted card names a domain the user cannot read, which the menu hides too. The
        # user's own decisions show in the overview of the section their list belongs to.
        return (
            item.get("state") != "restricted"
            and ITEMS[ROUTES[route(item["url"])].item].section == section
            and readable(item["url"])
        )

    kpis = [item for item in kpis if belongs(item)]
    priorities = [item for item in priorities if belongs(item)]
    domain_items = [item for domain in domain_overview for item in domain["items"] if belongs(item)]
    domain_overview = [
        {
            "title": SECTIONS[section],
            "icon": SECTION_ICONS[section],
            "url": reverse(f"management:{section}-overview"),
            "items": domain_items,
        }
    ]

    domain_overview = [domain for domain in domain_overview if domain["items"]]
    unit_breakdown = _unit_breakdown(
        kpis, _breakdown_rows(unit_rows, str(selected_unit.pk) if selected_unit else "")
    )

    return {
        "filters": {
            "units": units,
            "selected_unit": selected_unit,
            "selected_unit_id": str(selected_unit.pk) if selected_unit else "",
            "scope_label": gettext("{value0} and subordinated units").format(value0=f"{selected_unit.code}")
            if selected_unit
            else gettext("All units in my scope"),
        },
        "kpis": kpis,
        "unit_breakdown": unit_breakdown,
        "charts": {
            name: chart
            for name, chart in {
                "objectives": {
                    "total": sum(objective_counts.values()),
                    "segments": objective_segments,
                    "url": _filtered_url("management:objective-list", focus="current"),
                },
                "indicators": {
                    "total": active_indicator_count,
                    "measured": active_indicator_count - indicators_without_data,
                    "segments": indicator_segments,
                    "style": _donut_style(indicator_segments),
                    "url": _filtered_url("management:indicator-list", focus="active"),
                    "measured_url": _filtered_url("management:indicator-list", focus="measured"),
                },
                "risk_matrix": {
                    "total": open_risk_count,
                    "rows": risk_matrix,
                    "url": _filtered_url("management:risk-list", focus="open"),
                },
                "compliance": compliance_chart(posture, state=compliance_state),
                "renewals": _donut_chart(
                    renewal_segments,
                    url=_filtered_url("management:contract-list", focus="renewals", status=""),
                    title=gettext("Situation of renewals"),
                    eyebrow=gettext("Active and recently expired contracts"),
                    center=lambda total: npgettext("chart total", "contract", "contracts", total),
                    empty=gettext("No active contract in this scope."),
                ),
                **(
                    {
                        "contract_status": _status_donut(
                            status_counts,
                            [
                                choice
                                for choice in CONTRACT_EFFECTIVE_STATUSES
                                if choice[0] != ContractStatus.CLOSED
                            ],
                            {
                                ContractStatus.NORMAL: "success",
                                CONTRACT_EXPIRED_STATUS: "danger",
                                ContractStatus.SUSPENDED: "warning",
                            },
                            route="management:contract-list",
                            parameter="status",
                            title=gettext("Contracts by status"),
                            eyebrow=gettext("Contract portfolio"),
                            center=lambda total: npgettext("chart total", "contract", "contracts", total),
                            empty=gettext("No contract in this scope."),
                        )
                    }
                    if section == "portfolio"
                    else {}
                ),
                **(
                    {
                        "decisions": _status_donut(
                            dict(decision_queryset.values_list("status").annotate(total=Count("pk"))),
                            DecisionStatus.choices,
                            {
                                DecisionStatus.OPEN: "warning",
                                DecisionStatus.IN_PROGRESS: "info",
                                DecisionStatus.IMPLEMENTED: "success",
                                DecisionStatus.CANCELLED: "neutral",
                            },
                            route="management:decision-list",
                            parameter="status",
                            title=gettext("Decisions by status"),
                            eyebrow=gettext("Governance decisions"),
                            center=lambda total: npgettext("chart total", "decision", "decisions", total),
                            empty=gettext("No decision in this scope."),
                        )
                    }
                    if section == "governance"
                    else {}
                ),
            }.items()
            if "url" not in chart or readable(chart["url"])
        },
        "domain_overview": domain_overview,
        "priorities": _present_priorities(_balanced_priorities(priorities, limit=SCOPE_PRIORITY_LIMIT)),
        "planning_overview": planning_overview
        if section == "management" and readable(reverse("management:planning-list"))
        else [],
        "planning_execution": planning_execution_panel(user, visible_cycles, today=today)
        if section == "management" and readable(reverse("management:planning-list"))
        else None,
        "generated_at": timezone.localtime(),
    }


def _operation_overview(user, raw_unit):
    from governance.services.publication import scoped_publications

    units, selected = _resolve_unit(
        raw_unit.strip(), set(available_management_units(user).values_list("pk", flat=True)), user
    )
    availability = current_availability()
    summaries = []
    priorities = []
    kpis = []
    charts = {}
    if availability.route_enabled("management:publication-list") and can_read_navigation(
        user, "publications"
    ):
        publications = scoped_publications(user)
        counts = dict(publications.values_list("state").annotate(total=Count("pk")))
        summaries.append(
            {
                "title": gettext("Publications"),
                "icon": "publication",
                "url": reverse("management:publication-list"),
                "items": [
                    {
                        "label": label,
                        "value": counts.get(state, 0),
                        "url": _filtered_url("management:publication-list", state=state),
                    }
                    for state, label in PublicationState.choices
                ],
            }
        )
        charts["publications"] = _status_donut(
            counts,
            PublicationState.choices,
            {
                PublicationState.DRAFT: "neutral",
                PublicationState.REVIEW: "warning",
                PublicationState.RETURNED: "danger",
                PublicationState.PUBLISHED: "success",
                PublicationState.WITHDRAWN: "neutral",
            },
            route="management:publication-list",
            parameter="state",
            title=gettext("Publications by state"),
            eyebrow=gettext("Publications"),
            center=lambda total: npgettext("chart total", "publication", "publications", total),
            empty=gettext("No publication in your scope."),
        )
        awaiting_review = counts.get(PublicationState.REVIEW, 0)
        kpis.append(
            {
                "label": gettext("Publications awaiting review"),
                "value": awaiting_review,
                "detail": ngettext(
                    "of {value0} publication", "of {value0} publications", sum(counts.values())
                ).format(value0=f"{sum(counts.values())}"),
                "icon": "publication",
                "tone": "attention" if awaiting_review else "default",
                "url": reverse("management:publication-list"),
                "value_url": _filtered_url("management:publication-list", state=PublicationState.REVIEW),
                "detail_url": reverse("management:publication-list"),
                "format": "number",
            }
        )
        for publication in publications.filter(
            state__in=[PublicationState.REVIEW, PublicationState.RETURNED]
        ).order_by("updated_at", "pk")[:SCOPE_PRIORITY_LIMIT]:
            priorities.append(
                {
                    "domain": gettext("Publications"),
                    "title": publication.title,
                    "state": publication.get_state_display(),
                    "url": reverse("management:publication-detail", args=[publication.pk]),
                    "unit": "—",
                    "due_date": None,
                    "tone": "warning",
                    "urgency": 1,
                }
            )
    if availability.route_enabled("management:job-list") and can_read_navigation(user, "jobs"):
        counts = dict(visible_jobs(user).values_list("status").annotate(total=Count("pk")))
        if counts.get(JobStatus.DEAD):
            priorities.insert(
                0,
                {
                    "domain": gettext("Processing queue · all units"),
                    "title": gettext("Failed"),
                    "state": str(counts[JobStatus.DEAD]),
                    "url": _filtered_url("management:job-list", status=JobStatus.DEAD),
                    "unit": "—",
                    "due_date": None,
                    "tone": "danger",
                    "urgency": 0,
                },
            )
        summaries.append(
            {
                "title": gettext("Processing queue · all units"),
                "icon": "queue",
                "url": reverse("management:job-list"),
                "items": [
                    {
                        "label": label,
                        "value": counts.get(status, 0),
                        "url": _filtered_url("management:job-list", status=status),
                    }
                    for status, label in JobStatus.choices
                ],
            }
        )
        charts["jobs"] = _status_donut(
            counts,
            JobStatus.choices,
            {
                JobStatus.PENDING: "neutral",
                JobStatus.RUNNING: "info",
                JobStatus.RETRY: "warning",
                JobStatus.SUCCEEDED: "success",
                JobStatus.DEAD: "danger",
            },
            route="management:job-list",
            parameter="status",
            title=gettext("Processing queue by status"),
            eyebrow=gettext("Processing queue · all units"),
            center=lambda total: npgettext("chart total", "job", "jobs", total),
            empty=gettext("No job in the processing queue."),
        )
        dead_jobs = counts.get(JobStatus.DEAD, 0)
        kpis.append(
            {
                "label": gettext("Jobs in error state"),
                "value": dead_jobs,
                "detail": ngettext(
                    "of {value0} job in the queue", "of {value0} jobs in the queue", sum(counts.values())
                ).format(value0=f"{sum(counts.values())}"),
                "icon": "queue",
                "tone": "danger" if dead_jobs else "default",
                "url": reverse("management:job-list"),
                "value_url": _filtered_url("management:job-list", status=JobStatus.DEAD),
                "detail_url": reverse("management:job-list"),
                "format": "number",
            }
        )
    return {
        "filters": {
            "units": units,
            "selected_unit": selected,
            "scope_label": gettext("{value0} and subordinated units").format(value0=selected.code)
            if selected
            else gettext("All units in my scope"),
        },
        "kpis": kpis,
        "charts": charts,
        "priorities": priorities[:SCOPE_PRIORITY_LIMIT],
        "domain_overview": summaries,
        "planning_overview": [],
        "planning_execution": None,
        "generated_at": timezone.localtime(),
    }
