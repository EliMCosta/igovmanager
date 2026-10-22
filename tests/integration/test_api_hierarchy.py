import uuid
from urllib.parse import urlsplit

import pytest
from django.urls import Resolver404, URLResolver, get_resolver, resolve, reverse


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("guidingdocument-list", "/api/v1/governance/guiding-documents/"),
        ("governancebody-list", "/api/v1/governance/organization/bodies/"),
        ("governancerisk-list", "/api/v1/management/risks/"),
        ("risk-policy-list", "/api/v1/management/risks/policies/"),
        ("versions-list", "/api/v1/management/releases/versions/"),
        ("supplierevaluation-list", "/api/v1/management/suppliers/assessments/"),
        ("planningcycle-list", "/api/v1/management/planning/cycles/"),
        ("compliance-external-audit-diligence-list", "/api/v1/management/compliance/diligences/"),
        ("contractperformancereview-list", "/api/v1/portfolio/contracts/performance-reviews/"),
        ("management-program-list", "/api/v1/portfolio/portfolio-management/program/"),
        ("acquisition-catalog-list", "/api/v1/portfolio/acquisition-catalogs/"),
        ("service-management-benefits-list", "/api/v1/management/service-management/benefits/"),
        ("compliance-program-list", "/api/v1/management/compliance/programs/"),
        ("project-list", "/api/v1/portfolio/projects/"),
        ("service-list", "/api/v1/portfolio/services/"),
        ("publication-list", "/api/v1/operation/publications/"),
        ("importbatch-list", "/api/v1/operation/imports/"),
        ("integrations:glpiconnection-list", "/api/v1/settings/integrations/glpi/"),
        ("task-pool-policy-list", "/api/v1/tasks/pool-policies/"),
        ("task-list", "/api/v1/tasks/"),
    ],
)
def test_api_resource_groups(name, path):
    assert reverse(name) == path
    assert resolve(path).view_name == name


def api_collections(patterns=None, namespace=""):
    for pattern in get_resolver().url_patterns if patterns is None else patterns:
        if isinstance(pattern, URLResolver):
            yield from api_collections(
                pattern.url_patterns, namespace + (pattern.namespace + ":" if pattern.namespace else "")
            )
        elif getattr(pattern.callback, "actions", None) and pattern.name.endswith("-list"):
            yield namespace + pattern.name


def test_all_api_collections_have_an_explicit_group_or_global_resource():
    for name in set(api_collections()):
        path = reverse(name)
        assert path.startswith("/api/v1/"), name
        assert path.split("/")[3] in {
            "governance",
            "management",
            "portfolio",
            "operation",
            "settings",
            "tasks",
            "notifications",
            "search",
        }, path
        assert path.endswith("/"), path


def management_routes(patterns=None, prefix=""):
    for pattern in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from management_routes(pattern.url_patterns, route)
        elif route.startswith("manage/"):
            yield route


def has_management_pages(path, routes):
    for probe in (f"/manage/{path}/", f"/manage/{path}/{uuid.uuid4()}/"):
        try:
            if resolve(probe).route.startswith("manage/"):
                return True
        except Resolver404:
            pass
    return any(route.startswith(f"manage/{path}/") for route in routes)


def test_api_collections_mirror_management_pages():
    """A collection lives where its pages live, or inside the module of its parent's pages."""
    routes = set(management_routes())
    for name in set(api_collections()):
        path = reverse(name).removeprefix("/api/v1/").rstrip("/")
        module = path.rpartition("/")[0]
        assert has_management_pages(path, routes) or (
            "/" in module and has_management_pages(module, routes)
        ), path


def test_api_collections_close_with_the_modules_of_their_mirrored_pages():
    """Switching off a module that closes a collection's pages closes the collection too (G24)."""
    from core.module_access import ModuleAvailability, html_requirements, route_requirements

    # Collections whose records are edited on pages off the API path.
    elsewhere = {
        "ictstrategicobjectiveversion-list": "planning-content-edit",
        "ictobjectivealignment-list": "planning-ict-alignment-edit",
        "planning-procurement-allocations-list": "planning-allocation-edit",
        "planning-operational-handovers-list": "planning-handover",
        "acquisition-compatibility-list": "acquisition-item-detail",
    }
    open_apis = []
    for name in sorted(set(api_collections())):
        api = route_requirements(resolve(reverse(name)))
        if name in elsewhere:
            pages = [html_requirements("management", elsewhere[name])]
        else:
            path = reverse(name).removeprefix("/api/v1/").rstrip("/")
            pages = []
            for probe in (f"/manage/{path}/", f"/manage/{path}/{uuid.uuid4()}/"):
                try:
                    match = resolve(probe)
                except Resolver404:
                    continue
                if match.route.startswith("manage/"):
                    pages.append(route_requirements(match))
        open_apis += [(name, key) for page in pages for key in page if ModuleAvailability({key}).allows(api)]
    assert open_apis == []


def test_index_contains_only_existing_collection_routes():
    from config.api_urls import api_root

    assert set(api_root.values()) == set(api_collections())
    for name in api_root.values():
        assert resolve(reverse(name)).view_name == name


def test_integrations_has_no_second_api_index():
    with pytest.raises(Resolver404):
        resolve("/api/v1/settings/integrations/")


@pytest.mark.django_db
@pytest.mark.parametrize("suffix", ["", ".json"])
def test_api_index_discovers_every_collection(client, user_factory, suffix):
    client.force_login(user_factory())
    response = client.get("/api/v1/" + suffix)
    assert response.status_code == 200
    links = response.json()
    kwargs = {"format": "json"} if suffix else {}
    expected = {reverse(name, kwargs=kwargs) for name in api_collections()}
    actual = {urlsplit(url).path for url in links.values()}
    assert actual == expected
    assert len(links) == len(expected)
    for path in actual:
        assert getattr(resolve(path).func, "actions", None)


@pytest.mark.django_db
def test_api_index_requires_authentication(client):
    assert client.get("/api/v1/").status_code in {401, 403}


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/projects/",
        "/api/v1/services/",
        "/api/v1/compliance/",
        "/api/v1/compliance/programs/",
        "/api/v1/governance/risks/",
        "/api/v1/publications/",
        "/api/v1/imports/",
        "/api/v1/architecture-elements/",
        "/api/v1/planning-solution-assessments/",
        "/api/v1/pool-policies/",
        "/api/v1/releases/",
        "/api/v1/integrations/",
        "/api/v1/integrations/connections/",
        "/api/v1/settings/integrations/connections/",
        "/api/v1/management/risk-policies/",
        "/api/v1/management/versions/",
        "/api/v1/management/supplier-evaluations/",
        "/api/v1/management/acquisition-catalogs/",
        "/api/v1/management/compliance/audit-diligences/",
        "/api/v1/portfolio/contract-obligations/",
        "/api/v1/portfolio/project-programs/",
        "/manage/acquisition-catalogs/",
    ],
)
def test_old_api_paths_are_unregistered(path):
    with pytest.raises(Resolver404):
        resolve(path)


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
def test_old_api_endpoints_do_not_redirect_or_accept_writes(client, user_factory, method):
    client.force_login(user_factory())
    assert getattr(client, method)("/api/v1/services/").status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path,body",
    [
        ("operation/publications/prepare/", "[]"),
        ("operation/publications/prepare/", "null"),
        ("management/planning/needs/6f1c2b9e-1d3a-4c55-9a77-0d2b8e4f5a10/triage/", '"x"'),
        ("management/planning/revisions/6f1c2b9e-1d3a-4c55-9a77-0d2b8e4f5a10/withdraw-artifact/", "[]"),
        ("management/grc-reports/6f1c2b9e-1d3a-4c55-9a77-0d2b8e4f5a10/submit/", "[]"),
        ("tasks/", "[]"),
    ],
)
def test_non_object_json_body_is_a_400(client, user_factory, path, body):
    client.force_login(user_factory(role=None))
    response = client.post(f"/api/v1/{path}", body, content_type="application/json")
    assert response.status_code == 400
