from __future__ import annotations

from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db.models import (
    Case,
    CharField,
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
from django.db.models.functions import Coalesce
from django.http import Http404
from django.utils.translation import gettext, gettext_lazy

from compliance.models import (
    FindingResponse,
    FindingResponseStatus,
)
from core.models import (
    CONFIGURATION_CAPABILITIES,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.permissions import (
    DIRECTION_MODELS,
    GOVERNANCE_READ_CAPABILITIES,
    action_capability_candidates,
    is_configuration_capability,
    unit_tree,
)
from core.unit_scope import apply_analysis_scope, collection_scope, resolve_unit_scope
from governance.models import (
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    GovernanceSettings,
    GuidingDocument,
    IndicatorDirection,
    IndicatorMeasurement,
    MeasurementResult,
    MeasurementState,
    RenewalState,
    RiskPolicy,
)
from governance.services.planning_access import visible_indicator_measurements_for_units

ATTENTION_HORIZON_DAYS = 30


# These keys are stored Task.domain identifiers and must remain stable.
PERSONAL_TASK_DOMAINS = (
    ("estrategia", gettext_lazy("Strategy")),
    ("planejamento", gettext_lazy("IT planning")),
    ("decisoes", gettext_lazy("Decisions")),
    ("riscos", gettext_lazy("Risks")),
    ("indicadores", gettext_lazy("Indicators")),
    ("contratos", gettext_lazy("Contracts")),
    ("obrigacoes", gettext_lazy("Obligations")),
    ("processos", gettext_lazy("Processes")),
    ("continuidade", gettext_lazy("Continuity")),
    ("documentos-direcionadores", gettext_lazy("Guiding documents")),
    ("mudancas", gettext_lazy("Changes")),
    ("servicos", gettext_lazy("Service management")),
    ("releases", gettext_lazy("Releases")),
    ("fornecedores", gettext_lazy("Suppliers")),
    ("publicacoes", gettext_lazy("Publications")),
    ("conformidade", gettext_lazy("Compliance")),
)


PERSONAL_TASK_DOMAIN_LABELS = {
    **dict(PERSONAL_TASK_DOMAINS),
    "processamento": gettext_lazy("Processing queue"),
    "integracoes": gettext_lazy("Integrations"),
    "importacoes": gettext_lazy("Imports"),
    "pdca": "PDCA",
    "finance": gettext_lazy("Budget and finance"),
}


PERSONAL_TASK_GROUPS = (
    ("execute", gettext_lazy("Execute/correct")),
    ("review", gettext_lazy("Review/approve")),
    ("follow", gettext_lazy("Following")),
)


PERSONAL_TASK_GROUP_LABELS = dict(PERSONAL_TASK_GROUPS)


PERSONAL_TASK_ACTION_LABELS = {
    "execute": gettext_lazy("Execute/correct"),
    "review": gettext_lazy("Review/approve"),
    "follow": gettext_lazy("Follow"),
}


def _risk_policy_thresholds(policy: RiskPolicy | None = None) -> tuple[int, int, int]:
    """``policy`` is the policy in effect, when the caller already read it."""
    policy = policy or RiskPolicy.current()
    if policy is None:
        return 6, 12, 20
    return policy.medium_threshold, policy.high_threshold, policy.critical_threshold


def _high_risk_level(score: int, critical_threshold: int) -> str:
    """``residual_level`` of a risk at or above the high threshold, without a policy query per risk."""
    return str((Criticality.CRITICAL if score >= critical_threshold else Criticality.HIGH).label)


class _DashboardAccess:
    def __init__(self, user):
        self.user = user
        self.assignments = list(
            RoleAssignment.objects.filter(user=user, role__active=True)
            .select_related("role")
            .prefetch_related("role__capabilities")
        )
        self.capability_assignments = [
            (
                assignment.role_id,
                str(assignment.unit_id) if assignment.unit_id else None,
                {capability.code for capability in assignment.role.capabilities.all()},
            )
            for assignment in self.assignments
        ]
        self._scope_cache: dict[tuple[str, ...], set[str] | None] = {}

    @staticmethod
    def _read_candidates(capabilities) -> set[str]:
        return {
            candidate
            for capability in capabilities
            for candidate in action_capability_candidates(str(capability), "read")
        }

    def _scope(self, capabilities) -> set[str] | None:
        selected = tuple(dict.fromkeys(str(value) for value in capabilities))
        if selected in self._scope_cache:
            return self._scope_cache[selected]
        candidates = self._read_candidates(selected)
        if self.user.is_superuser and any(
            candidate in CONFIGURATION_CAPABILITIES for candidate in candidates
        ):
            self._scope_cache[selected] = None
            return None
        data_access = any(not is_configuration_capability(candidate) for candidate in candidates)
        units: set[str] = set()
        matched = False
        for role_id, unit_id, role_capabilities in self.capability_assignments:
            if data_access and role_id == Role.ADMIN:
                continue
            if not candidates.intersection(role_capabilities):
                continue
            matched = True
            if unit_id is None:
                self._scope_cache[selected] = None
                return None
            units.add(unit_id)
        # Read reaches every unit below an assigned one.
        scope = unit_tree().descendant_ids(units) if matched else set()
        self._scope_cache[selected] = scope
        return scope

    def globally_scoped(self, roles=None) -> bool:
        selected_roles = roles if roles is not None else GOVERNANCE_READ_CAPABILITIES
        return self._scope(selected_roles) is None

    def unit_ids(self, roles=None) -> set[str] | None:
        selected_roles = roles if roles is not None else GOVERNANCE_READ_CAPABILITIES
        return self._scope(selected_roles)

    def has_capability(self, capability: str, unit_id: str | None = None) -> bool:
        scope = self._scope((capability,))
        if scope is None:
            return True
        if unit_id is None:
            return bool(scope)
        return str(unit_id) in scope

    def has_capability_in_scope(self, capability: str, selected_unit) -> bool:
        if selected_unit is None:
            return self.has_capability(capability)
        allowed = self.capability_unit_ids(capability)
        return allowed is None or bool(allowed & resolve_unit_scope(selected_unit).unit_ids)

    def capability_unit_ids(self, capability: str, *extra: str) -> set[str] | None:
        return self._scope((capability, *extra))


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
            # Callers pass UUIDs or strings; compare as strings so the bound unit is reused.
            if (
                bound is not None
                and str(bound.pk) == raw_unit
                and (unit_ids is None or raw_unit in {str(pk) for pk in unit_ids})
            ):
                selected = bound
            else:
                selected = units.filter(pk=raw_unit).first()
        except (ValidationError, ValueError):
            selected = None
        if selected is None:
            raise Http404(gettext("Unit out of range available."))
    return units, selected


def _scoped(queryset, selected_unit, unit_ids: set[str] | None, field: str = "unit_id"):
    if unit_ids is not None:
        condition = Q(**{f"{field}__in": unit_ids})
        if unit_ids and queryset.model._meta.label_lower in DIRECTION_MODELS:
            condition |= Q(**{f"{field}__isnull": True})
        queryset = queryset.filter(condition)
    return apply_analysis_scope(queryset, collection_scope(selected_unit), field)


def _scoped_guiding_documents(user, selected_unit, access: _DashboardAccess):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    if not any(access.has_capability(capability) for capability in GOVERNANCE_READ_CAPABILITIES):
        return queryset.none()
    unit_ids = access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES)
    if unit_ids is not None:
        queryset = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids)).distinct()
    return apply_analysis_scope(queryset, collection_scope(selected_unit), "unit")


def _unit_label(value) -> str:
    return value.code if value is not None else gettext("Organizational")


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
        "domain_key": domain,
        "domain": str(PERSONAL_TASK_DOMAIN_LABELS[domain]),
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
                then=F("response_due_date"),
            ),
            default=None,
            output_field=DateField(),
        ),
    )


def _finding_priority_details(item, *, today: date) -> tuple[str, int, date | None]:
    deadlines = []
    if item.response_due_date and not item._dashboard_response_sent:
        deadlines.append((item.response_due_date, gettext("Response")))
    if deadlines:
        due_date, kind = min(deadlines)
        if due_date < today:
            return gettext("%(kind)s overdue") % {"kind": kind}, 0, due_date
        return item.get_severity_display(), 1, due_date
    if getattr(item, "followup_has_risks", False) and not getattr(item, "followup_has_controls", True):
        return gettext("Link controls"), 1, None
    return gettext("Link risks"), 1, None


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
    # Decide the result inside one subquery: each reference to an annotation inlines its
    # subquery, and a CASE over the actual value made PostgreSQL plan ~26 copies of it.
    at_least = Q(indicator__direction=IndicatorDirection.AT_LEAST)
    at_most = Q(indicator__direction=IndicatorDirection.AT_MOST)
    warns = Q(indicator__warning_value__isnull=False)
    result = Case(
        When(at_least & Q(actual_value__gte=F("indicator__target_value")), then=Value(MeasurementResult.MET)),
        When(at_most & Q(actual_value__lte=F("indicator__target_value")), then=Value(MeasurementResult.MET)),
        When(
            Q(indicator__direction=IndicatorDirection.EXACT, actual_value=F("indicator__target_value")),
            then=Value(MeasurementResult.MET),
        ),
        When(
            at_least & warns & Q(actual_value__gte=F("indicator__warning_value")),
            then=Value(MeasurementResult.WARNING),
        ),
        When(
            at_most & warns & Q(actual_value__lte=F("indicator__warning_value")),
            then=Value(MeasurementResult.WARNING),
        ),
        default=Value(MeasurementResult.MISSED),
        output_field=CharField(),
    )
    return queryset.annotate(
        _dashboard_actual=Subquery(latest_measurement.values("actual_value")[:1]),
        _dashboard_period_end=Subquery(latest_measurement.values("period_end")[:1]),
        _dashboard_result=Coalesce(
            Subquery(latest_measurement.annotate(_result=result).values("_result")[:1]),
            Value("NO_DATA"),
            output_field=CharField(),
        ),
    ).annotate(
        _dashboard_urgency=Case(
            When(_dashboard_result=MeasurementResult.MISSED, then=Value(0)),
            When(_dashboard_result=MeasurementResult.WARNING, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    )


# Open contracts that expired this recently get their own renewal chart slice.
RECENT_EXPIRY_DAYS = 30


def _with_contract_renewal_state(queryset, *, today: date, settings: GovernanceSettings):
    return queryset.annotate(
        _dashboard_renewal_state=Case(
            When(status=ContractStatus.CLOSED, then=Value(RenewalState.NO_RENEWAL)),
            # Not renewing still leaves an expired contract to close.
            When(current_end_date__lt=today, then=Value(RenewalState.EXPIRED)),
            When(
                renewal_decision=ContractRenewalDecision.WILL_NOT_RENEW,
                then=Value(RenewalState.NO_RENEWAL),
            ),
            When(current_end_date__isnull=True, then=Value(RenewalState.NO_DATE)),
            When(
                renewal_decision=ContractRenewalDecision.NEW_PROCUREMENT,
                then=Value(RenewalState.NEW_PROCUREMENT),
            ),
            When(
                Q(renewal_decision=ContractRenewalDecision.RENEW) | Q(renewal_started_at__isnull=False),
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
