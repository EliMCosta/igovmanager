from __future__ import annotations

from datetime import timedelta
from types import ModuleType
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path, resolve, reverse
from django.utils import timezone

from compliance.models import ComplianceProgram
from compliance.permissions import can_view_program, scoped_programs
from core.middleware import ModuleAvailabilityMiddleware
from core.models import CapabilityCode, ModuleConfiguration, OrganizationUnit, Role, RoleAssignment
from core.permissions import MANAGEMENT_UNIT_SCOPE_ATTR, scope_queryset
from core.unit_scope import (
    MANAGEMENT_UNIT_SCOPE_SESSION_KEY,
    active_unit_scope,
    available_management_units,
    bind_management_unit_scope,
    resolve_unit_scope,
)
from governance.models import (
    Contract,
    GovernanceBody,
    PlanningCycle,
    PlanningMode,
    PlanningScope,
    PlanningTemplate,
    Publication,
    PublicationResource,
    Service,
    ServiceType,
    Supplier,
)
from governance.services.contracts import scoped_suppliers
from governance.services.planning import scoped_planning_cycles
from governance.services.publication import scoped_publications
from governance.services.topology import scoped_topology_nodes
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from work.models import Project, ProjectStatus, Task

pytestmark = pytest.mark.django_db


def test_management_scope_and_module_enforcement_follow_the_mounted_routes(user_factory):
    root = OrganizationUnit.objects.create(code="ROOT", name="Organization")
    unit = OrganizationUnit.objects.create(code="MOUNT", name="Mounted unit", parent=root)
    user = user_factory(role=Role.VIEWER, unit=unit)
    urls = ModuleType("mounted_security_urls")
    urls.urlpatterns = [path("workspace/", include("governance.management_urls"))]
    with override_settings(ROOT_URLCONF=urls):
        request = RequestFactory().get(reverse("management:service-list"))
        request.user = user
        request.session = {MANAGEMENT_UNIT_SCOPE_SESSION_KEY: str(unit.pk)}
        request.resolver_match = resolve(request.path)
        bind_management_unit_scope(request)
        assert request.management_unit_scope == unit
        assert active_unit_scope(user).unit_ids == frozenset({str(unit.pk)})

        ModuleConfiguration.objects.create(disabled_keys=["services"])
        middleware = ModuleAvailabilityMiddleware(lambda request: HttpResponse())
        with patch("django.shortcuts.render", return_value=HttpResponse(status=403)) as render:
            response = middleware.process_view(request, request.resolver_match.func, (), {})
        assert response.status_code == 403
        assert render.call_args.kwargs["status"] == 403


@pytest.fixture
def scope_tree():
    root = OrganizationUnit.objects.create(code="ROOT", name="Organização")
    tic = OrganizationUnit.objects.create(code="TIC", name="TIC", parent=root)
    leaf = OrganizationUnit.objects.create(code="INFRA", name="Infraestrutura", parent=tic, active=False)
    adm = OrganizationUnit.objects.create(code="ADM", name="Administração", parent=root)
    outside = OrganizationUnit.objects.create(code="OUT", name="Outra organização")
    return {"root": root, "tic": tic, "leaf": leaf, "adm": adm, "outside": outside}


def select(client, unit):
    response = client.post(
        reverse("management:unit-scope-select"),
        {"unit": str(unit.pk) if unit else ""},
    )
    assert response.status_code == 302


def bind(user, unit):
    setattr(user, MANAGEMENT_UNIT_SCOPE_ATTR, str(unit.pk) if unit else "")
    user._management_unit_scope = unit


def services_for_tree(tree):
    return {
        key: Service.objects.create(
            name=f"Serviço {key}", service_type=ServiceType.BUSINESS, description=key, unit=unit
        )
        for key, unit in tree.items()
    }


def test_dashboard_and_list_consolidate_hierarchy_and_clear_selection(client, user_factory, scope_tree):
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    services = services_for_tree(scope_tree)
    client.force_login(user)
    for selected, expected in [
        ("tic", {"tic", "leaf"}),
        ("root", {"root", "tic", "leaf", "adm"}),
        (None, set(scope_tree)),
    ]:
        select(client, scope_tree[selected] if selected else None)
        with CaptureQueriesContext(connection) as queries:
            dashboard = client.get(reverse("management:portfolio-overview"))
        assert dashboard.status_code == 200
        assert next(
            item["value"]
            for item in dashboard.context["domain_overview"][0]["items"]
            if item["label"] == "Serviços ativos"
        ) == len(expected)
        tree_reads = [
            query
            for query in queries
            if 'SELECT "core_organizationunit"."id" AS "pk", "core_organizationunit"."parent_id"'
            in query["sql"]
        ]
        assert len(tree_reads) == (2 if selected else 0)
        listing = client.get(reverse("management:service-list"))
        assert {item.pk for item in listing.context["page"]} == {services[key].pk for key in expected}
        if selected:
            assert "e unidades subordinadas" in dashboard.context["filters"]["scope_label"]
    select(client, scope_tree["tic"])
    assert client.get(reverse("management:service-detail", args=[services["leaf"].pk])).status_code == 200
    assert client.get(reverse("management:service-detail", args=[services["adm"].pk])).status_code == 404


def test_scope_selector_hides_organization_root(client, user_factory, scope_tree):
    scope_tree["outside"].delete()
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    client.force_login(user)
    response = client.get(reverse("management:service-list"))
    units = list(response.context["management_unit_scope"]["units"])
    assert scope_tree["root"] not in units
    assert {scope_tree["tic"], scope_tree["adm"]} <= set(units)
    assert scope_tree["root"] in available_management_units(user)
    assert (
        client.post(reverse("management:unit-scope-select"), {"unit": str(scope_tree["root"].pk)}).status_code
        == 404
    )


def test_scope_selector_keeps_distinct_roots(client, user_factory, scope_tree):
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    client.force_login(user)
    response = client.get(reverse("management:service-list"))
    assert {scope_tree["root"], scope_tree["outside"]} <= set(
        response.context["management_unit_scope"]["units"]
    )


@pytest.mark.parametrize("assignment", [None, "root", "tic"])
def test_saved_organization_root_resets_to_authorized_default(client, user_factory, scope_tree, assignment):
    scope_tree.pop("outside").delete()
    services = services_for_tree(scope_tree)
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=scope_tree.get(assignment))
    client.force_login(user)
    session = client.session
    session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(scope_tree["root"].pk)
    session.save()

    response = client.get(reverse("management:service-list"))

    assert response.status_code == 200
    assert MANAGEMENT_UNIT_SCOPE_SESSION_KEY not in client.session
    assert response.context["management_unit_scope"]["selected"] is None
    assert active_unit_scope(response.wsgi_request.user) is None
    expected = services.values() if assignment is None else [services[assignment]]
    assert {item.pk for item in response.context["page"]} == {item.pk for item in expected}


def test_parent_selection_never_grants_child_permissions(user_factory, scope_tree):
    user = user_factory(role=Role.VIEWER, unit=scope_tree["root"])
    services = services_for_tree(scope_tree)
    bind(user, scope_tree["root"])
    assert set(scope_queryset(Service.objects.all(), user)) == {services["root"]}
    assert set(available_management_units(user)) == {
        scope_tree[key] for key in ["root", "tic", "leaf", "adm"]
    }
    RoleAssignment.objects.create(user=user, role=Role.VIEWER, unit=scope_tree["tic"])
    assert set(scope_queryset(Service.objects.all(), user)) == {services["root"], services["tic"]}
    assert set(scope_queryset(Service.objects.all(), user, capability=CapabilityCode.SERVICES_MANAGE)) == {
        services["root"],
        services["tic"],
    }


def test_compliance_uses_authorized_descendants_and_institutional_records(client, user_factory, scope_tree):
    programs = {
        key: ComplianceProgram.objects.create(code=key, name=key, unit=unit)
        for key, unit in {**scope_tree, "institutional": None}.items()
    }
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=scope_tree["root"])
    RoleAssignment.objects.create(user=user, role=Role.COMPLIANCE_MANAGER, unit=scope_tree["tic"])
    bind(user, scope_tree["root"])
    assert set(scoped_programs(user)) == {programs["tic"]}
    assert can_view_program(user, programs["tic"])
    assert not can_view_program(user, programs["leaf"])
    assert not can_view_program(user, programs["institutional"])
    client.force_login(user)
    select(client, scope_tree["root"])
    response = client.get(reverse("management:management-overview"))
    assert response.context["charts"]["compliance"]["state"] == "empty"

    admin = user_factory(superuser=True)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    RoleAssignment.objects.create(user=admin, role=Role.COMPLIANCE_MANAGER, unit=None)
    bind(admin, scope_tree["root"])
    assert set(scoped_programs(admin)) == {
        programs[key] for key in ["root", "tic", "leaf", "adm", "institutional"]
    }
    assert can_view_program(admin, programs["institutional"])
    bind(admin, scope_tree["tic"])
    assert set(scoped_programs(admin)) == {programs["tic"], programs["leaf"]}
    assert can_view_program(admin, programs["leaf"])
    assert not can_view_program(admin, programs["institutional"])
    assert not can_view_program(admin, programs["adm"])


def test_shared_suppliers_and_topology_intersect_permissions_on_same_contract(user_factory, scope_tree):
    services = services_for_tree(scope_tree)
    shared = Supplier.objects.create(legal_name="Compartilhado")
    denied = Supplier.objects.create(legal_name="Outra árvore e unidade proibida")
    for number, supplier, unit_key in [
        ("1", shared, "tic"),
        ("2", shared, "leaf"),
        ("3", denied, "adm"),
        ("4", denied, "outside"),
    ]:
        Contract.objects.create(
            number=number, year=2026, object=number, supplier=supplier, unit=scope_tree[unit_key]
        )
    user = user_factory(role=Role.VIEWER, unit=scope_tree["root"])
    for key in ["tic", "outside"]:
        RoleAssignment.objects.create(user=user, role=Role.VIEWER, unit=scope_tree[key])
    bind(user, scope_tree["root"])
    assert list(scoped_suppliers(user)) == [shared]
    nodes = scoped_topology_nodes(user)
    assert shared.topology_node in nodes
    assert denied.topology_node not in nodes
    assert services["tic"].topology_node in nodes
    assert services["leaf"].topology_node not in nodes
    assert services["outside"].topology_node not in nodes
    assert nodes.count() == 4  # ROOT, TIC, the authorized contract and the shared supplier.
    assert scoped_topology_nodes(user, roles=(CapabilityCode.SERVICES_MANAGE,)).exists()
    admin = user_factory(superuser=True)
    RoleAssignment.objects.create(user=admin, role=Role.SERVICE_ARCHITECT, unit=None)
    RoleAssignment.objects.create(user=admin, role=Role.CONTRACT_MANAGER, unit=None)
    bind(admin, scope_tree["tic"])
    assert list(scoped_suppliers(admin)) == [shared]
    assert scoped_topology_nodes(admin).filter(supplier=shared).count() == 1


def test_publications_respect_subtree_and_authorization(user_factory, scope_tree):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    services = services_for_tree(scope_tree)
    publications = {
        key: Publication.objects.create(
            resource_type=PublicationResource.SERVICE,
            resource_id=service.pk,
            slug=key,
            title=key,
            created_by=author,
            updated_by=author,
        )
        for key, service in services.items()
    }
    page = Publication.objects.create(
        resource_type=PublicationResource.PAGE,
        slug="institutional",
        title="Página",
        created_by=author,
        updated_by=author,
    )
    user = user_factory(role=Role.VIEWER, unit=scope_tree["root"])
    RoleAssignment.objects.create(user=user, role=Role.VIEWER, unit=scope_tree["tic"])
    bind(user, scope_tree["root"])
    assert set(scoped_publications(user)) == {publications["root"], publications["tic"]}
    admin = user_factory(role=Role.EDITOR)
    bind(admin, scope_tree["root"])
    assert set(scoped_publications(admin)) == {
        page,
        *(publications[key] for key in ["root", "tic", "leaf", "adm"]),
    }
    bind(admin, scope_tree["tic"])
    assert set(scoped_publications(admin)) == {publications["tic"], publications["leaf"]}


def test_tree_is_cached_only_for_current_request_and_detects_cycles(
    user_factory, scope_tree, django_assert_num_queries
):
    user = user_factory(superuser=True)
    bind(user, scope_tree["root"])
    with django_assert_num_queries(1):
        assert active_unit_scope(user).unit_ids == frozenset(
            str(scope_tree[key].pk) for key in ["root", "tic", "leaf", "adm"]
        )
        assert active_unit_scope(user) is resolve_unit_scope(scope_tree["root"])
    OrganizationUnit.objects.filter(pk=scope_tree["leaf"].pk).update(parent=scope_tree["outside"])
    bind(user, OrganizationUnit.objects.get(pk=scope_tree["root"].pk))
    assert str(scope_tree["leaf"].pk) not in active_unit_scope(user).unit_ids
    OrganizationUnit.objects.filter(pk=scope_tree["root"].pk).update(parent=scope_tree["tic"])
    with pytest.raises(ValidationError, match="ciclos"):
        resolve_unit_scope(OrganizationUnit.objects.get(pk=scope_tree["tic"].pk))


def test_work_counts_lists_and_details_share_scope(client, user_factory, scope_tree):
    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(user)
    today = timezone.localdate()
    projects, tasks = {}, {}
    for key, unit in {**scope_tree, "institutional": None}.items():
        projects[key] = Project.objects.create(
            code=key,
            title=key,
            description=key,
            unit=unit,
            manager=user,
            created_by=user,
            updated_by=user,
            planned_start=today - timedelta(days=10),
            planned_end=today + timedelta(days=30),
            status=ProjectStatus.PLANNED,
        )
        plan_execution(project=projects[key])
        projects[key].status = ProjectStatus.ACTIVE
        projects[key].save()
        tasks[key] = Task.objects.create(
            title=key,
            unit=unit,
            project=projects[key],
            assignee=user,
            due_date=today - timedelta(days=1),
        )
    client.force_login(user)
    for selected, expected in [
        ("root", {"root", "tic", "leaf", "adm", "institutional"}),
        ("tic", {"tic", "leaf"}),
        (None, set(projects)),
    ]:
        select(client, scope_tree[selected] if selected else None)
        dashboard = client.get(reverse("management:portfolio-overview"))
        portfolio = {item["label"]: item for item in dashboard.context["domain_overview"][0]["items"]}
        assert portfolio["Projetos ativos"]["value"] == len(expected)
        assert portfolio["Projetos em atenção"]["value"] == len(expected)
        assert "work_summary" not in dashboard.context
        attention_list = client.get(portfolio["Projetos em atenção"]["url"])
        assert {item.pk for item in attention_list.context["page"]} == {projects[key].pk for key in expected}
        project_list = client.get(reverse("management:project-list"))
        task_list = client.get(reverse("management:task-list"))
        assert {item.pk for item in project_list.context["page"]} == {projects[key].pk for key in expected}
        assert {item.pk for item in task_list.context["page"]} == {tasks[key].pk for key in expected}
        assert task_list.context["counters"]["open"] >= len(expected)
        assert task_list.context["counters"]["overdue"] == len(expected)
    select(client, scope_tree["tic"])
    for kind, records in [("project", projects), ("task", tasks)]:
        assert client.get(reverse(f"management:{kind}-detail", args=[records["leaf"].pk])).status_code == 200
        assert client.get(reverse(f"management:{kind}-detail", args=[records["adm"].pk])).status_code == 404


def test_planning_preserves_institutional_visibility_and_deduplicates_subtree(user_factory, scope_tree):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    body = GovernanceBody.objects.create(code="BOARD", name="Comitê", mandate="Deliberar", chair=owner)
    cycles = {}
    for key, units in {
        "tic": [scope_tree["tic"], scope_tree["leaf"]],
        "adm": [scope_tree["adm"]],
        "outside": [scope_tree["outside"]],
        "institutional": [],
    }.items():
        cycle = PlanningCycle.objects.create(
            code=key,
            title=key,
            mode=PlanningMode.CONSOLIDATED,
            scope=PlanningScope.SELECTED_UNITS if units else PlanningScope.INSTITUTIONAL,
            template=PlanningTemplate.objects.get(code="SISP"),
            owner=owner,
            created_by=owner,
            preparation_body=body,
            inventory_body=body,
            final_body=body,
        )
        cycle.covered_units.add(*units)
        cycles[key] = cycle
    bind(owner, scope_tree["root"])
    assert list(scoped_planning_cycles(owner)) == sorted(
        [cycles[key] for key in ["tic", "adm", "institutional"]], key=lambda item: item.code
    )
    bind(owner, scope_tree["tic"])
    assert set(scoped_planning_cycles(owner)) == {cycles["tic"], cycles["institutional"]}
    assert scoped_planning_cycles(owner).count() == 2
    restricted = user_factory(role=Role.GOVERNANCE_MANAGER, unit=scope_tree["root"])
    bind(restricted, scope_tree["root"])
    assert set(scoped_planning_cycles(restricted)) == {cycles["institutional"]}
    RoleAssignment.objects.create(user=restricted, role=Role.GOVERNANCE_MANAGER, unit=scope_tree["tic"])
    assert set(scoped_planning_cycles(restricted)) == {cycles["tic"], cycles["institutional"]}
