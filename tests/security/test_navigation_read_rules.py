"""The menu, the local tabs and the pages answer from one read rule per destination."""

import pytest
from django.urls import reverse

from core.models import Role
from core.navigation import ITEMS, READ_RULES, can_read_navigation

ACCOUNTS = [(role, True) for role in Role if role != Role.ADMIN] + [
    (Role.AUDITOR, False),
    (Role.EDITOR, False),
    (Role.CONTRACT_MANAGER, False),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("role", "at_unit"), ACCOUNTS)
def test_menu_tabs_and_pages_follow_the_read_rules(client, unit, user_factory, role, at_unit):
    user = user_factory(role=role, unit=unit if at_unit else None)
    client.force_login(user)
    context = client.get(reverse("management:task-list")).context
    links = [link for section in context["management_sidebar"] for link in section["items"]]
    links += context["management_pinned"]
    failures = []
    for link in links:
        # Workspaces redirect to their first readable tab.
        response = client.get(link["url"], follow=True)
        if response.status_code != 200:
            failures.append(f"menu {link['key']} {response.status_code}")
            continue
        local = response.context["management_navigation"]["local_navigation"]
        for tab in local.get("primary", []) + local.get("secondary", []):
            if (status := client.get(tab["url"], follow=True).status_code) != 200:
                failures.append(f"tab {tab['key']} on {link['key']} {status}")
    shown = {link["key"] for link in links}
    for key in READ_RULES.keys() & ITEMS.keys():
        readable = can_read_navigation(user, key)
        status = client.get(reverse(ITEMS[key].url_name), follow=True).status_code
        if status != (200 if readable else 403):
            failures.append(f"page {key} {status}")
        # Shown links were opened above; a readable page must not be missing.
        if readable and key != "applications" and key not in shown:
            failures.append(f"menu hides {key}")
    assert not failures, "\n".join(failures)


def test_workspace_rules_match_their_tabs():
    from governance.release_api import MODEL_CAPABILITIES
    from governance.release_views import RESOURCES, TABS
    from governance.service_management_api import RESOURCES as SERVICE_RESOURCES
    from governance.services.service_management import _readers

    def capabilities(key, extra=()):
        rules = [rule for rule in READ_RULES[key] if rule not in extra]
        assert all(action == "read" and not global_only for _, action, global_only in rules)
        return {capability for capability, _, _ in rules}

    assert capabilities("service-management") == {
        str(capability) for model, _ in SERVICE_RESOURCES.values() for capability in _readers(model)
    }
    # Integration administrators open the executors tab to configure executors.
    configure = ("settings.integrations.manage", "update", False)
    assert configure in READ_RULES["releases"]
    assert capabilities("releases", [configure]) == {
        str(MODEL_CAPABILITIES[RESOURCES[tab][0]]) for tab in TABS
    }
