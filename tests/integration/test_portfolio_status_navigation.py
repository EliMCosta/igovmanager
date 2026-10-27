import pytest
from django.urls import reverse

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.models import CONTRACT_EFFECTIVE_STATUSES, ContractStatus, Lifecycle, SupplierStatus
from work.models import ProjectStatus

pytestmark = pytest.mark.django_db


@pytest.fixture
def portfolio_reader(user_factory):
    capabilities = (
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
        CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
        CapabilityCode.SERVICES_MANAGE,
        CapabilityCode.PRODUCTS_MANAGE,
        CapabilityCode.APPLICATIONS_MANAGE,
        CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
        CapabilityCode.PROCESSES_MANAGE,
        CapabilityCode.SUPPLIERS_MANAGE,
        CapabilityCode.CONTRACTS_MANAGE,
    )
    role = AccessRole.objects.create(code="PORTFOLIO_TABS", name="Portfolio tabs")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                code for capability in capabilities for code in granular_codes_for_capability(capability)
            }
        )
    )
    actor = user_factory(role=None)
    RoleAssignment.objects.create(user=actor, role=role, unit=None)
    return actor


@pytest.mark.parametrize(
    "route,parameter,choices,default",
    [
        ("project-list", "status", ProjectStatus.choices, ProjectStatus.ACTIVE),
        ("service-list", "lifecycle", Lifecycle.choices, Lifecycle.ACTIVE),
        ("product-list", "lifecycle", Lifecycle.choices, Lifecycle.ACTIVE),
        ("application-list", "lifecycle", Lifecycle.choices, Lifecycle.ACTIVE),
        ("configuration-item-list", "lifecycle", Lifecycle.choices, Lifecycle.ACTIVE),
        ("process-list", "lifecycle", Lifecycle.choices, Lifecycle.ACTIVE),
        ("supplier-list", "status", SupplierStatus.choices, SupplierStatus.ACTIVE),
        ("contract-list", "status", CONTRACT_EFFECTIVE_STATUSES, ContractStatus.NORMAL),
    ],
)
def test_portfolio_lists_expose_every_status_and_active_default(
    client, portfolio_reader, route, parameter, choices, default
):
    client.force_login(portfolio_reader)
    url = reverse(f"management:{route}")
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["status_filter_selected"] == default
    assert [tab["value"] for tab in response.context["status_filter_tabs"]] == [
        default,
        *[value for value, _ in choices if value != default],
        "",
    ]
    assert client.get(url, {parameter: ""}).context["status_filter_selected"] == ""
    for value, _ in choices:
        selected = client.get(url, {parameter: value})
        assert selected.status_code == 200
        assert selected.context["status_filter_selected"] == value
    invalid = client.get(url, {parameter: "NOT_A_STATUS"})
    assert invalid.status_code == 400
    assert invalid.context["status_filter_invalid"]


@pytest.mark.locale("en")
def test_project_list_shows_create_state_when_empty_and_unfiltered(client, portfolio_reader):
    client.force_login(portfolio_reader)
    response = client.get(reverse("management:project-list"))
    assert response.status_code == 200
    assert list(response.context["page"]) == []
    assert response.context["has_filters"] is False
    body = response.content.decode()
    assert reverse("management:project-create") in body
    assert "No projects yet." in body


def test_status_tabs_preserve_filters_reset_pages_and_clear_secondary_filters(client, portfolio_reader):
    client.force_login(portfolio_reader)
    response = client.get(
        reverse("management:service-list"),
        {"lifecycle": Lifecycle.ACTIVE, "q": "network", "page": "3"},
    )
    planned = next(tab for tab in response.context["status_filter_tabs"] if tab["value"] == Lifecycle.PLANNED)
    assert "q=network" in planned["url"]
    assert "page=" not in planned["url"]
    assert "lifecycle=ACTIVE" in response.context["status_filter_clear_url"]
    assert "scope_unit=" in response.context["status_filter_clear_url"]


@pytest.mark.parametrize(
    "route,parameter,selected,focus,target",
    [
        ("process-list", "lifecycle", "", "overdue", Lifecycle.ACTIVE),
        ("supplier-list", "status", "", "visible", SupplierStatus.ACTIVE),
        ("contract-list", "status", "", "critical-action", ContractStatus.NORMAL),
    ],
)
def test_switching_tabs_removes_conflicting_dashboard_focus(
    client, portfolio_reader, route, parameter, selected, focus, target
):
    client.force_login(portfolio_reader)
    response = client.get(
        reverse(f"management:{route}"),
        {parameter: selected, "focus": focus},
    )
    target_tab = next(tab for tab in response.context["status_filter_tabs"] if tab["value"] == target)
    assert "focus=" not in target_tab["url"]
