from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel import Locale
from babel.core import get_global
from babel.numbers import format_currency, get_currency_precision
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.formats import date_format, number_format
from django.utils.functional import Promise, lazy

# ponytail: private Django helper behind format_lazy, needed to recognise its recipes; a test pins it.
from django.utils.text import _format_lazy
from django.utils.translation import gettext, ngettext, npgettext, pgettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _

_active_profile = ContextVar("organization_locale", default=None)


def default_time_zone():
    return settings.TIME_ZONE


def organization_settings():
    profile = _active_profile.get()
    if profile is not None:
        return profile
    from core.models import GovernanceSettings

    return GovernanceSettings.load()


def validate_tax_identity(tax_id, country, *, country_field: str = "tax_country"):
    if tax_id and not country:
        raise ValidationError({country_field: _("Select the country issuing the tax identifier.")})
    if country and (
        len(country) != 2
        or country not in Locale("en").territories
        or country in {"EU", "UN", "ZZ", "QO", "XA", "XB"}
    ):
        raise ValidationError({country_field: _("Select a valid country.")})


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
    # Unset until the admin picks one; amounts then show as plain numbers rather than in a guessed currency.
    if profile.currency and profile.currency not in get_global("all_currencies"):
        raise ValidationError({"currency": _("Select a valid currency code.")})
    if not profile._state.adding:
        previous = type(profile).objects.filter(pk=profile.pk).values_list("currency", flat=True).first()
        if previous and previous != profile.currency and has_financial_values():
            raise ValidationError(
                {"currency": _("Currency cannot change after financial values have been recorded.")}
            )


def money_quantum() -> Decimal:
    """Smallest amount of the configured currency (0.01 for BRL, 1 for JPY)."""
    return Decimal(1).scaleb(-get_currency_precision(organization_settings().currency))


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


def format_money(value, currency=None):
    """An amount in ``currency`` (acquisition records keep their own), else the installation's."""
    if value in (None, ""):
        return "—"
    number = Decimal(str(value))
    # A blank currency leaves the pattern's separator behind (pt_BR "¤ #,##0.00" gives "\xa01,00").
    return format_currency(
        number,
        currency or organization_settings().currency,
        locale=(translation.get_language() or "en").replace("-", "_"),
    ).strip()


localized_money = lazy(format_money, str)


def money_number(value):
    """An amount for an export file: a plain number in the currency's precision, blank when unknown."""
    return "" if value in (None, "") else Decimal(str(value)).quantize(money_quantum())


def _money_label(label):
    currency = organization_settings().currency
    return f"{label} ({currency})" if currency else str(label)


# The header of a column of money_number cells names the currency the numbers leave out.
money_label = lazy(_money_label, str)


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


def format_time(value):
    """The time of day of an instant (ISO text or aware datetime) in the reader's locale."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return date_format(value, "TIME_FORMAT")


localized_time = lazy(format_time, str)


def _percent(text, **values):
    return str(text) % values


# A msgid written with %(name)s placeholders, filled when read (the format_lazy of "%" messages).
percent_lazy = lazy(_percent, str)


def format_number(value):
    if value in (None, ""):
        return "—"
    number = Decimal(str(value))
    # Stored decimals carry the field scale (99.9000); show only significant places.
    number = number.quantize(Decimal(1)) if number == number.to_integral() else number.normalize()
    return number_format(number, use_l10n=True, force_grouping=True)


localized_number = lazy(format_number, str)


def format_quantity(value, unit=""):
    """A quantity with its free-text unit of supply: "120 × hour", since the unit has no plural form to agree."""
    number = format_number(value)
    return f"{number} × {unit}" if unit and value not in (None, "") else number


def display_value(field, value):
    """A model field value as readers see it: choice label, localized money, date and number, Yes/No."""
    from django.contrib.auth import get_user_model

    from core.fields import MoneyField

    if value is None or value == "":
        return value
    if isinstance(value, get_user_model()):
        return value.get_full_name() or value.get_username()
    if field.choices:
        return dict(field.flatchoices).get(value, value)
    if isinstance(field, MoneyField):
        return format_money(value)
    if isinstance(value, bool):
        return gettext("Yes") if value else gettext("No")
    if isinstance(value, date):
        return format_date(value)
    if isinstance(value, (Decimal, float)):
        return format_number(value)
    return value


def stored_text(text):
    """A text a worker stored in the source language (msgids are English), shown in the reader's."""
    # ponytail: translates whole stored messages only; an interpolated one stays as stored.
    if not (text or "").strip():
        return text or ""
    # A message may itself contain "; " (Window expired; replan the step.): try it whole before joined ones.
    whole = gettext(text)
    if whole != text:
        return whole
    return "; ".join(gettext(part) if part.strip() else part for part in text.split("; "))


BUILTIN_REFERENCE_LABELS = {
    ("CHANGE_TYPE", "STANDARD"): ("Padrão", pgettext_lazy("change class", "Standard")),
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
    ("RISK_FACTOR_TYPE", "EXT_ENVIRONMENTAL"): ("Ambiental", _("Environmental")),
    ("RISK_FACTOR_TYPE", "EXT_LEGAL"): ("Legal", _("Legal")),
    ("RISK_FACTOR_TYPE", "EXT_TECHNOLOGICAL"): ("Tecnológico", _("Technological")),
    ("RISK_FACTOR_TYPE", "EXT_SOCIAL"): ("Social", _("Social")),
    ("RISK_FACTOR_TYPE", "EXT_ECONOMIC"): ("Econômico", _("Economic")),
    ("RISK_FACTOR_TYPE", "EXT_POLITICAL"): ("Político", _("Political")),
    ("RISK_FACTOR_TYPE", "EXT_EMERGENCY"): (
        "Emergência ou calamidade pública",
        _("Emergency or public calamity"),
    ),
    ("RISK_FACTOR_TYPE", "INT_PEOPLE"): ("Pessoas", _("People")),
    ("RISK_FACTOR_TYPE", "INT_PROCESS"): ("Processos", _("Processes")),
    ("RISK_FACTOR_TYPE", "INT_TECHNOLOGY"): ("Tecnologia", _("Technology")),
    ("RISK_FACTOR_TYPE", "INT_ASSETS"): ("Ativos", _("Assets")),
    ("SERVICE_CATEGORY", "PUBLIC"): ("Serviço ao público", _("External service")),
    ("SERVICE_CATEGORY", "INTERNAL"): ("Serviço interno", _("Internal service")),
    ("SERVICE_CATEGORY", "SHARED"): ("Serviço compartilhado", _("Shared service")),
    ("SUPPLIER_CATEGORY", "STRATEGIC"): ("Estratégico", _("Strategic")),
    ("SUPPLIER_CATEGORY", "OPERATIONAL"): ("Operacional", _("Operational")),
    ("SUPPLIER_CATEGORY", "COMMODITY"): ("Commodity", _("Commodity")),
    ("INITIATIVE_TYPE", "INFRASTRUCTURE_CLOUD"): (
        "Infraestrutura, datacenter e nuvem",
        _("Infrastructure, data center and cloud"),
    ),
    ("INITIATIVE_TYPE", "SECURITY_COMPLIANCE"): (
        "Segurança, privacidade e conformidade",
        _("Security, privacy and compliance"),
    ),
    ("INITIATIVE_TYPE", "IDENTITY_ACCESS"): (
        "Gestão de identidades e acessos",
        _("Identity and access management"),
    ),
    ("INITIATIVE_TYPE", "INTEGRATION_AUTOMATION"): (
        "Integração de sistemas e automação",
        _("Systems integration and automation"),
    ),
    ("INITIATIVE_TYPE", "DIGITAL_SERVICES"): (
        "Serviços digitais e sistemas",
        _("Digital services and systems"),
    ),
    ("INITIATIVE_TYPE", "DATA_AI"): (
        "Dados e inteligência artificial",
        _("Data and artificial intelligence"),
    ),
    ("INITIATIVE_TYPE", "SUSTAINING"): ("Sustentação e evolução", _("Sustaining and evolution")),
    ("EXPENDITURE_CLASS", "OPEX"): ("Custeio (OPEX)", _("Operating expenditure (OPEX)")),
    ("EXPENDITURE_CLASS", "CAPEX"): ("Investimento (CAPEX)", _("Capital expenditure (CAPEX)")),
    ("TRAINING_TRACK", "DEVOPS"): ("DevOps e SRE", _("DevOps and SRE")),
    ("TRAINING_TRACK", "CLOUD"): ("Computação em nuvem", _("Cloud computing")),
    ("TRAINING_TRACK", "DATA_AI"): ("Dados, IA e engenharia de dados", _("Data, AI and data engineering")),
    ("TRAINING_TRACK", "SECURITY"): ("Segurança da informação", _("Information security")),
    ("TRAINING_TRACK", "ARCHITECTURE"): ("Arquitetura e integração", _("Architecture and integration")),
    ("TRAINING_TRACK", "IT_GOVERNANCE"): ("Gestão e governança de TI", _("IT management and governance")),
}


def reference_label(reference, *, translatable=False):
    """The label in the current language; ``translatable`` keeps a built-in one lazy, for freeze_text."""
    definition = BUILTIN_REFERENCE_LABELS.get((reference.kind, reference.code))
    if definition is None or reference.label != definition[0]:
        return reference.label
    if (reference.kind, reference.code) == ("INDICATOR_UNIT", "CURRENCY") and (
        currency := organization_settings().currency
    ):
        return currency
    return definition[1] if translatable else str(definition[1])


# Records governance 0003 seeded in Portuguese; until an admin renames one, it reads in the user's language.
BUILTIN_RECORD_NAMES = {
    ("governance_body", "CAB"): ("Comitê Consultivo de Mudanças", _("Change Advisory Board")),
    ("governance_body", "EXECUTIVE_MANAGEMENT"): ("Alta administração", _("Executive management")),
    ("governance_body", "ICT_GOVERNANCE_COMMITTEE"): (
        "Comitê de Governança de TIC",
        _("ICT Governance Committee"),
    ),
    ("risk_program", "RISCOS-TI"): (
        "Programa Institucional de Gestão de Riscos de TI",
        _("Sectoral IT risk matrix (RISCOS-TI)"),
    ),
}


def builtin_record_name(kind, code, name):
    """The translated name of an untouched seeded record, or None."""
    definition = BUILTIN_RECORD_NAMES.get((kind, code))
    return str(definition[1]) if definition and name == definition[0] else None


def _choice_label(instance, field_name, lower=False):
    label = str(getattr(instance, f"get_{field_name}_display")())
    return label.lower() if lower else label


localized_choice_label = lazy(_choice_label, str)


def _choice_node(instance, field_name, lower=False):
    field = instance._meta.get_field(field_name)
    value = getattr(instance, field.attname)
    label = freeze_text(dict(field.flatchoices).get(value, value))
    return {"fn": "lower", "args": [label]} if lower else label


def _lower(text):
    return str(text).lower()


_FROZEN = {gettext: "gettext", ngettext: "ngettext", pgettext: "pgettext", npgettext: "npgettext"}
_FROZEN |= {
    _format_lazy: "format",
    format_date: "date",
    format_time: "time",
    _percent: "percent",
    format_number: "number",
    format_money: "money",
    _lower: "lower",
}
_RENDER = {name: func for func, name in _FROZEN.items()}


def freeze_text(value):
    """JSON recipe of a lazy text, re-rendered later in the reader's language; plain values pass through."""
    if isinstance(value, Promise):
        func, args, kwargs = value.__reduce__()[1][:3]
        if func is _choice_label:
            return _choice_node(*args, **kwargs)
        if func not in _FROZEN or not isinstance(args, tuple) or not isinstance(kwargs, dict):
            return str(value)
        if func in {format_date, format_time}:
            args = [item.isoformat() if isinstance(item, date) else item for item in args]
        return {
            "fn": _FROZEN[func],
            "args": [freeze_text(item) for item in args],
            "kwargs": {key: freeze_text(item) for key, item in kwargs.items()},
        }
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _render(node):
    if not isinstance(node, dict):
        return node
    args = [_render(item) for item in node.get("args", [])]
    kwargs = {key: _render(item) for key, item in node.get("kwargs", {}).items()}
    return _RENDER[node["fn"]](*args, **kwargs)


def thaw_text(node, fallback):
    """The lazy text a recipe was frozen from, so quoting it (a task title in a notification) stays translatable."""

    def thaw(item):
        if not isinstance(item, dict):
            return item
        args = [thaw(value) for value in item.get("args", [])]
        kwargs = {key: thaw(value) for key, value in item.get("kwargs", {}).items()}
        return lazy(_RENDER[item["fn"]], str)(*args, **kwargs)

    if not isinstance(node, dict):
        return fallback
    try:
        return thaw(node)
    except KeyError:
        return fallback


def render_text(node, fallback):
    if not isinstance(node, dict):
        return fallback
    try:
        return str(_render(node))
    except (KeyError, IndexError, ValueError, TypeError):
        return fallback
