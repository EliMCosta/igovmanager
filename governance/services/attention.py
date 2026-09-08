from __future__ import annotations

from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db.models import (
    Case,
    DateField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.http import Http404

from compliance.models import (
    FindingResponse,
    FindingResponseStatus,
    FindingStatus,
)
from core.models import (
    AUDITOR_INCOMPATIBLE_CAPABILITIES,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.permissions import GOVERNANCE_READ_CAPABILITIES
from core.unit_scope import resolve_unit_scope, unit_scope_query
from governance.models import (
    ContractStatus,
    GovernanceSettings,
    GuidingDocument,
    IndicatorDirection,
    IndicatorMeasurement,
    MeasurementResult,
    MeasurementState,
    RenewalState,
    RiskPolicy,
)
from governance.services.planning import (
    visible_indicator_measurements_for_units,
)

ATTENTION_HORIZON_DAYS = 30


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
                for role, unit_id in RoleAssignment.objects.filter(user=user, role__active=True).values_list(
                    "role_id", "unit_id"
                )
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

    def has_capability_in_scope(self, capability: str, selected_unit) -> bool:
        if selected_unit is None:
            return self.has_capability(capability)
        allowed = self.capability_unit_ids(capability)
        return allowed is None or bool(allowed & resolve_unit_scope(selected_unit).unit_ids)

    def capability_unit_ids(self, capability: str, *extra: str) -> set[str] | None:
        selected = {capability, *extra}
        if not self.is_superuser and self.has_role(Role.AUDITOR):
            selected.difference_update(AUDITOR_INCOMPATIBLE_CAPABILITIES)
        if self.is_superuser or any(
            value in selected and unit_id is None for value, unit_id in self.capability_assignments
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


def _resolve_unit(raw_unit: str, unit_ids: set[str] | None, user):
    units = _allowed_units(unit_ids)
    selected = None
    if raw_unit:
        try:
            bound = getattr(user, "_management_unit_scope", None)
            if bound is not None and str(bound.pk) == raw_unit and (unit_ids is None or raw_unit in unit_ids):
                selected = bound
            else:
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
        queryset = queryset.filter(unit_scope_query(selected_unit, field))
    return queryset


def _scoped_guiding_documents(user, selected_unit, access: _DashboardAccess):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    unit_ids = access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES)
    if unit_ids is not None:
        queryset = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids) | Q(owner=user)).distinct()
    if selected_unit is not None:
        queryset = queryset.filter(unit_scope_query(selected_unit, "unit"))
    return queryset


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


def _present_priorities(items: list[dict]) -> list[dict]:
    return [{key: value for key, value in item.items() if not key.startswith("_")} for item in items]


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
