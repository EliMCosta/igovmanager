import pytest
from django.urls import reverse

from core.models import GovernanceSettings, ModuleConfiguration, OrganizationUnit, Role
from tests.support.frontend import has_control


def _empty_state(response):
    assert response.status_code == 200
    return response.content.decode().split('class="empty-state', 1)[1].split("</div>\n</div>", 1)[0]


@pytest.mark.django_db
def test_a_list_emptied_by_filters_offers_to_clear_them(client, user_factory):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    block = _empty_state(client.get(reverse("management:contract-list"), {"q": "no such contract"}))
    assert "Adjust or clear the filters to see more results." in block
    assert f'ui-button-secondary" href="{reverse("management:contract-list")}?' in block
    assert has_control(block, "Clear filters", tag="a") and "New contract" not in block

    # Tasks keep the tab and view the person was on.
    block = _empty_state(client.get(reverse("management:task-list"), {"tab": "pools", "q": "nothing"}))
    assert f'href="{reverse("management:task-list")}?tab=pools&amp;view=list' in block


@pytest.mark.django_db
def test_an_empty_main_list_offers_its_create_action_to_those_who_may_create(client, user_factory):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    block = _empty_state(client.get(reverse("management:contract-list")))
    assert f'ui-button-primary" href="{reverse("management:contract-create")}' in block
    assert has_control(block, "New contract", tag="a")

    client.force_login(user_factory(role=Role.AUDITOR))
    block = _empty_state(client.get(reverse("management:contract-list")))
    assert "empty-state-action" not in block


@pytest.mark.django_db
def test_settings_lists_the_setup_steps_until_they_are_done(client, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    page = client.get(reverse("management:settings-overview")).content.decode()
    assert "Getting started" in page and "3 steps left" in page
    for step in (
        "Complete the organization profile",
        "Create the organizational units",
        "Choose the modules",
    ):
        assert f"<strong>{step}</strong></a>" in page
    assert "Directory sign-in (optional)" in page
    completed = page.split("<summary>Completed steps", 1)[1].split("</details>", 1)[0]
    assert "<li>Assign roles to people</li>" in completed

    GovernanceSettings.load()
    GovernanceSettings.objects.update(organization_name="City of Example", currency="EUR")
    ModuleConfiguration.objects.create()
    page = client.get(reverse("management:settings-overview")).content.decode()
    assert "1 step left" in page

    OrganizationUnit.objects.create(code="TIC", name="Information Technology")
    assert "Getting started" not in client.get(reverse("management:settings-overview")).content.decode()


@pytest.mark.django_db
def test_a_default_name_in_any_language_still_counts_as_unnamed(client, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    GovernanceSettings.load()
    GovernanceSettings.objects.update(organization_name="Organização", currency="EUR")
    page = client.get(reverse("management:settings-overview")).content.decode()
    assert "<strong>Complete the organization profile</strong></a>" in page
