from urllib.parse import urlsplit

import pytest
from django.urls import Resolver404, URLResolver, get_resolver, resolve, reverse


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("guidingdocument-list", "/api/v1/governance/guiding-documents/"),
        ("governancebody-list", "/api/v1/governance/organization/bodies/"),
        ("governancerisk-list", "/api/v1/management/risks/"),
        ("service-management-benefits-list", "/api/v1/management/service-management/benefits/"),
        ("compliance-program-list", "/api/v1/management/compliance/programs/"),
        ("project-list", "/api/v1/portfolio/projects/"),
        ("service-list", "/api/v1/portfolio/services/"),
        ("publication-list", "/api/v1/operation/publications/"),
        ("importbatch-list", "/api/v1/operation/imports/"),
        ("integrations:glpiconnection-list", "/api/v1/settings/integrations/connections/"),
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
        }, path
        assert path.endswith("/"), path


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
