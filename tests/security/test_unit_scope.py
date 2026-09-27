from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import ModuleType
from unittest.mock import patch

import pytest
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
from core.permissions import (
    MANAGEMENT_UNIT_SCOPE_ATTR,
    CapabilityGrants,
    scope_queryset,
    unit_tree,
    unit_tree_scope,
)
from core.unit_scope import (
    MANAGEMENT_UNIT_SCOPE_SESSION_KEY,
    active_unit_scope,
    available_management_units,
    bind_management_unit_scope,
    management_unit_options,
    resolve_unit_scope,
)
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractPerformanceReview,
    GovernanceBody,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    PerformanceIndicator,
    PlanningCycle,
    PlanningMode,
    PlanningScope,
    PlanningTemplate,
    Publication,
    PublicationResource,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
)
from governance.services.contracts import scoped_suppliers
from governance.services.planning import scoped_planning_cycles
from governance.services.publication import scoped_publications
from governance.services.topology import scoped_topology_nodes
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective
from tests.support.work import grant_work_management as grant_work_management
from work.models import Project, ProjectStatus, Task
from work.permissions import can_manage_task, can_reassign_task, can_view_task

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


def page_get(client, *args, **kwargs):
    return client.get(*args, follow=True, **kwargs)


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
            dashboard = page_get(client, reverse("management:portfolio-overview"))
        assert dashboard.status_code == 200
        assert next(
            item["value"]
            for item in dashboard.context["domain_overview"][0]["items"]
            if item["label"] == "Serviços ativos"
        ) == len(expected)
        # The permission layer's two-column tree read; the selector reads its labels apart.
        tree_reads = [
            query
            for query in queries
            if 'SELECT "core_organizationunit"."id" AS "pk", '
            '"core_organizationunit"."parent_id" AS "parent_id" FROM' in query["sql"]
        ]
        assert len(tree_reads) == (2 if selected else 0)  # canonical redirect + page, one tree per request
        listing = page_get(client, reverse("management:service-list"))
        assert {item.pk for item in listing.context["page"]} == {services[key].pk for key in expected}
        if selected:
            assert "e unidades subordinadas" in dashboard.context["filters"]["scope_label"]
    select(client, scope_tree["tic"])
    assert (
        page_get(client, reverse("management:service-detail", args=[services["leaf"].pk])).status_code == 200
    )
    assert (
        page_get(client, reverse("management:service-detail", args=[services["adm"].pk])).status_code == 200
    )


def test_scope_selector_keeps_organization_root_for_own_mode(client, user_factory, scope_tree):
    scope_tree["outside"].delete()
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    client.force_login(user)
    response = page_get(client, reverse("management:service-list"))
    units = {option.pk for option in response.context["management_unit_scope"]["units"]}
    assert str(scope_tree["root"].pk) in units
    assert {str(scope_tree["tic"].pk), str(scope_tree["adm"].pk)} <= units
    assert scope_tree["root"] in available_management_units(user)
    assert (
        client.post(reverse("management:unit-scope-select"), {"unit": str(scope_tree["root"].pk)}).status_code
        == 302
    )


def test_scope_selector_keeps_distinct_roots(client, user_factory, scope_tree):
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    client.force_login(user)
    response = page_get(client, reverse("management:service-list"))
    assert {str(scope_tree["root"].pk), str(scope_tree["outside"].pk)} <= {
        option.pk for option in response.context["management_unit_scope"]["units"]
    }


def assignment_rows(user):
    return list(
        RoleAssignment.objects.filter(user=user).values_list("role_id", "unit_id", "role__capabilities__code")
    )


def test_scope_selector_options_follow_the_tree(user_factory, scope_tree, django_assert_num_queries):
    rows = assignment_rows(user_factory(role=Role.VIEWER))
    with django_assert_num_queries(1):
        options = management_unit_options(rows)
    # Roots and siblings by code; the inactive INFRA only appears while selected.
    assert [option.label for option in options] == [
        "OUT — Outra organização",
        "ROOT — Organização",
        "\u00a0\u00a0↳ ADM — Administração",
        "\u00a0\u00a0↳ TIC — TIC",
    ]
    assert management_unit_options(rows, scope_tree["leaf"])[-1].label == (
        "\u00a0\u00a0\u00a0\u00a0↳ INFRA — Infraestrutura"
    )
    scope_tree["outside"].delete()
    assert [option.label for option in management_unit_options(rows)] == [
        "ROOT — Organização",
        "\u00a0\u00a0↳ ADM — Administração",
        "\u00a0\u00a0↳ TIC — TIC",
    ]
    # A single option would repeat the default scope, unless it must be cleared.
    leaf_rows = assignment_rows(user_factory(role=Role.VIEWER, unit=scope_tree["adm"]))
    assert [option.pk for option in management_unit_options(leaf_rows)] == [str(scope_tree["adm"].pk)]
    assert [option.pk for option in management_unit_options(leaf_rows, scope_tree["adm"])] == [
        str(scope_tree["adm"].pk)
    ]
    configuration_only = user_factory(role=Role.ADMIN)
    assert management_unit_options(assignment_rows(configuration_only)) == []


@pytest.mark.parametrize("global_grant", [True, False])
def test_scope_selector_keeps_parent_and_child_for_exact_analysis(user_factory, global_grant):
    parent = OrganizationUnit.objects.create(code="ROOT", name="Organization")
    child = OrganizationUnit.objects.create(code="CHILD", name="Child", parent=parent)
    user = user_factory(role=Role.VIEWER, unit=None if global_grant else parent)
    assert set(available_management_units(user)) == {parent, child}
    assert [option.pk for option in management_unit_options(assignment_rows(user))] == [
        str(parent.pk),
        str(child.pk),
    ]


def test_scope_selector_explains_where_analysis_does_not_apply(client, user_factory, scope_tree):
    client.force_login(user_factory(role=Role.AUDITOR))
    audit = page_get(client, reverse("management:audit-list")).content.decode()
    publications = page_get(client, reverse("management:publication-list")).content.decode()
    assert "analysis-note" in audit
    assert "data-analysis-form" in audit
    assert 'id="management-unit-scope" name="scope_unit"' in publications
    assert "(inclui subordinadas)" not in publications

    client.force_login(user_factory(role=Role.VIEWER, unit=scope_tree["adm"]))
    assert (
        'id="management-unit-scope"' in page_get(client, reverse("management:service-list")).content.decode()
    )


@pytest.mark.parametrize("assignment", [None, "root", "tic"])
def test_saved_root_is_retained_only_while_authorized(client, user_factory, scope_tree, assignment):
    scope_tree.pop("outside").delete()
    services = services_for_tree(scope_tree)
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=scope_tree.get(assignment))
    client.force_login(user)
    session = client.session
    session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(scope_tree["root"].pk)
    session.save()

    response = page_get(client, reverse("management:service-list"))

    assert response.status_code == 200
    if assignment == "tic":
        assert MANAGEMENT_UNIT_SCOPE_SESSION_KEY not in client.session
        assert response.context["management_unit_scope"]["selected_id"] == ""
        assert active_unit_scope(response.wsgi_request.user).unit_id == "all"
    else:
        assert response.context["management_unit_scope"]["selected_id"] == str(scope_tree["root"].pk)
    subtree = {None: list(scope_tree), "root": ["root", "tic", "leaf", "adm"], "tic": ["tic", "leaf"]}
    assert {item.pk for item in response.context["page"]} == {services[key].pk for key in subtree[assignment]}


def test_parent_assignment_reads_the_subtree_and_selection_never_grants(user_factory, scope_tree):
    user = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    services = services_for_tree(scope_tree)
    subtree = {services["tic"], services["leaf"]}
    assert set(scope_queryset(Service.objects.all(), user)) == subtree
    assert (
        set(scope_queryset(Service.objects.all(), user, capability=CapabilityCode.SERVICES_MANAGE)) == subtree
    )
    assert set(available_management_units(user)) == {scope_tree["tic"], scope_tree["leaf"]}
    bind(user, scope_tree["root"])
    assert set(scope_queryset(Service.objects.all(), user)) == subtree
    bind(user, scope_tree["leaf"])
    assert set(scope_queryset(Service.objects.all(), user)) == {services["leaf"]}
    bind(user, scope_tree["adm"])
    assert not scope_queryset(Service.objects.all(), user).exists()


def indicator_at(unit, owner):
    # An indicator measures exactly one record: a service in the unit, or an organizational objective.
    link = (
        {
            "service": Service.objects.create(
                name="Medido", service_type=ServiceType.BUSINESS, description="KPI", unit=unit
            )
        }
        if unit
        else {"objective": planned_objective(code="OBJ", owner=owner)}
    )
    return PerformanceIndicator.objects.create(
        **link,
        code=f"KPI-{unit.code if unit else 'ORG'}",
        name="Disponibilidade",
        description="Disponibilidade mensal",
        unit=unit,
        owner=owner,
        management_level="OPERATIONAL" if unit else "STRATEGIC",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.5"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Apurado no período.",
    )


def measurement_of(indicator, user, end):
    return IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=end.replace(day=1),
        period_end=end,
        actual_value=Decimal("98.0"),
        measured_by=user,
    )


def test_parent_reads_child_indicators_but_writes_only_its_own_unit(client, user_factory, scope_tree):
    root, tic = scope_tree["root"], scope_tree["tic"]
    manager = user_factory(role=Role.SERVICE_ARCHITECT, unit=root)
    recorder = user_factory(role=Role.SERVICE_ARCHITECT, unit=tic)
    indicator = indicator_at(tic, recorder)
    this_month = timezone.localdate().replace(day=1)
    measurement = measurement_of(indicator, recorder, this_month - timedelta(days=1))
    grants = CapabilityGrants(manager)
    assert grants.units(CapabilityCode.INDICATORS_MANAGE, "update") == {str(root.pk)}
    assert str(tic.pk) in grants.units(CapabilityCode.INDICATORS_MANAGE, "read")

    client.force_login(manager)
    assert indicator in page_get(client, reverse("management:indicator-list")).context["page"]
    detail = page_get(client, reverse("management:indicator-detail", args=[indicator.pk]))
    assert detail.status_code == 200
    assert not detail.context["can_edit"] and not detail.context["can_measure"]
    assert page_get(client, f"/api/v1/management/indicators/{indicator.pk}/").status_code == 200
    payload = {
        "indicator": str(indicator.pk),
        "period_start": this_month.isoformat(),
        "period_end": timezone.localdate().isoformat(),
        "actual_value": "97.0000",
        "deduction_amount": "0.00",
    }
    for response in [
        page_get(client, reverse("management:indicator-edit", args=[indicator.pk])),
        client.post(reverse("management:measurement-create", args=[indicator.pk])),
        client.post(reverse("management:measurement-approve", args=[measurement.pk])),
        client.patch(
            f"/api/v1/management/indicators/{indicator.pk}/",
            {"name": "Alterado"},
            content_type="application/json",
        ),
        client.post("/api/v1/management/measurements/", payload, content_type="application/json"),
    ]:
        assert response.status_code in {403, 404}
    assert PerformanceIndicator.objects.get(pk=indicator.pk).name == "Disponibilidade"
    assert list(indicator.measurements.all()) == [measurement]
    # The same request succeeds where the assignment is exact.
    client.force_login(recorder)
    assert (
        client.post("/api/v1/management/measurements/", payload, content_type="application/json").status_code
        == 201
    )


def test_parent_reads_child_tasks_but_manages_only_its_own_unit(user_factory, scope_tree):
    manager = user_factory(role=None)
    grant_work_management(manager, unit=scope_tree["root"])
    task = Task.objects.create(title="Na TIC", unit=scope_tree["tic"], assignee=manager)
    assert can_view_task(manager, task)
    assert not can_manage_task(manager, task)
    assert not can_reassign_task(manager, task)


def test_parent_cannot_link_or_delete_child_records_through_the_api(client, user_factory, scope_tree):
    root, tic = scope_tree["root"], scope_tree["tic"]
    nodes = [
        Service.objects.create(
            name=name, service_type=ServiceType.BUSINESS, description=name, unit=tic
        ).topology_node
        for name in ("Origem", "Destino")
    ]
    edge = {"source": str(nodes[0].pk), "target": str(nodes[1].pk), "relation": "COMPOSED_OF"}
    contract = Contract.objects.create(
        number="1", year=2026, object="Suporte", supplier=Supplier.objects.create(legal_name="F"), unit=tic
    )
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=root)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        reference_month=timezone.localdate().replace(day=1),
        prepared_by=inspector,
        summary="Rascunho",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    review_url = f"/api/v1/portfolio/contract-performance-reviews/{review.pk}/"
    for unit, edge_status, delete_statuses in [(root, 403, {403, 404}), (tic, 201, {204})]:
        client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=unit))
        response = client.post(
            "/api/v1/management/topology/relationships/", edge, content_type="application/json"
        )
        assert response.status_code == edge_status
        if unit == tic:
            RoleAssignment.objects.create(user=inspector, role=Role.CONTRACT_INSPECTOR, unit=tic)
        client.force_login(inspector)
        assert page_get(client, review_url).status_code == 200
        assert client.delete(review_url).status_code in delete_statuses


def test_direction_records_are_common_to_module_readers(client, user_factory, scope_tree):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    indicator = indicator_at(None, owner)
    measurement = measurement_of(indicator, owner, timezone.localdate())
    body = GovernanceBody.objects.create(code="BOARD", name="Comitê", mandate="Deliberar", chair=owner)
    reader = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    outsider = user_factory(role=Role.PROJECT_MANAGER, unit=scope_tree["tic"])

    def visible(user):
        return {indicator, body} & {
            *scope_queryset(PerformanceIndicator.objects.all(), user),
            *scope_queryset(GovernanceBody.objects.all(), user),
        }

    assert visible(reader) == {indicator, body}
    assert visible(outsider) == set()
    bind(reader, scope_tree["root"])
    assert visible(reader) == set()  # common records are now in the institutional partition
    bind(reader, scope_tree["tic"])
    assert visible(reader) == set()
    client.force_login(reader)
    assert page_get(client, reverse("management:indicator-detail", args=[indicator.pk])).status_code == 200
    measurements = page_get(client, "/api/v1/management/measurements/").json()
    assert [item["id"] for item in measurements.get("results", measurements)] == [str(measurement.pk)]
    client.force_login(outsider)
    assert page_get(client, reverse("management:indicator-detail", args=[indicator.pk])).status_code in {
        403,
        404,
    }


def test_compliance_uses_authorized_descendants_and_institutional_records(client, user_factory, scope_tree):
    programs = {
        key: ComplianceProgram.objects.create(code=key, name=key, unit=unit)
        for key, unit in {**scope_tree, "institutional": None}.items()
    }
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=scope_tree["root"])
    RoleAssignment.objects.create(user=user, role=Role.COMPLIANCE_MANAGER, unit=scope_tree["tic"])
    bind(user, scope_tree["root"])
    assert set(scoped_programs(user)) == {programs["tic"], programs["leaf"]}
    assert can_view_program(user, programs["leaf"])
    assert not can_view_program(user, programs["adm"])
    assert not can_view_program(user, programs["institutional"])
    client.force_login(user)
    select(client, scope_tree["root"])
    response = page_get(client, reverse("management:management-overview"))
    assert response.context["charts"]["compliance"]["state"] == "empty"

    admin = user_factory(superuser=True)
    RoleAssignment.objects.create(user=admin, role=Role.GOVERNANCE_MANAGER, unit=None)
    RoleAssignment.objects.create(user=admin, role=Role.COMPLIANCE_MANAGER, unit=None)
    bind(admin, scope_tree["root"])
    assert set(scoped_programs(admin)) == {programs[key] for key in ["root", "tic", "leaf", "adm"]}
    assert can_view_program(admin, programs["institutional"])
    bind(admin, scope_tree["tic"])
    assert set(scoped_programs(admin)) == {programs["tic"], programs["leaf"]}
    assert can_view_program(admin, programs["leaf"])
    assert can_view_program(admin, programs["institutional"])
    assert can_view_program(admin, programs["adm"])


def test_supplier_registry_is_common_and_topology_follows_the_read_subtree(user_factory, scope_tree):
    services = services_for_tree(scope_tree)
    shared = Supplier.objects.create(legal_name="Compartilhado")
    other = Supplier.objects.create(legal_name="Outra árvore")
    uncontracted = Supplier.objects.create(legal_name="Sem contrato")
    for number, supplier, unit_key in [
        ("1", shared, "tic"),
        ("2", shared, "leaf"),
        ("3", other, "adm"),
        ("4", other, "outside"),
    ]:
        Contract.objects.create(
            number=number, year=2026, object=number, supplier=supplier, unit=scope_tree[unit_key]
        )
    user = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    assert set(scoped_suppliers(user)) == {shared, other, uncontracted}
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=scope_tree["tic"])
    assert list(scoped_suppliers(inspector)) == [shared]
    nodes = scoped_topology_nodes(user)
    assert {services["tic"].topology_node, services["leaf"].topology_node, shared.topology_node} <= set(nodes)
    assert services["root"].topology_node not in nodes
    assert services["adm"].topology_node not in nodes
    assert other.topology_node not in nodes
    bind(user, scope_tree["tic"])
    assert list(scoped_suppliers(user)) == [shared]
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
    Publication.objects.create(
        resource_type=PublicationResource.PAGE,
        slug="institutional",
        title="Página",
        created_by=author,
        updated_by=author,
    )
    user = user_factory(role=Role.VIEWER, unit=scope_tree["tic"])
    bind(user, scope_tree["root"])
    assert set(scoped_publications(user)) == {publications["tic"], publications["leaf"]}
    admin = user_factory(role=Role.EDITOR)
    bind(admin, scope_tree["root"])
    assert set(scoped_publications(admin)) == {
        *(publications[key] for key in ["root", "tic", "leaf", "adm"]),
    }
    bind(admin, scope_tree["tic"])
    assert set(scoped_publications(admin)) == {publications["tic"], publications["leaf"]}


def test_tree_is_cached_only_for_current_request_and_survives_cycles(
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
    assert resolve_unit_scope(OrganizationUnit.objects.get(pk=scope_tree["tic"].pk)).unit_ids == frozenset(
        str(scope_tree[key].pk) for key in ["tic", "root", "adm"]
    )
    # A request reads the tree once; a saved unit switches the rest of it to live reads.
    adm = scope_tree["adm"]
    with unit_tree_scope():
        with django_assert_num_queries(1):
            assert unit_tree() is unit_tree()
        adm.parent = scope_tree["outside"]
        adm.save()
        assert str(adm.pk) in unit_tree().descendant_ids({str(scope_tree["outside"].pk)})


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
            title=f"ScopeTask {key}",
            unit=unit,
            project=projects[key],
            assignee=user,
            due_date=today - timedelta(days=1),
        )
    client.force_login(user)
    for selected, expected in [
        ("root", {"root", "tic", "leaf", "adm"}),
        ("tic", {"tic", "leaf"}),
        (None, set(projects)),
    ]:
        select(client, scope_tree[selected] if selected else None)
        dashboard = page_get(client, reverse("management:portfolio-overview"))
        portfolio = {item["label"]: item for item in dashboard.context["domain_overview"][0]["items"]}
        assert portfolio["Projetos ativos"]["value"] == len(expected)
        assert portfolio["Projetos em atenção"]["value"] == len(expected)
        assert "work_summary" not in dashboard.context
        attention_list = page_get(client, portfolio["Projetos em atenção"]["url"])
        assert {item.pk for item in attention_list.context["page"]} == {projects[key].pk for key in expected}
        project_list = page_get(client, reverse("management:project-list"))
        task_list = page_get(client, reverse("management:task-list"), {"tab": "managed", "q": "ScopeTask"})
        assert {item.pk for item in project_list.context["page"]} == {projects[key].pk for key in expected}
        assert {item.pk for item in task_list.context["page"]} == {tasks[key].pk for key in expected}
        assert task_list.context["counters"]["open"] >= len(expected)
        assert task_list.context["counters"]["overdue"] == len(expected)
    select(client, scope_tree["tic"])
    for kind, records in [("project", projects), ("task", tasks)]:
        assert (
            page_get(client, reverse(f"management:{kind}-detail", args=[records["leaf"].pk])).status_code
            == 200
        )
        assert (
            page_get(client, reverse(f"management:{kind}-detail", args=[records["adm"].pk])).status_code
            == 200
        )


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
        [cycles[key] for key in ["tic", "adm"]], key=lambda item: item.code
    )
    bind(owner, scope_tree["tic"])
    assert set(scoped_planning_cycles(owner)) == {cycles["tic"]}
    assert scoped_planning_cycles(owner).count() == 1
    restricted = user_factory(role=Role.GOVERNANCE_MANAGER, unit=scope_tree["root"])
    bind(restricted, scope_tree["root"])
    assert set(scoped_planning_cycles(restricted)) == {cycles[key] for key in ["tic", "adm"]}
    leaf_reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=scope_tree["leaf"])
    assert set(scoped_planning_cycles(leaf_reader)) == {cycles["tic"], cycles["institutional"]}
