from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from functools import cache, lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel import Locale
from babel.core import get_global
from babel.numbers import format_currency, get_currency_precision
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

_active_profile = ContextVar("organization_locale", default=None)


def default_time_zone():
    return settings.TIME_ZONE


def organization_settings():
    profile = _active_profile.get()
    if profile is not None:
        return profile
    from governance.models import GovernanceSettings

    return GovernanceSettings.load()


def validate_tax_identity(tax_id, country):
    if tax_id and not country:
        raise ValidationError({"tax_country": _("Select the country issuing the tax identifier.")})
    if country and (
        len(country) != 2
        or country not in Locale("en").territories
        or country in {"EU", "UN", "ZZ", "QO", "XA", "XB"}
    ):
        raise ValidationError({"tax_country": _("Select a valid country.")})


def monetary_fields(model):
    from core.fields import MoneyField

    return [field for field in model._meta.local_fields if isinstance(field, MoneyField)]


def has_financial_values():
    for model in apps.get_models():
        fields = monetary_fields(model)
        if not fields:
            continue
        values = Q()
        for field in fields:
            values |= Q(**{f"{field.name}__isnull": False})
        if model.objects.filter(values).exists():
            return True
    return False


def validate_organization_settings(profile):
    try:
        ZoneInfo(profile.time_zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValidationError({"time_zone": _("Select a valid time zone.")}) from exc
    if profile.currency not in get_global("all_currencies"):
        raise ValidationError({"currency": _("Select a valid currency code.")})
    if not profile._state.adding:
        previous = type(profile).objects.filter(pk=profile.pk).values_list("currency", flat=True).first()
        if previous and previous != profile.currency and has_financial_values():
            raise ValidationError(
                {"currency": _("Currency cannot change after financial values have been recorded.")}
            )


def validate_money(value):
    if value is None:
        return
    try:
        number = Decimal(str(value))
        precision = get_currency_precision(organization_settings().currency)
        if not number.is_finite() or number != number.quantize(Decimal(1).scaleb(-precision)):
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError(
            _("The amount has invalid precision for the configured currency."), code="currency_precision"
        ) from exc


def format_money(value):
    if value in (None, ""):
        return "—"
    number = Decimal(str(value))
    return format_currency(
        number,
        organization_settings().currency,
        locale=(translation.get_language() or "en").replace("-", "_"),
    )


def user_language(user, profile=None):
    profile = profile or organization_settings()
    from core.models import UserIdentity

    preferred = UserIdentity.objects.filter(user=user).values_list("preferred_language", flat=True).first()
    return profile.default_language if not preferred or preferred == "default" else preferred


def locale_snapshot():
    profile = organization_settings()
    return {
        "language": (translation.get_language() if _active_profile.get() else profile.default_language),
        "currency": profile.currency,
        "time_zone": profile.time_zone,
    }


@contextmanager
def organization_locale(profile=None, *, language=None):
    profile = profile or organization_settings()
    token = _active_profile.set(profile)
    try:
        with (
            translation.override(language or profile.default_language),
            timezone.override(ZoneInfo(profile.time_zone)),
        ):
            yield profile
    finally:
        _active_profile.reset(token)


@contextmanager
def snapshot_locale(snapshot):
    from copy import copy

    profile = copy(organization_settings())
    profile.currency = snapshot["currency"]
    profile.time_zone = snapshot["time_zone"]
    with organization_locale(profile, language=snapshot["language"]):
        yield


def builtin_role_label(role, index):
    from core.access_control import ORIGINAL_ROLE_LABELS, PROTECTED_ROLE_DEFINITIONS

    stored = role.name if index == 0 else role.description
    definition = PROTECTED_ROLE_DEFINITIONS.get(role.code)
    if not role.protected or definition is None:
        return stored
    known = {ORIGINAL_ROLE_LABELS.get(role.code, ("", ""))[index]}
    for language, _name in settings.LANGUAGES:
        with translation.override(language):
            known.add(str(definition[index]))
    return str(definition[index]) if stored in known else stored


@lru_cache(maxsize=3)
def builtin_capabilities(language):
    from core.access_control import granular_capability_definitions

    with translation.override(language):
        return {
            code: tuple(str(part) for part in value)
            for code, value in granular_capability_definitions().items()
        }


def format_date(value):
    from datetime import date, datetime

    from django.utils.formats import date_format

    if value in (None, ""):
        return "—"
    if isinstance(value, str):
        value = (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            if "T" in value or " " in value
            else date.fromisoformat(value)
        )
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    return date_format(value, "SHORT_DATETIME_FORMAT" if isinstance(value, datetime) else "SHORT_DATE_FORMAT")


localized_date = lazy(format_date, str)


# Original system labels are read without altering published snapshot content.
HISTORICAL_CHOICE_CODES = {
    "ServiceType": {"Serviço de negócio": "BUSINESS", "Serviço técnico": "TECHNICAL"},
    "Criticality": {"Baixa": "LOW", "Média": "MEDIUM", "Alta": "HIGH", "Crítica": "CRITICAL"},
    "Lifecycle": {
        "Planejado": "PLANNED",
        "Ativo": "ACTIVE",
        "Suspenso": "SUSPENDED",
        "Em retirada": "RETIRING",
        "Retirado": "RETIRED",
    },
    "SupplierStatus": {"Ativo": "ACTIVE", "Inativo": "INACTIVE", "Impedido": "BLOCKED"},
    "ContractStatus": {
        "Andamento normal": "NORMAL",
        "Em renovação": "RENEWING",
        "Nova contratação": "NEW_PROCUREMENT",
        "Não irá renovar": "WILL_NOT_RENEW",
        "Encerrado": "CLOSED",
        "Suspenso": "SUSPENDED",
    },
    "RenewalState": {
        "Em dia": "ON_TRACK",
        "Iniciar renovação": "START",
        "Renovação urgente": "URGENT",
        "Em renovação": "RENEWING",
        "Vencido": "EXPIRED",
        "Sem data": "NO_DATE",
        "Sem renovação": "NO_RENEWAL",
    },
    "ICTPlanKind": {"PETI": "PETI", "PDTI": "PDTI", "PETI/PDTI consolidado": "CONSOLIDATED"},
    "GuidingDocumentKind": {
        "Plano institucional": "INSTITUTIONAL_PLAN",
        "Política": "POLICY",
        "Padrão": "STANDARD",
        "Procedimento": "PROCEDURE",
        "Diretriz": "GUIDELINE",
        "Lei": "LAW",
        "Regulamento": "REGULATION",
        "Framework": "FRAMEWORK",
        "Obrigação contratual": "CONTRACTUAL",
    },
    "IndicatorDirection": {
        "Quanto maior, melhor": "AT_LEAST",
        "Quanto menor, melhor": "AT_MOST",
        "Valor exato": "EXACT",
    },
    "IndicatorPeriodicity": {
        "Mensal": "MONTHLY",
        "Bimestral": "BIMONTHLY",
        "Trimestral": "QUARTERLY",
        "Semestral": "SEMIANNUAL",
        "Anual": "ANNUAL",
        "Sob demanda": "ON_DEMAND",
    },
    "IndicatorManagementLevel": {
        "Estratégico": "STRATEGIC",
        "Tático": "TACTICAL",
        "Operacional": "OPERATIONAL",
    },
    "IndicatorNature": {
        "Insumo": "INPUT",
        "Processo": "PROCESS",
        "Produto": "OUTPUT",
        "Resultado": "OUTCOME",
        "Impacto": "IMPACT",
    },
    "MeasurementResult": {
        "Meta atendida": "MET",
        "Faixa de atenção": "WARNING",
        "Meta não atendida": "MISSED",
    },
}


@cache
def snapshot_choice_codes(kind):
    from governance import models

    enum = getattr(models, kind) if kind in HISTORICAL_CHOICE_CODES else None
    if enum is None:
        raise ValueError(f"Unknown snapshot choice kind: {kind}")
    codes = dict(HISTORICAL_CHOICE_CODES[kind])
    for language, _label in settings.LANGUAGES:
        with translation.override(language):
            for value in enum:
                codes[str(value.label)] = value.value
                codes[value.value] = value.value
    return codes


def snapshot_choice_code(value, kind):
    return snapshot_choice_codes(kind).get(value)


def snapshot_choice_label(value, kind):
    from governance import models

    code = snapshot_choice_code(value, kind)
    return getattr(models, kind)(code).label if code is not None else value


BUILTIN_REFERENCE_LABELS = {
    ("CHANGE_TYPE", "STANDARD"): ("Padrão", _("Standard")),
    ("CHANGE_TYPE", "NORMAL"): ("Normal", _("Normal")),
    ("CHANGE_TYPE", "EMERGENCY"): ("Emergencial", _("Emergency")),
    ("CONTINUITY_STRATEGY", "REDUNDANCY"): ("Redundância", _("Redundancy")),
    ("CONTINUITY_STRATEGY", "FAILOVER"): ("Failover", _("Failover")),
    ("CONTINUITY_STRATEGY", "RESTORE"): ("Restauração", _("Recovery")),
    ("CONTINUITY_STRATEGY", "MANUAL_WORKAROUND"): ("Contingência manual", _("Manual contingency")),
    ("EXERCISE_TYPE", "TABLETOP"): ("Exercício de mesa", _("Tabletop exercise")),
    ("EXERCISE_TYPE", "TECHNICAL"): ("Teste técnico", _("Technical test")),
    ("EXERCISE_TYPE", "FULL"): ("Simulação completa", _("Full simulation")),
    ("INDICATOR_UNIT", "PERCENT"): ("%", _("%")),
    ("INDICATOR_UNIT", "HOURS"): ("horas", _("hours")),
    ("INDICATOR_UNIT", "MINUTES"): ("minutos", _("minutes")),
    ("INDICATOR_UNIT", "DAYS"): ("dias", _("days")),
    ("INDICATOR_UNIT", "CURRENCY"): ("R$", _("Currency")),
    ("INDICATOR_UNIT", "COUNT"): ("quantidade", _("count")),
    ("INDICATOR_UNIT", "SCORE"): ("pontos", _("points")),
    ("OBLIGATION_FREQUENCY", "ONCE"): ("Única", _("Once")),
    ("OBLIGATION_FREQUENCY", "MONTHLY"): ("Mensal", _("Monthly")),
    ("OBLIGATION_FREQUENCY", "QUARTERLY"): ("Trimestral", _("Quarterly")),
    ("OBLIGATION_FREQUENCY", "SEMIANNUAL"): ("Semestral", _("Semiannual")),
    ("OBLIGATION_FREQUENCY", "ANNUAL"): ("Anual", _("Annual")),
    ("PROCESS_CATEGORY", "GOVERNANCE"): ("Governança", _("Governance")),
    ("PROCESS_CATEGORY", "MANAGEMENT"): ("Gestão", _("Management")),
    ("PROCESS_CATEGORY", "OPERATION"): ("Operação", _("Operations")),
    ("RISK_CATEGORY", "STRATEGIC"): ("Estratégico", _("Strategic")),
    ("RISK_CATEGORY", "OPERATIONAL"): ("Operacional", _("Operational")),
    ("RISK_CATEGORY", "SECURITY"): ("Segurança da informação", _("Information security")),
    ("RISK_CATEGORY", "COMPLIANCE"): ("Conformidade", _("Compliance")),
    ("RISK_CATEGORY", "SUPPLIER"): ("Fornecedor", _("Supplier")),
    ("RISK_CATEGORY", "CONTINUITY"): ("Continuidade", _("Continuity")),
    ("SERVICE_CATEGORY", "PUBLIC"): ("Serviço ao público", _("External service")),
    ("SERVICE_CATEGORY", "INTERNAL"): ("Serviço interno", _("Internal service")),
    ("SERVICE_CATEGORY", "SHARED"): ("Serviço compartilhado", _("Shared service")),
    ("SUPPLIER_CATEGORY", "STRATEGIC"): ("Estratégico", _("Strategic")),
    ("SUPPLIER_CATEGORY", "OPERATIONAL"): ("Operacional", _("Operational")),
    ("SUPPLIER_CATEGORY", "COMMODITY"): ("Commodity", _("Commodity")),
}


def reference_label(reference):
    definition = BUILTIN_REFERENCE_LABELS.get((reference.kind, reference.code))
    if definition is None or reference.label != definition[0]:
        return reference.label
    if (reference.kind, reference.code) == ("INDICATOR_UNIT", "CURRENCY"):
        return organization_settings().currency
    return str(definition[1])


def _choice_label(instance, field_name, lower=False):
    label = str(getattr(instance, f"get_{field_name}_display")())
    return label.lower() if lower else label


localized_choice_label = lazy(_choice_label, str)
