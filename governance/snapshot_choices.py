"""Map published snapshot labels, including historical Portuguese ones, back to choice codes."""

from functools import cache

from django.conf import settings
from django.utils import translation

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
    "SupplierStatus": {
        "Ativo": "ACTIVE",
        "Inativo": "INACTIVE",
        "Impedido": "BLOCKED",
        "Bloqueada": "BLOCKED",
        "Bloqueados": "BLOCKED",
    },
    # Renewal statuses were split out of the lifecycle; those contracts were active.
    "ContractStatus": {
        "Andamento normal": "NORMAL",
        "Encerrado": "CLOSED",
        "Encerrada": "CLOSED",
        "Cerrado": "CLOSED",
        "Suspenso": "SUSPENDED",
        "RENEWING": "NORMAL",
        "NEW_PROCUREMENT": "NORMAL",
        "WILL_NOT_RENEW": "NORMAL",
        "Em renovação": "NORMAL",
        "Nova contratação": "NORMAL",
        "Não irá renovar": "NORMAL",
        "Renewal": "NORMAL",
        "New procurement": "NORMAL",
        "Will not renew": "NORMAL",
        "Novas aquisições": "NORMAL",
        "Não renovará": "NORMAL",
        "Renovación": "NORMAL",
        "Nuevas adquisiciones": "NORMAL",
        "No se renovará": "NORMAL",
    },
    "RenewalState": {
        "On track": "ON_TRACK",
        "En plazo": "ON_TRACK",
        "Em dia": "ON_TRACK",
        "Iniciar renovação": "START",
        "Start renewal": "START",
        "Iniciar renovación": "START",
        "Renovação urgente": "URGENT",
        "Urgent renewal": "URGENT",
        "Renovación urgente": "URGENT",
        "Em renovação": "RENEWING",
        "Vencido": "EXPIRED",
        "Sem data": "NO_DATE",
        "Sem renovação": "NO_RENEWAL",
        "New procurement": "NEW_PROCUREMENT",
        "Nova contratação": "NEW_PROCUREMENT",
        "Nueva contratación": "NEW_PROCUREMENT",
    },
    "ICTPlanKind": {"PETI": "STRATEGIC", "PDTI": "TACTICAL", "PETI/PDTI consolidado": "CONSOLIDATED"},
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
    # Planning foundation snapshots store codes only; these have no historical labels.
    "PlanningStakeholderCategory": {},
    "PlanningStakeholderLevel": {},
    "PlanningCapabilityCategory": {},
    "PlanningCapabilityCondition": {},
    "PlanningPersonnelActionKind": {},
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


# Payload keys holding a choice: a publication stores codes, older payloads hold labels in the preparer's
# language; comparing codes leaves out differences of language (R4-XCUT-05).
PAYLOAD_CHOICE_KINDS = {"criticality": "Criticality", "lifecycle": "Lifecycle", "service_type": "ServiceType"}
# A status is the supplier's or the contract's, by the kind of resource published.
STATUS_CHOICE_KINDS = {"SUPPLIER": "SupplierStatus", "CONTRACT": "ContractStatus"}


def _choice_kind(key, resource_type):
    if key == "status":
        return STATUS_CHOICE_KINDS.get(resource_type)
    return PAYLOAD_CHOICE_KINDS.get(key)


def _process_categories():
    from governance.models import ReferenceValue, ReferenceValueKind

    return ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY)


def payload_code(key, value, resource_type=None):
    """The code a published value stands for, whatever language its label was stored in."""
    if kind := _choice_kind(key, resource_type):
        return snapshot_choice_code(value, kind) or value
    if key == "category" and value:
        for row in _process_categories():
            labels = {row.code, row.label}
            for language, _label in settings.LANGUAGES:
                with translation.override(language):
                    labels.add(row.display_label)
            if value in labels:
                return row.code
    return value


def payload_label(key, value, resource_type=None):
    """A published value in the reader's language; one that is no known code or label stays as stored."""
    if kind := _choice_kind(key, resource_type):
        return snapshot_choice_label(value, kind)
    if key == "category" and value:
        row = _process_categories().filter(code=value).first()
        return row.display_label if row else value
    return value
