from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from governance.models import (
    GovernanceRisk,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
)


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def create_risk(unit, owner, **overrides):
    today = timezone.localdate()
    values = {
        "code": "R-01",
        "title": "Indisponibilidade prolongada",
        "description": "Falha simultânea de dependências críticas.",
        "category": reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        "unit": unit,
        "owner": owner,
        "probability": 5,
        "impact": 5,
        "residual_probability": 2,
        "residual_impact": 3,
        "response": RiskResponse.MITIGATE,
        "treatment_plan": "Implantar redundância.",
        "next_review": today + timedelta(days=30),
        "status": RiskStatus.OPEN,
    }
    values.update(overrides)
    return GovernanceRisk.objects.create(**values)


def risk_payload(risk=None, **overrides):
    values = {
        "code": risk.code if risk else "R-WEB",
        "title": risk.title if risk else "Risco de teste",
        "description": "Descrição do risco.",
        "category": (risk.category if risk else reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")).pk,
        "unit": risk.unit_id if risk else None,
        "owner": risk.owner_id if risk else None,
        "probability": risk.probability if risk else 4,
        "impact": risk.impact if risk else 4,
        "residual_probability": risk.residual_probability if risk else 2,
        "residual_impact": risk.residual_impact if risk else 2,
        "response": (risk.response if risk else RiskResponse.MITIGATE),
        "treatment_plan": risk.treatment_plan if risk else "Tratar o risco.",
        "next_review": (timezone.localdate() + timedelta(days=30)).isoformat(),
        "status": (risk.status if risk else RiskStatus.OPEN),
    }
    values.update(overrides)
    return {key: value for key, value in values.items() if value is not None}
