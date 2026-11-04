"""Localized, recognizable choices for service-management hand-offs."""

import pytest
from django.urls import reverse

from core.models import AccessRole, Capability, RoleAssignment
from governance.release_models import DeploymentState
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.releases import release_actor as _release_actor
from tests.support.releases import release_reviewer as _release_reviewer
from tests.support.releases import release_setup as _release_setup

catalog_factory = _catalog_factory
release_actor = _release_actor
release_reviewer = _release_reviewer
release_setup = _release_setup
pytestmark = [pytest.mark.django_db, pytest.mark.locale("pt-br")]


def test_deployment_choices_name_visible_versions_and_keep_unit_scope(
    client, release_setup, user_factory, other_unit
):
    case = release_setup
    state = DeploymentState.objects.create(
        product=case["old"].product, target_environment=case["target"], installed=case["old"]
    )
    actor = case["actor"]
    client.force_login(actor)
    url = reverse("management:service-management-create", args=["configuration-observations"])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["form"]
    assert str(form.fields["deployment"].label) == "Estado de implantação"
    assert str(form.fields["observed_version"].label) == "Versão observada"
    labels = [str(label) for value, label in form.fields["deployment"].choices if str(value) == str(state.pk)]
    assert len(labels) == 1 and "1.0.0" in labels[0] and "X" in labels[0]
    assert "DeploymentState object" not in labels[0]

    outsider = user_factory(role=None)
    RoleAssignment.objects.create(user=outsider, role=actor.role_assignments.first().role, unit=other_unit)
    client.force_login(outsider)
    form = client.get(url).context["form"]
    assert str(state.pk) not in {str(value) for value, _ in form.fields["deployment"].choices}


def test_test_execution_choices_explain_the_record_without_expanding_access(
    client, catalog_factory, user_factory, unit, other_unit
):
    case = beginner_campaign(catalog_factory, user_factory, unit)
    run = case.draft.test_runs.first()
    actor = case.reviewer
    role = AccessRole.objects.create(code="SERVICE_UI_TEST", name="Service UI tester")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    client.force_login(actor)
    url = reverse("management:service-management-create", args=["evidence-collections"])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["form"]
    labels = [
        str(label) for value, label in form.fields["test_execution"].choices if str(value) == str(run.pk)
    ]
    assert len(labels) == 1
    assert run.assessment.campaign.name in labels[0]
    assert run.assessment.program_control.control.code in labels[0]
    assert "TestExecution object" not in labels[0]
    assert not form.fields["enabled"].description

    outsider = user_factory(role=None)
    RoleAssignment.objects.create(user=outsider, role=role, unit=other_unit)
    client.force_login(outsider)
    response = client.get(url)
    assert response.status_code == 200
    assert str(run.pk) not in {
        str(value) for value, _ in response.context["form"].fields["test_execution"].choices
    }


def test_service_rule_fields_use_localized_contextual_labels(client, release_actor):
    client.force_login(release_actor)
    form = client.get(reverse("management:service-management-create", args=["rules"])).context["form"]
    assert str(form.fields["minimum_priority"].label) == "Prioridade mínima"
    assert str(form.fields["period_days"].label) == "Período de observação (dias)"
    assert str(form.fields["due_days"].label) == "Prazo para melhoria (dias)"
    assert not form.fields["enabled"].description
