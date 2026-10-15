import pytest
from django.urls import reverse

from core.models import AccessRole, Capability, ModuleConfiguration, RoleAssignment
from governance.catalog_versions import TARGETS, item_url
from governance.models import (
    Application,
    ConfigurationItem,
    GuidingDocument,
    GuidingDocumentRevision,
    Product,
    Service,
)
from governance.release_models import DeploymentState, DeploymentTarget, ItemVersion, TechnicalDocument
from governance.services.releases import create_version
from tests.support.client import without_analysis, without_analysis_html

pytestmark = pytest.mark.django_db


@pytest.fixture
def actor(user_factory, unit):
    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="CATALOG_VERSIONS", name="Catalog versions")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    return actor


# Process versions come only from approved TO BE models (test_process_release.py), not this form.
@pytest.fixture(params=[field for field in TARGETS if field != "process"])
def catalog_item(request, actor, unit):
    field = request.param
    models = {
        "product": Product,
        "service": Service,
        "application": Application,
        "configuration_item": ConfigurationItem,
        "technical_document": TechnicalDocument,
        "guiding_document": GuidingDocument,
    }
    values = {"unit": unit, "owner": actor}
    if field == "guiding_document":
        values.update(code="GUIDE", kind="POLICY")
    elif field == "technical_document":
        values.update(code="TECH", title="Technical manual", description="Manual")
    else:
        values.update(name="Catalog item", description="Description")
        if field == "product":
            values.update(purpose="Purpose", expected_results="Results")
        if field == "service":
            values.update(service_type="BUSINESS")
    return field, models[field].objects.create(**values)


def make_revision(actor, item, semver="1.0.0"):
    from compliance.models import SCFCatalogRelease

    catalog, _ = SCFCatalogRelease.objects.get_or_create(
        version="catalog-versions",
        defaults={"source_hash": "a" * 64, "source_name": "fixture.csv", "imported_by": actor},
    )
    revision = GuidingDocumentRevision.objects.create(
        catalog_release=catalog,
        document=item,
        revision=item.revisions.count() + 1,
        semver=semver,
        title="Guidance",
        summary="Summary",
        issuer="Issuer",
        reference="REF",
        source_kind="LINK",
        url="https://example.org/policy",
        created_by=actor,
    )

    revision.state = "REVIEW"
    revision.save()
    item.revisions.filter(state="APPROVED").update(state="SUPERSEDED")
    revision.state = "APPROVED"
    revision.save()
    return revision


def make_version(actor, item, label="1.0.0"):
    if isinstance(item, GuidingDocument):
        return create_version(
            actor=actor, target=item, label=label, guiding_revision=make_revision(actor, item, label)
        )
    return create_version(actor=actor, target=item, label=label)


def test_item_tabs_and_version_context(client, actor, catalog_item):
    field, item = catalog_item
    client.force_login(actor)
    url = item_url(field, item)
    overview = client.get(url)
    assert overview.status_code == 200
    assert overview.context["catalog_tab"] == "overview"
    assert overview.context["catalog_can_read"]
    empty = client.get(url, {"tab": "versions"})
    assert empty.status_code == 200
    assert empty.context["version_page"].paginator.count == 0
    version = make_version(actor, item)
    listing = client.get(url, {"tab": "versions"})
    assert list(listing.context["version_page"]) == [version]
    detail = client.get(reverse("management:release-record", args=["versions", version.pk]))
    assert detail.status_code == 200
    assert detail.context["catalog_item"] == item
    assert detail.context["catalog_tab"] == "versions"
    assert detail.context["management_navigation"]["breadcrumbs"][-1]["url"] == url + "?tab=versions"
    for form_url in [
        listing.context["catalog_create_url"],
        reverse("management:release-version-edit", args=[version.pk]),
    ]:
        response = client.get(form_url)
        assert response.status_code == 200
        assert response.context["form"].fields["target"].disabled
        assert response.context["cancel_url"] == url + "?tab=versions"
    legacy = client.get(
        reverse("management:release-workspace", args=["versions"]), {"target": version.target_key, "page": 2}
    )
    assert legacy.status_code == 302
    assert without_analysis(legacy.url) == url + "?page=2&tab=versions"


def test_item_creation_edit_and_tampering(client, actor, catalog_item):
    field, item = catalog_item
    client.force_login(actor)
    origin = make_version(actor, item)
    url = reverse("management:release-version-create") + f"?target={field}:{item.pk}"
    data = {"label": "2.0.0", "notes": "Notes", "url": ""}
    if field == "guiding_document":
        data["guiding_revision"] = str(make_revision(actor, item, "2.0.0").pk)
    else:
        data.update(
            {f"content_{key}": value if value is not None else "" for key, value in origin.content.items()}
        )
    response = client.post(url, {**data, "target": "product:00000000-0000-0000-0000-000000000000"})
    assert response.status_code == 404
    response = client.post(url, data)
    assert response.status_code == 302, getattr(response, "context", None) and response.context["form"].errors
    version = ItemVersion.objects.get(label="2.0.0", **{field: item})
    assert without_analysis(response.url) == reverse(
        "management:release-record", args=["versions", version.pk]
    )
    data["notes"] = "Edited notes"
    response = client.post(reverse("management:release-version-edit", args=[version.pk]), data)
    assert response.status_code == 302
    version.refresh_from_db()
    assert version.notes == "Edited notes"


def test_item_pagination_and_availability(client, actor, catalog_item, unit):
    field, item = catalog_item
    client.force_login(actor)
    first = make_version(actor, item)
    for number in range(30):
        make_version(actor, item, label=f"0.1.0-alpha.{number + 1}")
    url = item_url(field, item)
    response = client.get(url, {"tab": "versions", "page": 2, "q": "retained"})
    assert [row.label for row in response.context["version_page"]] == ["0.1.0-alpha.1"]
    first_page = client.get(url, {"tab": "versions"})
    assert [row.label for row in first_page.context["version_page"]][:3] == [
        "1.0.0",
        "0.1.0-alpha.30",
        "0.1.0-alpha.29",
    ]
    # The shared pager keeps the tab and the search on its links.
    assert "tab=versions&amp;page=1&amp;q=retained" in response.content.decode()
    for environment, audience in [("TEST", "Pilot"), ("PRODUCTION", "Public")]:
        destination = DeploymentTarget.objects.create(unit=unit, environment=environment, audience=audience)
        DeploymentState.objects.create(
            target_environment=destination, installed=first, available=first, **{field: item}
        )
    overview = client.get(url)
    assert len(overview.context["catalog_deployments"]) == 2
    assert all(row.available_id == first.pk for row in overview.context["catalog_deployments"])


def test_item_permissions_and_disabled_modules(client, actor, catalog_item):
    field, item = catalog_item
    client.force_login(actor)
    version = make_version(actor, item)
    url = item_url(field, item)
    role = AccessRole.objects.get(pk="CATALOG_VERSIONS")
    # Derive the capability prefix from the service contract.
    from governance.services.releases import VERSION_CAP

    prefix = VERSION_CAP.rsplit(".", 1)[0]
    role.capabilities.remove(*Capability.objects.filter(code__in=[prefix + ".create", prefix + ".update"]))
    response = client.get(url, {"tab": "versions"})
    assert response.status_code == 200
    assert not response.context["catalog_create_url"]
    assert client.get(reverse("management:release-version-edit", args=[version.pk])).status_code == 403
    role.capabilities.remove(*Capability.objects.filter(code__startswith=prefix + "."))
    assert client.get(url, {"tab": "versions"}).status_code == 403
    assert client.get(url).status_code == 200
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["releases"]})
    assert client.get(url, {"tab": "versions"}).status_code == 403
    if field != "technical_document":
        assert client.get(url).status_code == 200


def test_global_index_is_read_only_and_invalid_targets_fail(client, actor, catalog_item):
    field, item = catalog_item
    client.force_login(actor)
    version = make_version(actor, item)
    url = reverse("management:release-workspace", args=["versions"])
    response = client.get(url)
    assert response.status_code == 200
    assert not response.context["can_create"]
    assert response.context["rows"][0]["version_label"] == version.label
    for target in ["unknown:bad", field + ":bad", field + ":00000000-0000-0000-0000-000000000000"]:
        assert client.get(url, {"target": target}).status_code == 404
        assert client.get(reverse("management:release-version-create"), {"target": target}).status_code == 404


def test_foreign_scope_and_item_module_are_enforced(client, actor, catalog_item, other_unit, user_factory):
    from core.module_access import html_requirements

    field, item = catalog_item
    version = make_version(actor, item)
    url = item_url(field, item)
    outsider = user_factory(role=None)
    RoleAssignment.objects.create(
        user=outsider, role=AccessRole.objects.get(pk="CATALOG_VERSIONS"), unit=other_unit
    )
    client.force_login(outsider)
    assert client.get(url, {"tab": "versions"}).status_code == 404
    assert client.get(reverse("management:release-record", args=["versions", version.pk])).status_code == 404
    assert (
        client.get(reverse("management:release-version-create"), {"target": version.target_key}).status_code
        == 404
    )
    client.force_login(actor)
    route = TARGETS[field][0].split(":")[1]
    modules = html_requirements("management", route)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": list(modules)})
    assert client.get(reverse("management:release-record", args=["versions", version.pk])).status_code == 403


def test_version_navigation_rejects_mismatched_or_malformed_context(client, actor, catalog_item):
    field, item = catalog_item
    version = make_version(actor, item)
    client.force_login(actor)
    detail = reverse("management:release-record", args=["versions", version.pk])
    create = reverse("management:release-version-create")
    assert client.get(detail, {"target": "invalid"}).status_code == 404
    assert client.get(detail, {"other": "invalid"}).status_code == 404
    assert client.get(create, {"origin": "invalid"}).status_code == 404
    assert client.get(create, {"origin": version.pk, "target": "invalid"}).status_code == 404


def test_hidden_release_and_deployment_records_are_not_exposed(client, actor, catalog_item, unit):
    from governance.release_models import Release, ReleaseItem
    from governance.services.releases import EXECUTE_CAP, RELEASE_CAP

    field, item = catalog_item
    version = make_version(actor, item)
    release = Release.objects.create(
        code="HIDDEN",
        title="Hidden release",
        unit=unit,
        owner=actor,
        justification="Reason",
        acceptance_criteria="Checks",
        communication="Notify",
        deployment_plan="Deploy",
        rollback_plan="Restore",
    )
    ReleaseItem.objects.create(release=release, version=version)
    destination = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Hidden audience")
    DeploymentState.objects.create(target_environment=destination, installed=version, **{field: item})
    role = AccessRole.objects.get(pk="CATALOG_VERSIONS")
    for capability in [EXECUTE_CAP, RELEASE_CAP]:
        role.capabilities.remove(
            *Capability.objects.filter(code__startswith=capability.rsplit(".", 1)[0] + ".")
        )
    client.force_login(actor)
    response = client.get(reverse("management:release-record", args=["versions", version.pk]))
    assert response.status_code == 200
    assert "Hidden release" not in without_analysis_html(response.content.decode())
    overview = client.get(item_url(field, item))
    assert not list(overview.context["catalog_deployments"])
    assert "Hidden audience" not in without_analysis_html(overview.content.decode())


@pytest.mark.parametrize(
    "label",
    ["", "1", "1.0", "v1.0.0", "01.0.0", "1.0.0-alpha", "1.0.0-rc.0", "1.0.0+build", " 1.0.0", "1.0.0\n"],
)
def test_api_rejects_noncanonical_versions(client, actor, label, unit):
    product = Product.objects.create(
        name="Strict SemVer",
        description="Description",
        purpose="Purpose",
        expected_results="Results",
        owner=actor,
        unit=unit,
    )
    client.force_login(actor)
    response = client.post(
        "/api/v1/management/releases/versions/",
        {"product": str(product.pk), "label": label},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert not ItemVersion.objects.filter(product=product).exists()


def test_same_version_is_allowed_for_different_items_and_retired_stays_reserved(actor, unit):
    from django.core.exceptions import ValidationError
    from django.db import IntegrityError, transaction

    left = Product.objects.create(
        name="Left",
        description="Description",
        purpose="Purpose",
        expected_results="Results",
        owner=actor,
        unit=unit,
    )
    right = Product.objects.create(
        name="Right",
        description="Description",
        purpose="Purpose",
        expected_results="Results",
        owner=actor,
        unit=unit,
    )
    first = create_version(actor=actor, target=left, label="1.0.0")
    other = create_version(actor=actor, target=right, label="1.0.0")
    assert other.pk != first.pk
    first.state = ItemVersion.State.RETIRED
    first.save()
    with pytest.raises(ValidationError):
        create_version(actor=actor, target=left, label="1.0.0")
    with pytest.raises(IntegrityError), transaction.atomic():
        ItemVersion.objects.bulk_create([ItemVersion(product=right, unit=unit, label="1.0.0")])
    with pytest.raises(IntegrityError), transaction.atomic():
        ItemVersion.objects.bulk_create([ItemVersion(product=right, unit=unit, label="1.0")])


def test_service_api_list_version_summary_matches_detail_with_flat_queries(client, actor, unit):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    destination = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Audience")
    client.force_login(actor)
    client.get("/api/v1/portfolio/services/")
    counts = []
    for total in (2, 5):
        for index in range(total - Service.objects.count()):
            service = Service.objects.create(
                name=f"Versioned {total}-{index}",
                description="Description",
                service_type="BUSINESS",
                unit=unit,
                owner=actor,
            )
            version = make_version(actor, service)
            DeploymentState.objects.create(target_environment=destination, installed=version, service=service)
        with CaptureQueriesContext(connection) as queries:
            rows = client.get("/api/v1/portfolio/services/").json()["results"]
        counts.append(len(queries))
    assert counts[0] == counts[1]
    assert len(rows) == 5
    for row in rows:
        detail = client.get(f"/api/v1/portfolio/services/{row['id']}/").json()
        assert row["version_summary"] == detail["version_summary"]
        assert len(row["version_summary"]["versions"]) == len(row["version_summary"]["deployments"]) == 1


def test_shared_pager_links_first_and_last_pages(rf, actor):
    from django.core.paginator import Paginator
    from django.template.loader import render_to_string

    request = rf.get("/manage/list/", {"q": "x", "page": 2})
    request.user = actor
    page = Paginator(range(90), 30).get_page(2)
    html = render_to_string("management/_pagination.html", {"page": page, "request": request})
    assert 'href="?q=x&amp;page=1"' in html
    assert 'href="?q=x&amp;page=3"' in html
    first = render_to_string(
        "management/_pagination.html", {"page": Paginator(range(90), 30).get_page(1), "request": request}
    )
    assert 'href="?q=x&amp;page=1"' not in first
