"""Planning transitions should name their fields in the user's language."""

import pytest
from django.urls import reverse

from tests.support.planning_value import demand
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = [pytest.mark.django_db, pytest.mark.locale("pt-br")]


def test_demand_transition_names_its_status(client, planning_case):
    actor, _, _, _, original, _, _ = planning_case
    item = demand(actor, original.unit)
    client.force_login(actor)
    response = client.get(reverse("management:planning-value-command", args=[item.pk, "transition"]))
    assert response.status_code == 200
    assert response.context["form"].fields["state"].label == "Situação"


def test_operational_handover_names_its_related_records(client, planning_case):
    actor, *_, action = planning_case
    client.force_login(actor)
    response = client.get(reverse("management:planning-handover", args=[action.pk]))
    assert response.status_code == 200
    fields = response.context["form"].fields
    assert fields["action"].label == "Ação do plano"
    assert fields["task"].label == "Tarefa"
    assert fields["release_stage"].label == "Etapa da implantação"
