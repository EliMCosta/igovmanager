from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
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
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ControlAssessment,
    ExternalAuditDiligence,
    ExternalAuditDiligenceStatus,
    FindingAction,
    FindingActionStatus,
    FindingResponse,
    FindingResponseStatus,
    FindingSeverity,
    FindingStatus,
)
from compliance.services.dashboard import compliance_posture
from core.models import BackgroundJob, CapabilityCode, OrganizationUnit, Role, RoleAssignment
from core.permissions import GOVERNANCE_READ_CAPABILITIES
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractObligation,
    ContractPerformanceReview,
    ContractStatus,
    Criticality,
    DecisionStatus,
    EvaluationState,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    IndicatorDirection,
    IndicatorMeasurement,
    ITProcess,
    Lifecycle,
    MeasurementResult,
    MeasurementState,
    ObjectiveStatus,
    ObligationStatus,
    PerformanceIndicator,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningMonitoringPeriod,
    PlanningMonitoringState,
    PlanningNeed,
    PlanningNeedState,
    Publication,
    PublicationResource,
    PublicationState,
    RenewalState,
    RiskPolicy,
    RiskStatus,
    Service,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.objectives import objective_catalog, objective_dashboard_summary
from governance.services.planning import visible_indicator_measurements_for_units

ATTENTION_HORIZON_DAYS = 30
SCOPE_PRIORITY_LIMIT = 12
PERSONAL_TASK_DOMAINS = (
    ("estrategia", "Estratégia"),
    ("planejamento", "Planejamento de TIC"),
    ("decisoes", "Decisões"),
    ("riscos", "Riscos"),
    ("indicadores", "Indicadores"),
    ("contratos", "Contratos"),
    ("obrigacoes", "Obrigações"),
    ("processos", "Processos"),
    ("continuidade", "Continuidade"),
    ("documentos-direcionadores", "Documentos direcionadores"),
    ("mudancas", "Mudanças"),
    ("fornecedores", "Fornecedores"),
    ("publicacoes", "Publicações"),
    ("conformidade", "Conformidade"),
)
PERSONAL_TASK_DOMAIN_LABELS = dict(PERSONAL_TASK_DOMAINS)
PERSONAL_TASK_DOMAIN_KEYS = {label: key for key, label in PERSONAL_TASK_DOMAINS}
PERSONAL_TASK_GROUPS = (
    ("execute", "Executar/corrigir"),
    ("review", "Revisar/aprovar"),
    ("follow", "Acompanhando"),
)
PERSONAL_TASK_GROUP_LABELS = dict(PERSONAL_TASK_GROUPS)
PERSONAL_TASK_ACTION_LABELS = {
    "execute": "Executar/corrigir",
    "review": "Revisar/aprovar",
    "follow": "Acompanhar",
}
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
    query = urlencode({key: value for key, value in filters.items() if value not in {None, ""}})
    url = reverse(route_name)
    return f"{url}?{query}" if query else url


FINAL_FINDING_STATUSES = (
    FindingStatus.INTERNALLY_COMPLETED,
    FindingStatus.CLOSED,
)


def _risk_policy_thresholds() -> tuple[int, int, int]:
    policy = RiskPolicy.current()
    if policy is None:
        return 6, 12, 20
    return policy.medium_threshold, policy.high_threshold, policy.critical_threshold


class _DashboardAccess:
    def __init__(self, user):
        self.is_superuser = user.is_superuser
        self.assignments = (
            []
            if self.is_superuser
            else [
                (role, str(unit_id) if unit_id else None)
                for role, unit_id in RoleAssignment.objects.filter(
                    user=user, role__active=True
                ).values_list("role_id", "unit_id")
            ]
        )
        self.capability_assignments = (
            []
            if self.is_superuser
            else [
                (capability, str(unit_id) if unit_id else None)
                for capability, unit_id in RoleAssignment.objects.filter(
                    user=user, role__active=True
                ).values_list("role__capabilities__code", "unit_id")
            ]
        )

    def globally_scoped(self, roles=None) -> bool:
        if self.is_superuser:
            return True
        selected_roles = set(roles) if roles is not None else None
        return any(
            unit_id is None and (selected_roles is None or role in selected_roles)
            for role, unit_id in self.assignments
        )

    def unit_ids(self, roles=None) -> set[str] | None:
        if self.globally_scoped(roles):
            return None
        selected_roles = set(roles) if roles is not None else None
        return {
            unit_id
            for role, unit_id in self.assignments
            if unit_id is not None and (selected_roles is None or role in selected_roles)
        }

    def has_role(self, *roles: str, unit_id: str | None = None) -> bool:
        if self.is_superuser:
            return True
        selected_roles = set(roles)
        if unit_id is None:
            return any(role in selected_roles for role, _ in self.assignments)
        if unit_id == "":
            return any(
                role in selected_roles and assigned_unit_id is None
                for role, assigned_unit_id in self.assignments
            )
        return any(
            role in selected_roles and assigned_unit_id in {None, unit_id}
            for role, assigned_unit_id in self.assignments
        )

    def has_capability(self, capability: str, unit_id: str | None = None) -> bool:
        if self.is_superuser:
            return True
        if unit_id is None:
            return any(value == capability for value, _ in self.capability_assignments)
        if unit_id == "":
            return any(
                value == capability and assigned_unit_id is None
                for value, assigned_unit_id in self.capability_assignments
            )
        return any(
            value == capability and assigned_unit_id in {None, unit_id}
            for value, assigned_unit_id in self.capability_assignments
        )

    def capability_unit_ids(self, capability: str, *extra: str) -> set[str] | None:
        selected = {capability, *extra}
        if self.is_superuser or any(
            value in selected and unit_id is None
            for value, unit_id in self.capability_assignments
        ):
            return None
        return {
            unit_id
            for value, unit_id in self.capability_assignments
            if value in selected and unit_id is not None
        }


def _allowed_units(unit_ids: set[str] | None):
    queryset = OrganizationUnit.objects.all()
    if unit_ids is None:
        return queryset
    return queryset.filter(pk__in=unit_ids)


def _resolve_unit(raw_unit: str, unit_ids: set[str] | None):
    units = _allowed_units(unit_ids)
    selected = None
    if raw_unit:
        try:
            selected = units.filter(pk=raw_unit).first()
        except (ValidationError, ValueError):
            selected = None
        if selected is None:
            raise Http404("Unidade fora do escopo disponível.")
    return units, selected


def _scoped(queryset, selected_unit, unit_ids: set[str] | None, field: str = "unit_id"):
    if unit_ids is not None:
        queryset = queryset.filter(**{f"{field}__in": unit_ids})
    if selected_unit is not None:
        queryset = queryset.filter(**{field: selected_unit.pk})
    return queryset


def _dashboard_objectives(user, selected_unit=None) -> list[ICTStrategicObjective]:
    # Vigências encerradas continuam como pendência: o objetivo vencido
    # permanece em atenção até ser formalmente alcançado ou cancelado.
    objectives = [
        item
        for item in objective_catalog(user)
        if item.definition_state in {"CURRENT", "ENDED"}
    ]
    if selected_unit is not None:
        objectives = [item for item in objectives if item.unit_id == selected_unit.pk]
    return objectives


def _scoped_guiding_documents(user, selected_unit, access: _DashboardAccess):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    unit_ids = access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES)
    if unit_ids is not None:
        queryset = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids) | Q(owner=user)).distinct()
    if selected_unit is not None:
        queryset = queryset.filter(unit=selected_unit)
    return queryset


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
    return f"background: conic-gradient({', '.join(stops)})"


def _unit_label(value) -> str:
    return value.code if value is not None else "Institucional"


def _priority_item(
    *,
    identity: object,
    domain: str,
    title: str,
    unit,
    state: str,
    url: str,
    urgency: int,
    due_date: date | None = None,
    assignees=(),
    group: str = "execute",
    kind: str = "",
    type_label: str = "",
) -> dict:
    tones = {0: "danger", 1: "warning", 2: "info"}
    unit_label = _unit_label(unit)
    return {
        "_key": f"{domain}:{identity}",
        "_unit_id": str(unit.pk) if unit is not None else None,
        "domain_key": PERSONAL_TASK_DOMAIN_KEYS.get(domain, ""),
        "domain": domain,
        "title": title,
        "unit": unit_label,
        "state": state,
        "url": url,
        "urgency": urgency,
        "tone": tones[urgency],
        "due_date": due_date,
        "group": group,
        "group_label": PERSONAL_TASK_GROUP_LABELS[group],
        "action_label": PERSONAL_TASK_ACTION_LABELS[group],
        "kind": kind,
        "type_label": type_label,
        "_assignees": {str(value) for value in assignees if value},
    }


def _dashboard_findings(queryset):
    sent_responses = FindingResponse.objects.filter(
        finding_id=OuterRef("pk"),
        status=FindingResponseStatus.SENT,
    )
    queryset = queryset.annotate(_dashboard_response_sent=Exists(sent_responses))
    return queryset.annotate(
        _dashboard_due_date=Case(
            When(
                response_due_date__isnull=False,
                _dashboard_response_sent=False,
                condition=(
                    Q(status__in=FINAL_FINDING_STATUSES)
                    | Q(remediation_due_date__isnull=True)
                    | Q(response_due_date__lte=F("remediation_due_date"))
                ),
                then=F("response_due_date"),
            ),
            default=F("remediation_due_date"),
            output_field=DateField(),
        ),
    )


def _finding_priority_details(item, *, today: date) -> tuple[str, int, date | None]:
    deadlines = []
    if item.response_due_date and not item._dashboard_response_sent:
        deadlines.append((item.response_due_date, "Resposta"))
    if item.remediation_due_date and item.status not in FINAL_FINDING_STATUSES:
        deadlines.append((item.remediation_due_date, "Remediação"))
    if deadlines:
        due_date, kind = min(deadlines)
        if due_date < today:
            return f"{kind} vencida", 0, due_date
        return item.get_severity_display(), 1, due_date
    return item.get_severity_display(), 1, None


def _priority_sort(item: dict):
    return (
        item["urgency"],
        item["due_date"] is None,
        item["due_date"] or date.max,
        item["domain"],
        item["title"],
    )


def _balanced_priorities(items: list[dict], *, limit: int, per_domain: int = 2) -> list[dict]:
    ordered = sorted(items, key=_priority_sort)
    seen_keys = set()
    items_by_domain = defaultdict(list)
    for item in ordered:
        if item["_key"] in seen_keys:
            continue
        seen_keys.add(item["_key"])
        items_by_domain[item["domain"]].append(item)

    selected = []
    selected_keys = set()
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


def _deduplicated_priorities(items: list[dict], *, limit: int | None) -> list[dict]:
    selected = []
    keys = set()
    for item in sorted(items, key=_priority_sort):
        if item["_key"] in keys:
            continue
        selected.append(item)
        keys.add(item["_key"])
        if limit is not None and len(selected) == limit:
            break
    return selected


def _present_priorities(items: list[dict]) -> list[dict]:
    return [{key: value for key, value in item.items() if not key.startswith("_")} for item in items]


def _bounded_records(
    queryset,
    priority_filter: Q,
    *,
    ordering: tuple,
) -> list:
    return list(queryset.filter(priority_filter).order_by(*ordering)[:SCOPE_PRIORITY_LIMIT])


def _with_indicator_result(queryset, user, visible_cycle_unit_ids):
    latest_measurement = visible_indicator_measurements_for_units(
        IndicatorMeasurement.objects.filter(
            indicator_id=OuterRef("pk"),
            state=MeasurementState.APPROVED,
        ),
        user,
        visible_cycle_unit_ids,
    ).order_by("-period_end", "-approved_at", "-pk")
    return (
        queryset.annotate(
            _dashboard_actual=Subquery(latest_measurement.values("actual_value")[:1]),
            _dashboard_period_end=Subquery(latest_measurement.values("period_end")[:1]),
        )
        .annotate(
            _dashboard_result=Case(
                When(_dashboard_actual__isnull=True, then=Value("NO_DATA")),
                When(
                    Q(direction=IndicatorDirection.AT_LEAST) & Q(_dashboard_actual__gte=F("target_value")),
                    then=Value(MeasurementResult.MET),
                ),
                When(
                    Q(direction=IndicatorDirection.AT_MOST) & Q(_dashboard_actual__lte=F("target_value")),
                    then=Value(MeasurementResult.MET),
                ),
                When(
                    Q(direction=IndicatorDirection.EXACT) & Q(_dashboard_actual=F("target_value")),
                    then=Value(MeasurementResult.MET),
                ),
                When(
                    Q(direction=IndicatorDirection.AT_LEAST)
                    & Q(warning_value__isnull=False)
                    & Q(_dashboard_actual__gte=F("warning_value")),
                    then=Value(MeasurementResult.WARNING),
                ),
                When(
                    Q(direction=IndicatorDirection.AT_MOST)
                    & Q(warning_value__isnull=False)
                    & Q(_dashboard_actual__lte=F("warning_value")),
                    then=Value(MeasurementResult.WARNING),
                ),
                default=Value(MeasurementResult.MISSED),
            )
        )
        .annotate(
            _dashboard_urgency=Case(
                When(_dashboard_result=MeasurementResult.MISSED, then=Value(0)),
                When(_dashboard_result=MeasurementResult.WARNING, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
    )


def _with_contract_renewal_state(queryset, *, today: date, settings: GovernanceSettings):
    return queryset.annotate(
        _dashboard_renewal_state=Case(
            When(
                status__in=[ContractStatus.WILL_NOT_RENEW, ContractStatus.CLOSED],
                then=Value(RenewalState.NO_RENEWAL),
            ),
            When(current_end_date__isnull=True, then=Value(RenewalState.NO_DATE)),
            When(current_end_date__lt=today, then=Value(RenewalState.EXPIRED)),
            When(
                Q(status=ContractStatus.RENEWING) | Q(renewal_started_at__isnull=False),
                then=Value(RenewalState.RENEWING),
            ),
            When(
                current_end_date__lte=today + timedelta(days=settings.urgent_renewal_days),
                then=Value(RenewalState.URGENT),
            ),
            When(
                current_end_date__lte=today + timedelta(days=settings.start_renewal_days),
                then=Value(RenewalState.START),
            ),
            default=Value(RenewalState.ON_TRACK),
        )
    )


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
        queryset.exclude(Q(status=ContractStatus.RENEWING) | Q(renewal_started_at__isnull=False))
        .annotate(_dashboard_supports_critical_service=Exists(supports_critical_service))
        .filter(
            _dashboard_supports_critical_service=True,
            _dashboard_renewal_state__in=CONTRACT_ACTION_STATES,
        )
    )


def _personal_task_candidates(
    user,
    *,
    today: date,
    horizon: date,
    records: dict[str, list],
    compliance_access: bool,
) -> list[dict]:
    candidates = []
    for item in records.get("objectives", []):
        if item.owner_id != user.pk or not (
            item.status == ObjectiveStatus.AT_RISK or item.target_date < today
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Estratégia",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Prazo vencido" if item.is_overdue else item.get_status_display(),
                url=reverse("management:objective-detail", args=[item.pk]),
                urgency=0 if item.is_overdue else 1,
                due_date=item.target_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("decisions", []):
        if item.owner_id != user.pk or item.status in {
            DecisionStatus.IMPLEMENTED,
            DecisionStatus.CANCELLED,
        }:
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Decisões",
                title=f"{item.reference} · {item.title}",
                unit=item.unit,
                state="Prazo vencido" if item.is_overdue else item.get_status_display(),
                url=reverse("management:decision-detail", args=[item.pk]),
                urgency=0 if item.is_overdue else 2,
                due_date=item.due_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("risks", []):
        _, high_threshold, _ = _risk_policy_thresholds()
        if item.owner_id != user.pk or (
            item.residual_score < high_threshold and not item.review_overdue
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Riscos",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else f"Risco {item.residual_level.lower()}",
                url=reverse("management:risk-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 1,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("indicators", []):
        if item.owner_id != user.pk:
            continue
        if item._dashboard_result == "NO_DATA":
            state = "Sem medição aprovada"
            urgency = 2
        elif item._dashboard_result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            state = MeasurementResult(item._dashboard_result).label
            urgency = 0 if item._dashboard_result == MeasurementResult.MISSED else 1
        else:
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Indicadores",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state=state,
                url=reverse("management:indicator-detail", args=[item.pk]),
                urgency=urgency,
                due_date=item._dashboard_period_end,
                assignees=[user.pk],
            )
        )
    for item in records.get("contracts", []):
        if item._dashboard_renewal_state not in {
            RenewalState.START,
            RenewalState.URGENT,
            RenewalState.EXPIRED,
            RenewalState.NO_DATE,
        } or not any(
            assignment.active and assignment.user_id == user.pk for assignment in item.assignments.all()
        ):
            continue
        renewal_state = item._dashboard_renewal_state
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Contratos",
                title=f"Contrato {item.display_number}",
                unit=item.unit,
                state=RenewalState(renewal_state).label,
                url=reverse("management:contract-detail", args=[item.pk]),
                urgency=0
                if renewal_state == RenewalState.EXPIRED
                else 1
                if renewal_state == RenewalState.URGENT
                else 2,
                due_date=item.current_end_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("obligations", []):
        if item.owner_id != user.pk or item.status != ObligationStatus.PENDING:
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Obrigações",
                title=item.title,
                unit=item.contract.unit,
                state="Prazo vencido" if item.is_overdue else item.get_status_display(),
                url=reverse("management:contract-detail", args=[item.contract_id]),
                urgency=0 if item.is_overdue else 2,
                due_date=item.due_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("processes", []):
        if (
            item.owner_id != user.pk
            or item.lifecycle == Lifecycle.RETIRED
            or (not item.review_overdue and item.next_review > horizon)
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Processos",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else "Revisão próxima",
                url=reverse("management:process-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 2,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("plans", []):
        if item.owner_id != user.pk or (
            not item.review_overdue
            and item.status != ContinuityPlanStatus.REVIEW_REQUIRED
            and item.next_review > horizon
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Continuidade",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else item.get_status_display(),
                url=reverse("management:continuity-detail", args=[item.pk]),
                urgency=0
                if item.review_overdue
                else 1
                if item.status == ContinuityPlanStatus.REVIEW_REQUIRED
                else 2,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("guiding_documents", []):
        revision = item.current_revision
        if (
            item.owner_id != user.pk
            or not revision
            or not (revision.review_due or revision.effective_status == "EXPIRED")
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Documentos direcionadores",
                title=f"{item.code} · {revision.title}",
                unit=item.unit,
                state="Vigência expirada" if revision.effective_status == "EXPIRED" else "Revisão vencida",
                url=reverse("management:guiding-document-detail", args=[item.pk]),
                urgency=0,
                due_date=revision.effective_to
                if revision.effective_status == "EXPIRED"
                else revision.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("changes", []):
        if item.owner_id != user.pk or item.status not in {
            ChangeStatus.DRAFT,
            ChangeStatus.RETURNED,
            ChangeStatus.ASSESSED,
            ChangeStatus.APPROVED,
        }:
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Mudanças",
                title=f"{item.external_reference} · {item.title}",
                unit=item.unit,
                state=(
                    f"Aguardando {item.decision_reviewer}"
                    if item.status == ChangeStatus.ASSESSED
                    else item.get_status_display()
                ),
                url=reverse("management:change-detail", args=[item.pk]),
                urgency=0 if item.status == ChangeStatus.RETURNED else 2,
                due_date=timezone.localdate(item.planned_start),
                assignees=[user.pk],
                group="follow" if item.status == ChangeStatus.ASSESSED else "execute",
            )
        )
    for item in records.get("evaluations", []):
        if (
            item.evaluator_id != user.pk
            or not item.action_plan
            or not item.action_due
            or item.action_due > horizon
        ):
            continue
        candidates.append(
            _priority_item(
                identity=item.pk,
                domain="Fornecedores",
                title=f"Plano de ação · {item.supplier.legal_name}",
                unit=item.unit,
                state="Prazo vencido" if item.action_due < today else "Prazo próximo",
                url=reverse("management:supplier-evaluation-detail", args=[item.pk]),
                urgency=0 if item.action_due < today else 2,
                due_date=item.action_due,
                assignees=[user.pk],
            )
        )
    if compliance_access:
        for item in records.get("diligences", []):
            if item.owner_id != user.pk or item.status not in {
                ExternalAuditDiligenceStatus.RECEIVED,
                ExternalAuditDiligenceStatus.IN_PROGRESS,
                ExternalAuditDiligenceStatus.UNDER_REVIEW,
            }:
                continue
            candidates.append(
                _priority_item(
                    identity=item.pk,
                    domain="Conformidade",
                    title=f"Diligência · {item.reference} — {item.title}",
                    unit=item.engagement.program.unit,
                    state="Prazo vencido" if item.overdue else item.get_status_display(),
                    url=reverse("compliance:external-audit-diligence-detail", args=[item.pk]),
                    urgency=0 if item.overdue else 1 if item.response_due_date <= horizon else 2,
                    due_date=item.response_due_date,
                    assignees=[user.pk],
                    kind="followup",
                    type_label="Diligência externa",
                )
            )
        for item in records.get("actions", []):
            if item.owner_id != user.pk or item.status == FindingActionStatus.COMPLETED:
                continue
            candidates.append(
                _priority_item(
                    identity=item.pk,
                    domain="Conformidade",
                    title=f"Providência · {item.title}",
                    unit=item.finding.program.unit,
                    state="Prazo vencido" if item.overdue else item.get_status_display(),
                    url=reverse("compliance:finding-detail", args=[item.finding_id]),
                    urgency=0 if item.overdue else 1 if item.due_date <= horizon else 2,
                    due_date=item.due_date,
                    assignees=[user.pk],
                    kind="followup",
                    type_label=(
                        "Providência interna"
                        if item.finding.assessment_id
                        else "Providência externa"
                    ),
                )
            )
        for item in records.get("assessments", []):
            if user.pk not in {item.executor_id, item.reviewer_id}:
                continue
            candidates.append(
                _priority_item(
                    identity=item.pk,
                    domain="Conformidade",
                    title=f"Avaliação · {item.program_control.control.code}",
                    unit=item.campaign.program.unit,
                    state="Prazo vencido" if item.overdue else item.get_state_display(),
                    url=reverse("compliance:assessment-detail", args=[item.pk]),
                    urgency=0 if item.overdue else 2,
                    due_date=item.due_date,
                    assignees=[user.pk],
                )
            )
        for item in records.get("findings", []):
            severe = item.severity in {FindingSeverity.HIGH, FindingSeverity.CRITICAL}
            state, urgency, due_date = _finding_priority_details(item, today=today)
            if item.owner_id != user.pk or (urgency != 0 and not severe):
                continue
            candidates.append(
                _priority_item(
                    identity=item.pk,
                    domain="Conformidade",
                    title=f"Achado · {item.title}",
                    unit=item.program.unit,
                    state=state,
                    url=reverse("compliance:finding-detail", args=[item.pk]),
                    urgency=urgency,
                    due_date=due_date,
                    assignees=[user.pk],
                )
            )
    return candidates


def _workflow_task_candidates(
    user,
    *,
    selected_unit,
    unit_ids: set[str] | None,
    enabled,
) -> list[dict]:
    candidates: list[dict] = []

    def append(
        *,
        identity,
        domain,
        title,
        unit,
        state,
        url,
        group,
        urgency=2,
        due_date=None,
        raw_identity=False,
    ):
        candidates.append(
            _priority_item(
                identity=identity if raw_identity else f"workflow:{identity}",
                domain=domain,
                title=title,
                unit=unit,
                state=state,
                url=url,
                urgency=urgency,
                due_date=due_date,
                assignees=[user.pk],
                group=group,
            )
        )

    if enabled("indicadores"):
        measurements = _scoped(
            IndicatorMeasurement.objects.filter(
                Q(reviewer=user, state=MeasurementState.REVIEW)
                | Q(
                    measured_by=user,
                    state__in=[MeasurementState.DRAFT, MeasurementState.RETURNED],
                )
                | Q(submitted_by=user, state=MeasurementState.REVIEW)
            )
            .filter(source_monitoring_period__isnull=True)
            .select_related("indicator__unit", "reviewer", "submitted_by", "measured_by"),
            selected_unit,
            unit_ids,
            field="indicator__unit_id",
        )
        for item in measurements:
            if item.state == MeasurementState.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar e decidir", 1
            elif item.state == MeasurementState.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar" if item.state == MeasurementState.RETURNED else "Completar e enviar"
                )
                urgency = 0 if item.state == MeasurementState.RETURNED else 2
            append(
                identity=f"measurement:{item.pk}",
                domain="Indicadores",
                title=f"Medição · {item.indicator.code} · {item.period_end:%d/%m/%Y}",
                unit=item.indicator.unit,
                state=state,
                url=reverse("management:indicator-detail", args=[item.indicator_id]),
                group=group,
                urgency=urgency,
            )

    if enabled("contratos"):
        reviews = _scoped(
            ContractPerformanceReview.objects.filter(
                Q(reviewer=user, state=MeasurementState.REVIEW)
                | Q(
                    prepared_by=user,
                    state__in=[MeasurementState.DRAFT, MeasurementState.RETURNED],
                )
                | Q(submitted_by=user, state=MeasurementState.REVIEW)
            ).select_related("contract__unit", "reviewer", "submitted_by", "prepared_by"),
            selected_unit,
            unit_ids,
            field="contract__unit_id",
        )
        for item in reviews:
            if item.state == MeasurementState.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar fiscalização", 1
            elif item.state == MeasurementState.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar" if item.state == MeasurementState.RETURNED else "Completar e enviar"
                )
                urgency = 0 if item.state == MeasurementState.RETURNED else 2
            append(
                identity=f"contract-review:{item.pk}",
                domain="Contratos",
                title=f"Fiscalização · {item.contract.display_number} · {item.reference_month:%m/%Y}",
                unit=item.contract.unit,
                state=state,
                url=reverse("management:contract-detail", args=[item.contract_id]),
                group=group,
                urgency=urgency,
            )

    if enabled("documentos-direcionadores"):
        visible_instruments = _scoped_guiding_documents(user, selected_unit, _DashboardAccess(user)).values(
            "pk"
        )
        revisions = (
            GuidingDocumentRevision.objects.filter(document_id__in=visible_instruments)
            .filter(
                Q(reviewer=user, state=GuidingDocumentRevisionState.REVIEW)
                | Q(
                    Q(created_by=user) | Q(submitted_by=user),
                    state__in=[
                        GuidingDocumentRevisionState.DRAFT,
                        GuidingDocumentRevisionState.RETURNED,
                    ],
                )
                | Q(submitted_by=user, state=GuidingDocumentRevisionState.REVIEW)
            )
            .select_related("document__unit", "reviewer", "submitted_by", "created_by")
        )
        for item in revisions:
            if item.state == GuidingDocumentRevisionState.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar e decidir", 1
            elif item.state == GuidingDocumentRevisionState.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar"
                    if item.state == GuidingDocumentRevisionState.RETURNED
                    else "Completar e enviar"
                )
                urgency = 0 if item.state == GuidingDocumentRevisionState.RETURNED else 2
            append(
                identity=f"guiding-document:{item.pk}",
                domain="Documentos direcionadores",
                title=f"{item.document.code} · revisão {item.revision}",
                unit=item.document.unit,
                state=state,
                url=reverse("management:guiding-document-detail", args=[item.document_id]),
                group=group,
                urgency=urgency,
            )

    if enabled("mudancas"):
        changes = _scoped(
            ChangeAssessment.objects.filter(
                Q(decision_reviewer=user, status=ChangeStatus.ASSESSED)
                | Q(
                    Q(requester=user) | Q(owner=user) | Q(assessed_by=user),
                    status__in=[
                        ChangeStatus.DRAFT,
                        ChangeStatus.RETURNED,
                        ChangeStatus.ASSESSED,
                    ],
                )
            ).select_related("unit", "decision_reviewer", "assessed_by"),
            selected_unit,
            unit_ids,
        ).distinct()
        for item in changes:
            if item.status == ChangeStatus.ASSESSED and item.decision_reviewer_id == user.pk:
                group, state, urgency = "review", "Decidir mudança", 1
            elif item.status == ChangeStatus.ASSESSED:
                group, state, urgency = "follow", f"Aguardando {item.decision_reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar"
                    if item.status == ChangeStatus.RETURNED
                    else "Avaliar impacto e enviar"
                )
                urgency = 0 if item.status == ChangeStatus.RETURNED else 2
            append(
                identity=item.pk,
                domain="Mudanças",
                title=f"{item.external_reference} · {item.title}",
                unit=item.unit,
                state=state,
                url=reverse("management:change-detail", args=[item.pk]),
                group=group,
                urgency=urgency,
                due_date=timezone.localdate(item.planned_start),
                raw_identity=True,
            )

    if enabled("continuidade"):
        plans = _scoped(
            ContinuityPlan.objects.filter(
                Q(reviewer=user, status=ContinuityPlanStatus.REVIEW)
                | Q(
                    Q(owner=user) | Q(submitted_by=user),
                    status__in=[
                        ContinuityPlanStatus.DRAFT,
                        ContinuityPlanStatus.RETURNED,
                    ],
                )
                | Q(submitted_by=user, status=ContinuityPlanStatus.REVIEW)
            ).select_related("unit", "reviewer", "submitted_by", "owner"),
            selected_unit,
            unit_ids,
        )
        for item in plans:
            if item.status == ContinuityPlanStatus.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar plano", 1
            elif item.status == ContinuityPlanStatus.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar"
                    if item.status == ContinuityPlanStatus.RETURNED
                    else "Completar e enviar"
                )
                urgency = 0 if item.status == ContinuityPlanStatus.RETURNED else 2
            append(
                identity=f"continuity:{item.pk}",
                domain="Continuidade",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=state,
                url=reverse("management:continuity-detail", args=[item.pk]),
                group=group,
                urgency=urgency,
            )

    if enabled("fornecedores"):
        evaluations = _scoped(
            SupplierEvaluation.objects.filter(
                Q(reviewer=user, state=EvaluationState.REVIEW)
                | Q(
                    evaluator=user,
                    state__in=[EvaluationState.DRAFT, EvaluationState.RETURNED],
                )
                | Q(submitted_by=user, state=EvaluationState.REVIEW)
            ).select_related("unit", "supplier", "reviewer", "submitted_by", "evaluator"),
            selected_unit,
            unit_ids,
        )
        for item in evaluations:
            if item.state == EvaluationState.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar avaliação", 1
            elif item.state == EvaluationState.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar" if item.state == EvaluationState.RETURNED else "Completar e enviar"
                )
                urgency = 0 if item.state == EvaluationState.RETURNED else 2
            append(
                identity=f"supplier-evaluation:{item.pk}",
                domain="Fornecedores",
                title=f"Avaliação · {item.supplier.legal_name}",
                unit=item.unit,
                state=state,
                url=reverse("management:supplier-evaluation-detail", args=[item.pk]),
                group=group,
                urgency=urgency,
            )

    if enabled("planejamento"):
        foundations = (
            PlanningFoundationRevision.objects.filter(
                Q(cycle__owner=user)
                | Q(cycle__team_memberships__user=user, cycle__team_memberships__active=True)
                | Q(submitted_by=user)
                | Q(decision_recorder=user)
            )
            .select_related("cycle", "submitted_by", "decision_recorder")
            .distinct()
        )
        plan_revisions = (
            ICTPlanRevision.objects.filter(
                Q(plan__cycle__owner=user)
                | Q(plan__cycle__team_memberships__user=user, plan__cycle__team_memberships__active=True)
                | Q(submitted_by=user)
                | Q(decision_recorder=user)
            )
            .select_related("plan__cycle", "submitted_by", "decision_recorder")
            .distinct()
        )
        periods = (
            PlanningMonitoringPeriod.objects.filter(
                Q(plan_revision__plan__cycle__owner=user)
                | Q(
                    plan_revision__plan__cycle__team_memberships__user=user,
                    plan_revision__plan__cycle__team_memberships__active=True,
                )
                | Q(submitted_by=user)
                | Q(decision_recorder=user)
            )
            .select_related("plan_revision__plan__cycle", "submitted_by", "decision_recorder")
            .distinct()
        )
        needs = PlanningNeed.objects.filter(requester=user).select_related(
            "campaign__foundation__cycle", "unit"
        )
        if selected_unit is not None:
            foundations = foundations.filter(
                Q(cycle__scope="INSTITUTIONAL") | Q(cycle__covered_units=selected_unit)
            )
            plan_revisions = plan_revisions.filter(
                Q(plan__cycle__scope="INSTITUTIONAL") | Q(plan__cycle__covered_units=selected_unit)
            )
            periods = periods.filter(
                Q(plan_revision__plan__cycle__scope="INSTITUTIONAL")
                | Q(plan_revision__plan__cycle__covered_units=selected_unit)
            )
            needs = needs.filter(unit=selected_unit)
        foundations = foundations.exclude(state=PlanningFoundationState.READY)
        for item in foundations:
            if item.state in {
                PlanningFoundationState.PREPARATION_REVIEW,
                PlanningFoundationState.INVENTORY_REVIEW,
            }:
                if item.decision_recorder_id == user.pk:
                    group, state, urgency = "review", "Registrar deliberação", 1
                else:
                    group, state, urgency = "follow", f"Aguardando {item.decision_recorder}", 2
            else:
                group, state, urgency = "execute", item.get_state_display(), 1
            append(
                identity=f"planning-foundation:{item.pk}",
                domain="Planejamento de TIC",
                title=f"{item.cycle.code} · base comum {item.revision}",
                unit=selected_unit,
                state=state,
                url=f"{reverse('management:planning-cycle-detail', args=[item.cycle_id])}?tab={'needs' if item.state in {PlanningFoundationState.DIAGNOSIS_DRAFT, PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.INVENTORY_RETURNED} else 'preparation'}&foundation={item.pk}",
                group=group,
                urgency=urgency,
            )
        plan_revisions = plan_revisions.filter(
            state__in=[
                ICTPlanRevisionState.DRAFT,
                ICTPlanRevisionState.RETURNED,
                ICTPlanRevisionState.REVIEW,
            ]
        )
        for item in plan_revisions:
            if item.state == ICTPlanRevisionState.REVIEW:
                if item.decision_recorder_id == user.pk:
                    group, state, urgency = "review", "Registrar deliberação da minuta", 1
                else:
                    group, state, urgency = "follow", f"Aguardando {item.decision_recorder}", 2
            else:
                group, state, urgency = "execute", item.get_state_display(), 1
            append(
                identity=f"planning-revision:{item.pk}",
                domain="Planejamento de TIC",
                title=f"{item.plan.code} · revisão {item.revision}",
                unit=selected_unit,
                state=state,
                url=f"{reverse('management:planning-cycle-detail', args=[item.plan.cycle_id])}?tab=plan&section=approvals&revision={item.pk}",
                group=group,
                urgency=urgency,
            )
        periods = periods.filter(
            state__in=[
                PlanningMonitoringState.OPEN,
                PlanningMonitoringState.REVIEW,
                PlanningMonitoringState.RETURNED,
            ]
        )
        for item in periods:
            if item.state == PlanningMonitoringState.REVIEW:
                if item.decision_recorder_id == user.pk:
                    group, state, urgency = "review", "Deliberar acompanhamento", 1
                else:
                    group, state, urgency = "follow", f"Aguardando {item.decision_recorder}", 2
            else:
                group, state, urgency = "execute", item.get_state_display(), 1
            append(
                identity=f"planning-period:{item.pk}",
                domain="Planejamento de TIC",
                title=f"{item.plan_revision.plan.code} · {item.period_end:%m/%Y}",
                unit=selected_unit,
                state=state,
                url=reverse("management:planning-monitoring-detail", args=[item.pk]),
                group=group,
                urgency=urgency,
            )
        for item in needs.filter(state__in=[PlanningNeedState.DRAFT, PlanningNeedState.RETURNED]):
            if item.state == PlanningNeedState.DRAFT and (item.campaign.state != "OPEN" or item.campaign.ends_on < timezone.localdate()):
                continue
            append(
                identity=f"planning-need:{item.pk}",
                domain="Planejamento de TIC",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=item.get_state_display(),
                url=f"{reverse('management:planning-cycle-detail', args=[item.campaign.foundation.cycle_id])}?tab=needs&foundation={item.campaign.foundation_id}#need-{item.pk}",
                group="execute",
                urgency=0 if item.state == PlanningNeedState.RETURNED else 2,
            )

    if enabled("publicacoes"):
        from governance.services.publication import publication_unit_ids, scoped_publications

        publications = list(
            scoped_publications(user)
            .filter(
                Q(reviewer=user, state=PublicationState.REVIEW)
                | Q(
                    updated_by=user,
                    state__in=[PublicationState.DRAFT, PublicationState.RETURNED],
                )
                | Q(submitted_by=user, state=PublicationState.REVIEW)
            )
            .select_related("reviewer", "submitted_by", "updated_by")
        )
        publication_units = publication_unit_ids(publications)
        unit_cache = {
            str(unit.pk): unit
            for unit in OrganizationUnit.objects.filter(
                pk__in={unit_id for unit_id in publication_units.values() if unit_id}
            )
        }
        for item in publications:
            item_unit_id = publication_units.get(item.pk, "")
            if selected_unit is not None and item_unit_id != str(selected_unit.pk):
                continue
            if item.state == PublicationState.REVIEW and item.reviewer_id == user.pk:
                group, state, urgency = "review", "Revisar e publicar", 1
            elif item.state == PublicationState.REVIEW:
                group, state, urgency = "follow", f"Aguardando {item.reviewer}", 2
            else:
                group = "execute"
                state = (
                    "Corrigir e reenviar" if item.state == PublicationState.RETURNED else "Completar e enviar"
                )
                urgency = 0 if item.state == PublicationState.RETURNED else 2
            append(
                identity=f"publication:{item.pk}",
                domain="Publicações",
                title=item.title,
                unit=unit_cache.get(item_unit_id),
                state=state,
                url=reverse("management:publication-detail", args=[item.pk]),
                group=group,
                urgency=urgency,
            )

    return candidates


def collect_open_responsibilities(
    user,
    raw_unit: str = "",
    raw_domain: str = "",
    raw_group: str = "",
    raw_kind: str = "",
    *,
    include_internal: bool = False,
) -> dict:
    today = timezone.localdate()
    horizon = today + timedelta(days=ATTENTION_HORIZON_DAYS)
    access = _DashboardAccess(user)
    unit_ids = access.unit_ids()
    units, selected_unit = _resolve_unit(raw_unit.strip(), unit_ids)
    selected_domain = raw_domain.strip()
    if selected_domain and selected_domain not in PERSONAL_TASK_DOMAIN_LABELS:
        raise Http404("Domínio de pendências inválido.")
    selected_group = raw_group.strip()
    if selected_group and selected_group not in PERSONAL_TASK_GROUP_LABELS:
        raise Http404("Grupo de pendências inválido.")
    selected_kind = raw_kind.strip()
    if selected_kind not in {"", "followup"}:
        selected_kind = ""

    records: dict[str, list] = defaultdict(list)

    def enabled(_domain: str) -> bool:
        # A caixa de entrada é montada uma vez para que contagens e filtros
        # sejam sempre derivados do mesmo conjunto de responsabilidades.
        return True

    if enabled("estrategia"):
        records["objectives"] = [
            item
            for item in _dashboard_objectives(user, selected_unit)
            if item.owner_id == user.pk
            and item.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
            and (item.status == ObjectiveStatus.AT_RISK or item.target_date < today)
        ]
    if enabled("decisoes"):
        records["decisions"] = list(
            _scoped(GovernanceDecision.objects.all(), selected_unit, unit_ids)
            .filter(owner=user)
            .exclude(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
            .select_related("unit")
        )
    if enabled("riscos"):
        _, high_threshold, _ = _risk_policy_thresholds()
        records["risks"] = list(
            _scoped(GovernanceRisk.objects.exclude(status=RiskStatus.CLOSED), selected_unit, unit_ids)
            .filter(owner=user)
            .annotate(
                _dashboard_score=ExpressionWrapper(
                    F("residual_probability") * F("residual_impact"),
                    output_field=IntegerField(),
                )
            )
            .filter(Q(_dashboard_score__gte=high_threshold) | Q(next_review__lt=today))
            .select_related("unit")
        )
    if enabled("indicadores"):
        records["indicators"] = list(
            _with_indicator_result(
                _scoped(
                    PerformanceIndicator.objects.filter(active=True, owner=user),
                    selected_unit,
                    unit_ids,
                ),
                user,
                access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES),
            )
            .filter(
                _dashboard_result__in=[
                    MeasurementResult.WARNING,
                    MeasurementResult.MISSED,
                    "NO_DATA",
                ]
            )
            .exclude(
                measurements__measured_by=user,
                measurements__state__in=[
                    MeasurementState.DRAFT,
                    MeasurementState.REVIEW,
                    MeasurementState.RETURNED,
                ],
            )
            .distinct()
            .select_related("unit")
        )
    if enabled("mudancas"):
        records["changes"] = list(
            _scoped(ChangeAssessment.objects.all(), selected_unit, unit_ids)
            .filter(
                owner=user,
                status=ChangeStatus.APPROVED,
            )
            .select_related("unit")
        )
    if enabled("continuidade"):
        records["plans"] = list(
            _scoped(
                ContinuityPlan.objects.filter(
                    status__in=[
                        ContinuityPlanStatus.APPROVED,
                        ContinuityPlanStatus.REVIEW_REQUIRED,
                    ]
                ),
                selected_unit,
                unit_ids,
            )
            .filter(owner=user)
            .filter(
                Q(next_review__lt=today)
                | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
                | Q(next_review__lte=horizon)
            )
            .select_related("unit")
        )
    if enabled("processos"):
        records["processes"] = list(
            _scoped(ITProcess.objects.all(), selected_unit, unit_ids)
            .filter(owner=user, next_review__lte=horizon)
            .exclude(lifecycle=Lifecycle.RETIRED)
            .select_related("unit")
        )
    if enabled("contratos") or enabled("obrigacoes"):
        contract_queryset = _scoped(Contract.objects.all(), selected_unit, unit_ids)
        if enabled("contratos"):
            renewal_settings = GovernanceSettings.load()
            records["contracts"] = list(
                _with_contract_renewal_state(
                    contract_queryset.filter(active=True),
                    today=today,
                    settings=renewal_settings,
                )
                .filter(
                    _dashboard_renewal_state__in=[
                        RenewalState.START,
                        RenewalState.URGENT,
                        RenewalState.EXPIRED,
                        RenewalState.NO_DATE,
                    ],
                    assignments__active=True,
                    assignments__user=user,
                )
                .select_related("unit")
                .prefetch_related("assignments")
                .distinct()
            )
        if enabled("obrigacoes"):
            records["obligations"] = list(
                ContractObligation.objects.filter(
                    contract_id__in=contract_queryset.order_by().values("pk"),
                    owner=user,
                    status=ObligationStatus.PENDING,
                ).select_related("contract__unit")
            )
    if enabled("documentos-direcionadores"):
        guiding_document_attention_filter = Q(
            current_revision__state=GuidingDocumentRevisionState.APPROVED,
            current_revision__next_review__lte=today,
        ) | Q(
            current_revision__state=GuidingDocumentRevisionState.APPROVED,
            current_revision__effective_to__lt=today,
        )
        records["guiding_documents"] = list(
            _scoped_guiding_documents(user, selected_unit, access)
            .filter(owner=user)
            .filter(guiding_document_attention_filter)
        )
    if enabled("fornecedores"):
        records["evaluations"] = list(
            _scoped(
                SupplierEvaluation.objects.filter(
                    state=EvaluationState.APPROVED,
                    action_completed_at__isnull=True,
                ),
                selected_unit,
                unit_ids,
            )
            .filter(
                evaluator=user,
                action_due__lte=horizon,
            )
            .exclude(action_plan="")
            .select_related("unit", "supplier")
        )

    compliance_access = False
    if enabled("conformidade"):
        compliance_unit_ids = access.capability_unit_ids(CapabilityCode.COMPLIANCE_VIEW)
        scoped_assessments = ControlAssessment.objects.select_related(
            "campaign__program__unit",
            "program_control__control",
        )
        if compliance_unit_ids is not None:
            scoped_assessments = scoped_assessments.filter(
                Q(campaign__program__unit_id__in=compliance_unit_ids) | Q(executor=user)
            ).distinct()
        if selected_unit is not None:
            scoped_assessments = scoped_assessments.filter(campaign__program__unit=selected_unit)
        compliance_access = not (not access.is_superuser and access.has_role(Role.AUDITOR)) and (
            access.has_capability(
                CapabilityCode.COMPLIANCE_VIEW,
                unit_id=str(selected_unit.pk) if selected_unit is not None else None,
            )
            or scoped_assessments.filter(Q(executor=user) | Q(reviewer=user)).exists()
            or ExternalAuditDiligence.objects.filter(owner=user).exists()
            or ComplianceFinding.objects.filter(owner=user).exists()
            or FindingAction.objects.filter(owner=user).exists()
        )
        if compliance_access:
            programs = ComplianceProgram.objects.all()
            if compliance_unit_ids is not None:
                programs = programs.filter(unit_id__in=compliance_unit_ids)
            if selected_unit is not None:
                programs = programs.filter(unit=selected_unit)
            personal_findings = ComplianceFinding.objects.filter(owner=user)
            if selected_unit is not None:
                personal_findings = personal_findings.filter(program__unit=selected_unit)
            records["findings"] = list(
                _dashboard_findings(personal_findings)
                .filter(
                    Q(response_due_date__lt=today, _dashboard_response_sent=False)
                    | (
                        ~Q(status__in=FINAL_FINDING_STATUSES)
                        & (
                            Q(remediation_due_date__lt=today)
                            | Q(
                                severity__in=[
                                    FindingSeverity.HIGH,
                                    FindingSeverity.CRITICAL,
                                ]
                            )
                        )
                    )
                )
                .select_related("program__unit")
            )
            personal_diligences = ExternalAuditDiligence.objects.filter(
                owner=user,
                status__in=[
                    ExternalAuditDiligenceStatus.RECEIVED,
                    ExternalAuditDiligenceStatus.IN_PROGRESS,
                    ExternalAuditDiligenceStatus.UNDER_REVIEW,
                ],
            )
            if selected_unit is not None:
                personal_diligences = personal_diligences.filter(engagement__program__unit=selected_unit)
            records["diligences"] = list(personal_diligences.select_related("engagement__program__unit"))
            personal_actions = FindingAction.objects.filter(owner=user).exclude(
                status=FindingActionStatus.COMPLETED
            )
            if selected_unit is not None:
                personal_actions = personal_actions.filter(finding__program__unit=selected_unit)
            records["actions"] = list(personal_actions.select_related("finding__program__unit"))
            records["assessments"] = list(
                scoped_assessments.filter(campaign__status=CampaignStatus.ACTIVE)
                .exclude(state=AssessmentState.APPROVED)
                .filter(Q(executor=user) | Q(reviewer=user))
                .distinct()
            )

    candidates = _personal_task_candidates(
        user,
        today=today,
        horizon=horizon,
        records=records,
        compliance_access=compliance_access,
    )
    candidates.extend(
        _workflow_task_candidates(
            user,
            selected_unit=selected_unit,
            unit_ids=unit_ids,
            enabled=enabled,
        )
    )
    all_tasks = _deduplicated_priorities(candidates, limit=None)
    domain_counts = Counter(item["domain_key"] for item in all_tasks)
    domain_tasks = (
        [item for item in all_tasks if item["domain_key"] == selected_domain]
        if selected_domain
        else all_tasks
    )
    kind_tasks = (
        [item for item in domain_tasks if item["kind"] == selected_kind]
        if selected_kind
        else domain_tasks
    )
    group_counts = Counter(item["group"] for item in kind_tasks)
    tasks = kind_tasks
    if selected_group:
        tasks = [item for item in tasks if item["group"] == selected_group]
    if not include_internal:
        tasks = _present_priorities(tasks)

    def task_url(*, group: str = "", domain: str = selected_domain) -> str:
        params = {
            key: value
            for key, value in {
                "domain": domain,
                "group": group,
                "kind": selected_kind,
            }.items()
            if value
        }
        query = urlencode(params)
        base = reverse("management:task-list")
        return f"{base}?{query}" if query else base

    return {
        "tasks": tasks,
        "task_groups": [
            {
                "key": key,
                "label": label,
                "count": group_counts[key],
                "url": task_url(group=key),
            }
            for key, label in PERSONAL_TASK_GROUPS
        ],
        "filters": {
            "units": units,
            "selected_unit": selected_unit,
            "selected_unit_id": str(selected_unit.pk) if selected_unit else "",
            "domains": [
                {
                    "key": key,
                    "label": label,
                    "count": domain_counts[key],
                    "url": task_url(domain=key),
                }
                for key, label in PERSONAL_TASK_DOMAINS
                if domain_counts[key]
            ],
            "domain_counts": dict(domain_counts),
            "selected_domain": selected_domain,
            "selected_group": selected_group,
            "selected_kind": selected_kind,
        },
    }


def build_management_dashboard(user, raw_unit: str = "") -> dict:
    today = timezone.localdate()
    horizon = today + timedelta(days=ATTENTION_HORIZON_DAYS)
    medium_threshold, high_threshold, critical_threshold = _risk_policy_thresholds()
    access = _DashboardAccess(user)
    unit_ids = access.unit_ids()
    units, selected_unit = _resolve_unit(raw_unit.strip(), unit_ids)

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

    decision_queryset = _scoped(GovernanceDecision.objects.all(), selected_unit, unit_ids)
    open_decision_filter = ~Q(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
    decision_priority_filter = open_decision_filter & Q(due_date__lte=horizon)
    decision_metrics = decision_queryset.aggregate(
        open=Count("pk", filter=open_decision_filter),
        overdue=Count("pk", filter=open_decision_filter & Q(due_date__lt=today)),
    )
    decisions_open = decision_metrics["open"]
    decisions_overdue = decision_metrics["overdue"]
    decisions = _bounded_records(
        decision_queryset.select_related("unit", "owner", "decision_body"),
        decision_priority_filter,
        ordering=(F("due_date").asc(nulls_last=True), "reference", "title"),
    )

    risk_queryset = _scoped(GovernanceRisk.objects.all(), selected_unit, unit_ids).exclude(
        status=RiskStatus.CLOSED
    )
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
    risk_cells = Counter(
        {
            (probability, impact): count
            for probability, impact, count in risk_queryset.values("residual_probability", "residual_impact")
            .annotate(total=Count("pk"))
            .values_list("residual_probability", "residual_impact", "total")
        }
    )
    open_risk_count = sum(risk_cells.values())
    high_risk_count = sum(
        count
        for (probability, impact), count in risk_cells.items()
        if probability * impact >= high_threshold
    )

    indicator_queryset = _with_indicator_result(
        _scoped(PerformanceIndicator.objects.filter(active=True), selected_unit, unit_ids),
        user,
        access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES),
    )
    indicator_counts = Counter(
        dict(
            indicator_queryset.values("_dashboard_result")
            .annotate(total=Count("pk"))
            .values_list("_dashboard_result", "total")
        )
    )
    active_indicator_count = sum(indicator_counts.values())
    indicator_priority_filter = Q(
        _dashboard_result__in=[
            MeasurementResult.WARNING,
            MeasurementResult.MISSED,
            "NO_DATA",
        ]
    )
    indicators = _bounded_records(
        indicator_queryset.select_related("unit", "owner", "unit_of_measure"),
        indicator_priority_filter,
        ordering=(
            "_dashboard_urgency",
            F("_dashboard_period_end").asc(nulls_last=True),
            "code",
            "name",
        ),
    )
    indicators_without_data = indicator_counts["NO_DATA"]
    indicators_attention = (
        indicator_counts[MeasurementResult.WARNING] + indicator_counts[MeasurementResult.MISSED]
    )

    change_queryset = _scoped(ChangeAssessment.objects.all(), selected_unit, unit_ids).annotate(
        _dashboard_urgency=Case(
            When(status=ChangeStatus.ASSESSED, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    )
    changes_waiting = change_queryset.filter(status=ChangeStatus.ASSESSED).count()
    changes = _bounded_records(
        change_queryset.select_related("unit", "owner", "change_type"),
        Q(status=ChangeStatus.ASSESSED),
        ordering=("_dashboard_urgency", "planned_start", "external_reference", "title"),
    )

    plan_queryset = _scoped(
        ContinuityPlan.objects.filter(
            status__in=[
                ContinuityPlanStatus.APPROVED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
            ]
        ),
        selected_unit,
        unit_ids,
    ).annotate(
        _dashboard_urgency=Case(
            When(next_review__lt=today, then=Value(0)),
            When(status=ContinuityPlanStatus.REVIEW_REQUIRED, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    )
    plan_attention_filter = Q(next_review__lt=today) | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
    plan_metrics = plan_queryset.aggregate(
        active=Count("pk"),
        attention=Count("pk", filter=plan_attention_filter),
    )
    active_plan_count = plan_metrics["active"]
    attention_plan_count = plan_metrics["attention"]
    plan_candidates = plan_attention_filter | Q(next_review__lte=horizon)
    plans = _bounded_records(
        plan_queryset.select_related("unit", "owner", "service", "process", "strategy"),
        plan_candidates,
        ordering=("_dashboard_urgency", "next_review", "code", "title"),
    )

    service_queryset = _scoped(Service.objects.all(), selected_unit, unit_ids)
    service_counts = service_queryset.aggregate(
        active=Count("pk", filter=Q(lifecycle=Lifecycle.ACTIVE)),
        critical=Count(
            "pk",
            filter=Q(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"]),
        ),
    )

    process_queryset = _scoped(ITProcess.objects.all(), selected_unit, unit_ids)
    process_counts = process_queryset.aggregate(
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

    contract_queryset = _scoped(Contract.objects.all(), selected_unit, unit_ids)
    renewal_settings = GovernanceSettings.load()
    active_contract_queryset = _with_contract_renewal_state(
        contract_queryset.filter(active=True),
        today=today,
        settings=renewal_settings,
    )
    money_field = DecimalField(max_digits=18, decimal_places=2)
    renewal_rows = active_contract_queryset.values("_dashboard_renewal_state").annotate(
        total=Count("pk"),
        value=Coalesce(Sum("current_value"), Value(Decimal("0")), output_field=money_field),
    )
    renewal_counts = Counter()
    renewal_values = defaultdict(lambda: Decimal("0"))
    for row in renewal_rows:
        renewal_counts[row["_dashboard_renewal_state"]] = row["total"]
        renewal_values[row["_dashboard_renewal_state"]] = row["value"]
    contract_metrics = {
        "total": sum(renewal_counts.values()),
        "portfolio_value": sum(renewal_values.values(), Decimal("0")),
    }
    critical_action_contract_queryset = _critical_contracts_requiring_action(
        active_contract_queryset,
        services=service_queryset,
    )
    critical_action_counts = Counter(
        dict(
            critical_action_contract_queryset.values("_dashboard_renewal_state")
            .annotate(total=Count("pk"))
            .values_list("_dashboard_renewal_state", "total")
        )
    )
    critical_action_total = sum(critical_action_counts.values())
    contract_candidates = active_contract_queryset.select_related("unit", "supplier").prefetch_related(
        "assignments"
    )
    action_contracts = _bounded_records(
        contract_candidates,
        Q(_dashboard_renewal_state__in=CONTRACT_ACTION_STATES),
        ordering=(F("current_end_date").asc(nulls_last=True), "number", "year"),
    )
    current_value = contract_metrics["portfolio_value"]

    contract_ids = contract_queryset.order_by().values("pk")
    obligation_queryset = ContractObligation.objects.filter(contract_id__in=contract_ids)
    pending_obligation_filter = Q(status=ObligationStatus.PENDING)
    obligations = _bounded_records(
        obligation_queryset.select_related("contract__unit", "owner"),
        pending_obligation_filter & Q(due_date__lte=horizon),
        ordering=(F("due_date").asc(nulls_last=True), "title"),
    )

    supplier_queryset = Supplier.objects.all()
    if unit_ids is not None:
        supplier_queryset = supplier_queryset.filter(contracts__unit_id__in=unit_ids).distinct()
    if selected_unit is not None:
        supplier_queryset = supplier_queryset.filter(contracts__unit=selected_unit).distinct()
    supplier_metrics = supplier_queryset.aggregate(
        total=Count("pk", distinct=True),
        blocked=Count("pk", filter=Q(status=SupplierStatus.BLOCKED), distinct=True),
    )
    supplier_count = supplier_metrics["total"]
    blocked_supplier_count = supplier_metrics["blocked"]
    supplier_ids = supplier_queryset.order_by().values("pk")

    guiding_document_queryset = _scoped_guiding_documents(user, selected_unit, access)
    guiding_document_attention_filter = Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__next_review__lte=today,
    ) | Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__effective_to__lt=today,
    )
    guiding_documents_attention = guiding_document_queryset.filter(guiding_document_attention_filter).count()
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

    latest_evaluation = SupplierEvaluation.objects.filter(
        supplier_id=OuterRef("supplier_id"),
        unit_id=OuterRef("unit_id"),
        state=EvaluationState.APPROVED,
    ).order_by("-period_end", "-approved_at", "-pk")
    approved_evaluation_queryset = _scoped(
        SupplierEvaluation.objects.filter(state=EvaluationState.APPROVED),
        selected_unit,
        unit_ids,
    )
    latest_evaluation_queryset = approved_evaluation_queryset.filter(
        pk=Subquery(latest_evaluation.values("pk")[:1])
    )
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
            ("NO_DATA", "Sem medição aprovada", indicators_without_data, "neutral"),
        ]
    )
    for segment in indicator_segments:
        segment["url"] = _filtered_url(
            "management:indicator-list",
            result=segment["key"],
        )
    compliance_unit_ids = access.capability_unit_ids(CapabilityCode.COMPLIANCE_VIEW)
    all_scoped_assessments = ControlAssessment.objects.select_related(
        "campaign__program__unit",
        "program_control__control",
        "executor",
        "reviewer",
    )
    if compliance_unit_ids is not None:
        all_scoped_assessments = all_scoped_assessments.filter(
            Q(campaign__program__unit_id__in=compliance_unit_ids) | Q(executor=user)
        ).distinct()
    if selected_unit is not None:
        all_scoped_assessments = all_scoped_assessments.filter(campaign__program__unit=selected_unit)
    compliance_access = not (not access.is_superuser and access.has_role(Role.AUDITOR)) and (
        access.has_capability(
            CapabilityCode.COMPLIANCE_VIEW,
            unit_id=str(selected_unit.pk) if selected_unit is not None else None,
        )
        or all_scoped_assessments.filter(Q(executor=user) | Q(reviewer=user)).exists()
        or ExternalAuditDiligence.objects.filter(owner=user).exists()
        or ComplianceFinding.objects.filter(owner=user).exists()
        or FindingAction.objects.filter(owner=user).exists()
    )
    programs = ComplianceProgram.objects.select_related(
        "unit", "parent", "current_baseline", "current_baseline__release"
    )
    if compliance_unit_ids is not None:
        programs = programs.filter(unit_id__in=compliance_unit_ids)
    if selected_unit is not None:
        programs = programs.filter(unit=selected_unit)
    if compliance_access:
        posture = compliance_posture(programs)
        compliance_results = Counter()
        for row in posture["classification_rows"]:
            compliance_results.update(row["results"])
        finding_priority_filter = Q(
            response_due_date__lt=today,
            _dashboard_response_sent=False,
        ) | (
            ~Q(status__in=FINAL_FINDING_STATUSES)
            & (
                Q(remediation_due_date__lt=today)
                | Q(severity__in=[FindingSeverity.HIGH, FindingSeverity.CRITICAL])
            )
        )
        findings = _bounded_records(
            _dashboard_findings(ComplianceFinding.objects.filter(program__in=programs)).select_related(
                "program__unit",
                "assessment__program_control__control",
                "external_report",
                "owner",
            ),
            finding_priority_filter,
            ordering=(F("_dashboard_due_date").asc(nulls_last=True), "title"),
        )
        assessment_candidates = _bounded_records(
            all_scoped_assessments.filter(campaign__status=CampaignStatus.ACTIVE)
            .exclude(state=AssessmentState.APPROVED)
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
    compliance_segments = _segments(
        [
            ("CONFORME", "Conforme", compliance_results["CONFORME"], "success"),
            ("PARCIAL", "Parcialmente conforme", compliance_results["PARCIAL"], "warning"),
            ("NAO_CONFORME", "Não conforme", compliance_results["NAO_CONFORME"], "danger"),
            ("NAO_APLICAVEL", "Não aplicável", compliance_results["NAO_APLICAVEL"], "neutral"),
        ]
    )
    for segment in compliance_segments:
        segment["url"] = _filtered_url(
            "compliance:effective-control-list",
            result=segment["key"],
        )

    renewal_segments = _segments(
        [
            (
                RenewalState.ON_TRACK,
                RenewalState.ON_TRACK.label,
                renewal_counts[RenewalState.ON_TRACK],
                "success",
            ),
            (
                RenewalState.RENEWING,
                RenewalState.RENEWING.label,
                renewal_counts[RenewalState.RENEWING],
                "info",
            ),
            (RenewalState.START, RenewalState.START.label, renewal_counts[RenewalState.START], "warning"),
            (RenewalState.URGENT, RenewalState.URGENT.label, renewal_counts[RenewalState.URGENT], "danger"),
            (
                RenewalState.EXPIRED,
                RenewalState.EXPIRED.label,
                renewal_counts[RenewalState.EXPIRED],
                "danger",
            ),
            (
                RenewalState.NO_DATE,
                RenewalState.NO_DATE.label,
                renewal_counts[RenewalState.NO_DATE],
                "neutral",
            ),
            (
                RenewalState.NO_RENEWAL,
                RenewalState.NO_RENEWAL.label,
                renewal_counts[RenewalState.NO_RENEWAL],
                "neutral",
            ),
        ]
    )
    for segment in renewal_segments:
        segment["url"] = _filtered_url(
            "management:contract-list",
            focus="active",
            state=segment["key"],
        )

    publication_queryset = Publication.objects.all()
    if unit_ids is not None:
        visible_service_ids = Service.objects.filter(unit_id__in=unit_ids).values("id")
        visible_process_ids = ITProcess.objects.filter(unit_id__in=unit_ids).values("id")
        visible_contract_ids = Contract.objects.filter(unit_id__in=unit_ids).values("id")
        visible_indicator_ids = PerformanceIndicator.objects.filter(
            unit_id__in=unit_ids
        ).values("id")
        visible_guiding_document_ids = GuidingDocument.objects.filter(
            Q(unit__isnull=True) | Q(unit_id__in=unit_ids)
        ).values("id")
        publication_queryset = publication_queryset.filter(
            Q(resource_type=PublicationResource.SERVICE, resource_id__in=visible_service_ids)
            | Q(resource_type=PublicationResource.PROCESS, resource_id__in=visible_process_ids)
            | Q(resource_type=PublicationResource.CONTRACT, resource_id__in=visible_contract_ids)
            | Q(resource_type=PublicationResource.INDICATOR, resource_id__in=visible_indicator_ids)
            | Q(resource_type=PublicationResource.GUIDING_DOCUMENT, resource_id__in=visible_guiding_document_ids)
        )
    if selected_unit is not None:
        service_ids = service_queryset.order_by().values("pk")
        process_ids = process_queryset.order_by().values("pk")
        indicator_ids = PerformanceIndicator.objects.filter(unit=selected_unit).values("pk")
        guiding_document_ids = guiding_document_queryset.order_by().values("pk")
        publication_queryset = publication_queryset.filter(
            Q(resource_type=PublicationResource.SERVICE, resource_id__in=service_ids)
            | Q(resource_type=PublicationResource.PROCESS, resource_id__in=process_ids)
            | Q(resource_type=PublicationResource.CONTRACT, resource_id__in=contract_ids)
            | Q(resource_type=PublicationResource.SUPPLIER, resource_id__in=supplier_ids)
            | Q(resource_type=PublicationResource.INDICATOR, resource_id__in=indicator_ids)
            | Q(resource_type=PublicationResource.GUIDING_DOCUMENT, resource_id__in=guiding_document_ids)
        )
    publication_counts = publication_queryset.aggregate(
        review=Count("pk", filter=Q(state=PublicationState.REVIEW)),
        draft=Count("pk", filter=Q(state=PublicationState.DRAFT)),
    )

    topology_nodes = TopologyNode.objects.all()
    if unit_ids is not None:
        topology_nodes = topology_nodes.filter(
            Q(unit_id__in=unit_ids) | Q(supplier__contracts__unit_id__in=unit_ids)
        ).distinct()
    if selected_unit is not None:
        topology_nodes = topology_nodes.filter(
            Q(unit=selected_unit) | Q(supplier_id__in=supplier_ids)
        ).distinct()
    topology_node_ids = topology_nodes.values("pk")
    topology_node_count = topology_nodes.filter(active=True).count()
    topology_edge_count = TopologyEdge.objects.filter(
        source_id__in=topology_node_ids,
        target_id__in=topology_node_ids,
    ).count()

    priorities = []
    for item in attention_objectives:
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="Estratégia",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Prazo vencido" if item.is_overdue else item.get_status_display(),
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
                    domain="Decisões",
                    title=f"{item.reference} · {item.title}",
                    unit=item.unit,
                    state="Prazo vencido" if item.is_overdue else item.get_status_display(),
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
                domain="Riscos",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else f"Risco {item.residual_level.lower()}",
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
                    domain="Indicadores",
                    title=f"{item.code} · {item.name}",
                    unit=item.unit,
                    state="Sem medição aprovada",
                    url=reverse("management:indicator-detail", args=[item.pk]),
                    urgency=2,
                    assignees=[item.owner_id],
                )
            )
        elif item._dashboard_result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            priorities.append(
                _priority_item(
                    identity=item.pk,
                    domain="Indicadores",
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
                domain="Contratos",
                title=f"Contrato {item.display_number}",
                unit=item.unit,
                state=RenewalState(renewal_state).label,
                url=reverse("management:contract-detail", args=[item.pk]),
                urgency=0
                if renewal_state == RenewalState.EXPIRED
                else 1
                if renewal_state == RenewalState.URGENT
                else 2,
                due_date=item.current_end_date,
                assignees=[assignment.user_id for assignment in item.assignments.all() if assignment.active],
            )
        )
    for item in obligations:
        if item.status != ObligationStatus.PENDING or not item.due_date or item.due_date > horizon:
            continue
        priorities.append(
            _priority_item(
                identity=item.pk,
                domain="Obrigações",
                title=item.title,
                unit=item.contract.unit,
                state="Prazo vencido" if item.is_overdue else item.get_status_display(),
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
                domain="Processos",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else "Revisão próxima",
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
                domain="Continuidade",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state="Revisão vencida" if item.review_overdue else item.get_status_display(),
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
                domain="Documentos direcionadores",
                title=f"{item.code} · {revision.title}",
                unit=item.unit,
                state="Vigência expirada" if revision.effective_status == "EXPIRED" else "Revisão vencida",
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
                domain="Mudanças",
                title=f"{item.external_reference} · {item.title}",
                unit=item.unit,
                state="Aguardando decisão",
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
                domain="Fornecedores",
                title=f"Plano de ação · {item.supplier.legal_name}",
                unit=item.unit,
                state="Prazo vencido" if item.action_due < today else "Prazo próximo",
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
                    domain="Conformidade",
                    title=f"Avaliação · {item.program_control.control.code}",
                    unit=item.campaign.program.unit,
                    state="Prazo vencido" if item.overdue else item.get_state_display(),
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
                    domain="Conformidade",
                    title=f"Achado · {item.title}",
                    unit=item.program.unit,
                    state=state,
                    url=reverse("compliance:finding-detail", args=[item.pk]),
                    urgency=urgency,
                    due_date=due_date,
                    assignees=[item.owner_id],
                )
            )

    can_view_jobs = access.has_capability(CapabilityCode.JOBS_VIEW, unit_id="")
    jobs_dead = BackgroundJob.objects.filter(status="DEAD").count() if can_view_jobs else 0

    kpis = [
        {
            "label": "Objetivos em atenção",
            "value": attention_objective_count,
            "detail": f"de {open_objective_count} objetivo(s) aberto(s)",
            "icon": "target",
            "tone": "attention" if attention_objective_count else "default",
            "url": reverse("management:objective-list"),
            "value_url": _filtered_url("management:objective-list", focus="attention"),
            "detail_url": _filtered_url("management:objective-list", focus="open"),
            "format": "number",
        },
        {
            "label": "Riscos altos ou críticos",
            "value": high_risk_count,
            "detail": f"de {open_risk_count} risco(s) aberto(s)",
            "icon": "risk",
            "tone": "danger" if high_risk_count else "default",
            "url": reverse("management:risk-list"),
            "value_url": _filtered_url("management:risk-list", focus="high"),
            "detail_url": _filtered_url("management:risk-list", focus="open"),
            "format": "number",
        },
        {
            "label": "Indicadores em atenção",
            "value": indicators_attention,
            "detail": f"{indicators_without_data} sem medição aprovada",
            "icon": "indicator",
            "tone": "attention" if indicators_attention or indicators_without_data else "default",
            "url": reverse("management:indicator-list"),
            "value_url": _filtered_url("management:indicator-list", focus="attention"),
            "detail_url": _filtered_url("management:indicator-list", result="NO_DATA"),
            "format": "number",
        },
        {
            "label": "Cobertura de conformidade",
            "value": posture["coverage"] if compliance_state != "restricted" else None,
            "detail": (
                f"{compliance_results['PARCIAL'] + compliance_results['NAO_CONFORME']} resultado(s) em atenção"
                if compliance_state == "ready"
                else "Sem controles efetivos"
                if compliance_state == "empty"
                else "Módulo não autorizado"
            ),
            "icon": "check-circle",
            "tone": "attention"
            if compliance_results["PARCIAL"] or compliance_results["NAO_CONFORME"]
            else "default",
            "url": reverse("compliance:compliance-dashboard"),
            "value_url": _filtered_url(
                "compliance:effective-control-list", evaluation="evaluated"
            ),
            "detail_url": _filtered_url(
                "compliance:effective-control-list", result="attention"
            ),
            "format": "percent",
            "state": compliance_state,
        },
        {
            "label": "Continuidade em atenção",
            "value": attention_plan_count,
            "detail": f"de {active_plan_count} plano(s) vigente(s)",
            "icon": "continuity",
            "tone": "attention" if attention_plan_count else "default",
            "url": reverse("management:continuity-list"),
            "value_url": _filtered_url("management:continuity-list", focus="attention"),
            "detail_url": _filtered_url("management:continuity-list", focus="active"),
            "format": "number",
        },
        {
            "label": "Contratos críticos exigindo ação",
            "value": critical_action_total,
            "detail": (
                f"{critical_action_counts[RenewalState.URGENT]} urgente(s) · "
                f"{critical_action_counts[RenewalState.EXPIRED]} vencido(s) · "
                f"{critical_action_counts[RenewalState.NO_DATE]} sem data"
            ),
            "icon": "contracts",
            "tone": "danger" if critical_action_total else "default",
            "url": _filtered_url("management:contract-list", focus="critical-action"),
            "value_url": _filtered_url("management:contract-list", focus="critical-action"),
            "detail_url": _filtered_url("management:contract-list", focus="critical-action"),
            "format": "number",
        },
    ]

    domain_overview = [
        {
            "title": "Direção e governança",
            "icon": "governance",
            "url": reverse("management:governance-dashboard"),
            "items": [
                {
                    "label": "Decisões abertas",
                    "value": decisions_open,
                    "url": _filtered_url("management:decision-list", focus="open"),
                    "details": [
                        {
                            "value": decisions_overdue,
                            "label": "vencida(s)",
                            "url": _filtered_url("management:decision-list", focus="overdue"),
                        }
                    ],
                },
                {
                    "label": "Documentos direcionadores em atenção",
                    "value": guiding_documents_attention,
                    "url": _filtered_url("management:guiding-document-list", focus="attention"),
                },
                {
                    "label": "Lacunas RASCI",
                    "value": rasci_gaps,
                    "state": compliance_state,
                    "url": _filtered_url(
                        "compliance:effective-control-list", issue="rasci-gap"
                    ),
                },
            ],
        },
        {
            "title": "Portfólio",
            "icon": "briefcase",
            "url": reverse("management:service-list"),
            "items": [
                {
                    "label": "Serviços ativos",
                    "value": service_counts["active"],
                    "url": _filtered_url("management:service-list", focus="active"),
                    "details": [
                        {
                            "value": service_counts["critical"],
                            "label": "críticos/altos",
                            "url": _filtered_url("management:service-list", focus="high"),
                        }
                    ],
                },
                {
                    "label": "Processos ativos",
                    "value": process_counts["active"],
                    "url": _filtered_url("management:process-list", focus="active"),
                    "details": [
                        {
                            "value": process_counts["critical"],
                            "label": "críticos/altos",
                            "url": _filtered_url("management:process-list", focus="high"),
                        },
                        {
                            "value": process_counts["overdue"],
                            "label": "revisão(ões) vencida(s)",
                            "url": _filtered_url("management:process-list", focus="overdue"),
                        },
                    ],
                },
                {
                    "label": "Fornecedores visíveis",
                    "value": supplier_count,
                    "detail": f"{blocked_supplier_count} impedido(s)",
                    "url": _filtered_url("management:supplier-list", focus="visible"),
                    "details": [
                        {
                            "value": blocked_supplier_count,
                            "label": "impedido(s)",
                            "url": _filtered_url("management:supplier-list", focus="blocked"),
                        }
                    ],
                },
                {
                    "label": "Contratos ativos",
                    "value": contract_metrics["total"],
                    "detail": current_value,
                    "detail_format": "currency",
                    "url": _filtered_url("management:contract-list", focus="active"),
                    "details": [
                        {
                            "value": current_value,
                            "format": "currency",
                            "label": "sob gestão",
                            "url": _filtered_url("management:contract-list", focus="active"),
                        }
                    ],
                },
            ],
        },
        {
            "title": "Operação e resiliência",
            "icon": "continuity",
            "url": reverse("management:continuity-list"),
            "items": [
                {
                    "label": "Mudanças aguardando decisão",
                    "value": changes_waiting,
                    "url": _filtered_url("management:change-list", focus="action-required"),
                },
                {
                    "label": "Planos de continuidade em atenção",
                    "value": attention_plan_count,
                    "url": _filtered_url("management:continuity-list", focus="attention"),
                },
                {
                    "label": "Ações de fornecedores vencidas",
                    "value": supplier_actions_overdue,
                    "url": _filtered_url("management:supplier-evaluation-list", focus="overdue"),
                },
                {
                    "label": "Nota média dos fornecedores",
                    "value": average_supplier_score,
                    "format": "decimal",
                    "state": "ready" if average_supplier_score is not None else "empty",
                    "url": _filtered_url(
                        "management:supplier-evaluation-list", focus="latest-approved"
                    ),
                },
            ],
        },
        {
            "title": "Topologia e publicação",
            "icon": "topology",
            "url": reverse("management:topology"),
            "items": [
                {
                    "label": "Nós ativos mapeados",
                    "value": topology_node_count,
                    "url": _filtered_url("management:topology-inventory-list", type="nodes"),
                },
                {
                    "label": "Relações mapeadas",
                    "value": topology_edge_count,
                    "url": _filtered_url("management:topology-inventory-list", type="relations"),
                },
                {
                    "label": "Publicações em revisão",
                    "value": publication_counts["review"],
                    "url": _filtered_url(
                        "management:publication-list", state=PublicationState.REVIEW
                    ),
                },
                {
                    "label": "Rascunhos editoriais",
                    "value": publication_counts["draft"],
                    "url": _filtered_url(
                        "management:publication-list", state=PublicationState.DRAFT
                    ),
                },
            ],
        },
    ]

    from work.models import ProjectStatus as WorkProjectStatus
    from work.models import TaskStatus as WorkTaskStatus
    from work.permissions import can_claim_task, project_queryset_for_user, task_queryset_for_user

    work_projects = project_queryset_for_user(user).exclude(
        status__in=[WorkProjectStatus.COMPLETED, WorkProjectStatus.CANCELLED]
    ).prefetch_related("tasks")
    work_tasks = task_queryset_for_user(user)
    if selected_unit is not None:
        work_projects = work_projects.filter(unit=selected_unit)
        work_tasks = work_tasks.filter(unit=selected_unit)
    active_projects = list(work_projects.filter(status=WorkProjectStatus.ACTIVE))
    work_summary = {
        "active_projects": len(active_projects),
        "attention_projects": sum(
            project.health in {"OVERDUE", "ATTENTION"} for project in active_projects
        ),
        "own_overdue_tasks": work_tasks.filter(
            assignee=user,
            due_date__lt=today,
        )
        .exclude(status__in=[WorkTaskStatus.DONE, WorkTaskStatus.CANCELLED])
        .count(),
        "available_pools": sum(
            can_claim_task(user, task)
            for task in work_tasks.filter(assignee__isnull=True, status=WorkTaskStatus.TODO)
        ),
    }

    return {
        "filters": {
            "units": units,
            "selected_unit": selected_unit,
            "selected_unit_id": str(selected_unit.pk) if selected_unit else "",
            "scope_label": selected_unit.code if selected_unit else "Todo o meu escopo",
        },
        "kpis": kpis,
        "charts": {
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
            "compliance": {
                "state": compliance_state,
                "coverage": posture["coverage"],
                "evaluated": posture["evaluated_count"],
                "total": posture["control_count"],
                "segments": compliance_segments,
                "coverage_style": f"--chart-value: {posture['coverage']}%",
                "coverage_url": _filtered_url(
                    "compliance:effective-control-list", evaluation="evaluated"
                ),
                "total_url": reverse("compliance:effective-control-list"),
            },
            "renewals": {
                "total": contract_metrics["total"],
                "segments": renewal_segments,
                "url": _filtered_url("management:contract-list", focus="active"),
            },
        },
        "domain_overview": domain_overview,
        "priorities": _present_priorities(_balanced_priorities(priorities, limit=SCOPE_PRIORITY_LIMIT)),
        "system_alerts": {
            "jobs_dead": jobs_dead,
            "can_view_jobs": can_view_jobs,
        },
        "work_summary": work_summary,
        "generated_at": timezone.localtime(),
    }
