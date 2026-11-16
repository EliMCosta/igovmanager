"""Separate event, causes and consequences without overwriting existing narratives."""

import pytest
from django.urls import reverse
from django.utils.translation import override

from core.models import Role
from governance.serializers import GovernanceRiskSerializer
from governance.services.risks import record_risk_snapshot
from tests.support.risk_governance import create_risk, risk_payload

pytestmark = pytest.mark.django_db


@pytest.mark.locale("pt-br")
def test_three_narratives_roundtrip_and_history(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, risk_factors="Existing causes")
    old = record_risk_snapshot(risk, owner)
    assert risk.potential_consequences == ""
    client.force_login(owner)
    values = dict(
        description="Unauthorized access",
        risk_factors="Excess privileges",
        potential_consequences="Service interruption",
    )
    with override("pt-br"):
        response = client.post(reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk, **values))
        assert response.status_code == 302, getattr(response, "context", None)
        page = client.get(reverse("management:risk-detail", args=[risk.pk]))
        for label in ("Evento de risco", "Causas e fatores de risco", "Consequências potenciais"):
            assert label in page.text
        for value in values.values():
            assert value in page.text
    risk.refresh_from_db()
    for field, value in values.items():
        assert getattr(risk, field) == value
        assert GovernanceRiskSerializer(risk).data[field] == value
    old.refresh_from_db()
    assert old.reporting_snapshot["risk_factors"] == "Existing causes"
    assert old.reporting_snapshot["potential_consequences"] == ""
    current = record_risk_snapshot(risk, owner)
    assert current.reporting_snapshot["potential_consequences"] == values["potential_consequences"]


def test_existing_narratives_can_be_saved_without_consequences(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, description="Legacy event and its effects", risk_factors="Legacy causes")
    client.force_login(owner)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(risk, description=risk.description, risk_factors=risk.risk_factors),
    )
    assert response.status_code == 302
    risk.refresh_from_db()
    assert risk.description == "Legacy event and its effects"
    assert risk.risk_factors == "Legacy causes"
    assert risk.potential_consequences == ""
