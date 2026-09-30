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
        "On track": "ON_TRACK",
        "En plazo": "ON_TRACK",
        "Em dia": "ON_TRACK",
        "Iniciar renovação": "START",
        "Renovação urgente": "URGENT",
        "Em renovação": "RENEWING",
        "Vencido": "EXPIRED",
        "Sem data": "NO_DATE",
        "Sem renovação": "NO_RENEWAL",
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
