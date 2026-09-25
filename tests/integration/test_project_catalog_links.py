from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.urls import reverse
from django.utils import timezone

from core.models import ModuleConfiguration
from governance.release_models import Release, ReleaseItem
from tests.support.releases import release_actor as release_actor
from tests.support.releases import release_reviewer as release_reviewer
from tests.support.releases import release_setup as release_setup
from work.catalog_links import configuration_links
from work.forms import ProjectForm
from work.release_models import ProjectReleaseLink, ReleaseDelivery
from work.release_services import project_release_rows
from work.services import create_project, create_task, update_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def catalog_project(release_setup):  # noqa: F811
    s = release_setup
    project = create_project(
        actor=s["actor"],
        code="CATALOG",
        title="Catalog project",
        description="Integration",
        unit=s["target"].unit,
        manager=s["actor"],
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=30),
    )
    return s, project


def selection(s, releases=True):
    return [{"version": str(s["new"].pk), "releases": [str(s["release"].pk)] if releases else []}]


def save_links(s, project, links=None, **kwargs):
    return update_project(
        actor=s["actor"], project=project, version_links=selection(s) if links is None else links, **kwargs
    )


def test_progressive_links_and_explicit_release_summary(catalog_project):
    s, project = catalog_project
    project.products.add(s["new"].product)
    assert configuration_links(project, s["actor"]) == []
    save_links(s, project, selection(s, False))
    assert project_release_rows(s["actor"], {project.pk}) == []
    save_links(s, project)
    save_links(s, project)
    assert project.version_links.count() == 1
    assert ProjectReleaseLink.objects.filter(contribution__project=project).count() == 1
    assert configuration_links(project, s["actor"]) == selection(s)
    assert [row["id"] for row in project_release_rows(s["actor"], {project.pk})] == [str(s["stage"].pk)]
    assert project.products.filter(pk=s["new"].product_id).exists()
    event = project.activities.filter(event_type="UPDATED").latest("created_at")
    assert event.metadata["after"]["version_links"] == selection(s)
    save_links(s, project, selection(s, False))
    assert project_release_rows(s["actor"], {project.pk}) == []
    save_links(s, project, [], products=[])
    assert not project.version_links.exists() and not project.products.exists()


def test_future_releases_are_not_automatically_linked(catalog_project, client):
    s, project = catalog_project
    save_links(s, project)
    original = s["release"]
    release = Release.objects.create(
        **{
            field.name: ("FUTURE" if field.name == "code" else getattr(original, field.name))
            for field in Release._meta.fields
            if field.name not in {"id", "created_at", "updated_at"}
        }
    )
    ReleaseItem.objects.create(release=release, version=s["new"])
    assert configuration_links(project, s["actor"]) == selection(s)
    client.force_login(s["actor"])
    page = client.get(reverse("management:release-list"), {"project": str(project.pk)})
    assert page.status_code == 200
    assert "FUTURE" not in page.content.decode()


def test_multiple_versions_and_releases(catalog_project):
    s, project = catalog_project
    links = selection(s) + [{"version": str(s["old"].pk), "releases": []}]
    save_links(s, project, links)
    assert project.version_links.count() == 2
    original = s["release"]
    release = Release.objects.create(
        **{
            field.name: ("SECOND" if field.name == "code" else getattr(original, field.name))
            for field in Release._meta.fields
            if field.name not in {"id", "created_at", "updated_at"}
        }
    )
    ReleaseItem.objects.create(release=release, version=s["new"])
    links[0]["releases"].append(str(release.pk))
    save_links(s, project, links)
    assert ProjectReleaseLink.objects.filter(contribution__project=project).count() == 2


def test_link_model_revalidates_stale_release_item(catalog_project):
    s, project = catalog_project
    save_links(s, project, selection(s, False))
    stale_item = ReleaseItem.objects.get(release=s["release"], version=s["new"])
    current_item = ReleaseItem.objects.get(pk=stale_item.pk)
    current_item.version = s["old"]
    current_item.save()
    with pytest.raises(ValidationError):
        ProjectReleaseLink.objects.create(contribution=project.version_links.get(), item=stale_item)


@pytest.mark.parametrize("bad", ["mismatch", "missing", "duplicate", "malformed"])
def test_invalid_link_rolls_back_project_settings(catalog_project, bad):
    s, project = catalog_project
    links = selection(s)
    if bad == "mismatch":
        links[0]["version"] = str(s["old"].pk)
    elif bad == "missing":
        links[0]["releases"] = ["00000000-0000-0000-0000-000000000001"]
    elif bad == "duplicate":
        links *= 2
    else:
        links = {"version": "invalid"}
    with pytest.raises(ValidationError):
        save_links(s, project, links, title="Should roll back")
    project.refresh_from_db()
    assert project.title == "Catalog project" and not project.version_links.exists()


def test_parent_removal_and_release_item_mutation_are_protected(catalog_project):
    s, project = catalog_project
    save_links(s, project)
    with pytest.raises(ValidationError):
        update_project(actor=s["actor"], project=project, products=[])
    with pytest.raises(ValidationError), transaction.atomic():
        project.products.clear()
    with pytest.raises(ValidationError), transaction.atomic():
        project.products.remove(s["new"].product)
    with pytest.raises(ValidationError), transaction.atomic():
        s["new"].product.projects.clear()
    item = ReleaseItem.objects.get(release=s["release"], version=s["new"])
    item.version = s["old"]
    with pytest.raises(ValidationError):
        item.save()
    with pytest.raises(ProtectedError):
        item.delete()
    assert project.products.exists()


def test_project_release_filter_requires_project_detail_access(catalog_project, client):
    s, project = catalog_project
    save_links(s, project)
    client.force_login(s["reviewer"])
    url = reverse("management:release-list")
    assert client.get(url, {"project": str(project.pk)}).status_code == 404
    assert client.get(url, {"project": "invalid"}).status_code == 404


def test_delivery_creates_explicit_link_and_protects_removal(catalog_project):
    s, project = catalog_project
    save_links(s, project, selection(s, False))
    contribution = project.version_links.get()
    task = create_task(
        actor=s["actor"],
        project=project,
        assignee=s["actor"],
        title="Delivery",
        description="Milestone",
        structure_type="PACKAGE",
    )
    delivery = ReleaseDelivery.objects.create(contribution=contribution, task=task, stage=s["stage"])
    assert configuration_links(project, s["actor"]) == selection(s)
    with pytest.raises(ValidationError):
        save_links(s, project, selection(s, False))
    with pytest.raises(ValidationError):
        save_links(s, project, [])
    delivery.refresh_from_db()
    assert delivery.stage_id == s["stage"].pk


def test_project_editor_only_needs_read_access_to_versions_and_releases(catalog_project):
    from core.models import AccessRole

    s, project = catalog_project
    role = AccessRole.objects.get(pk="RELEASE_TEST")
    role.capabilities.remove(
        *role.capabilities.filter(code__startswith="portfolio.versions.").exclude(
            code="portfolio.versions.read"
        )
    )
    role.capabilities.remove(
        *role.capabilities.filter(code__startswith="governance.releases.").exclude(
            code="governance.releases.read"
        )
    )
    save_links(s, project)
    assert configuration_links(project, s["actor"]) == selection(s)
    with pytest.raises(PermissionDenied):
        update_project(actor=s["reviewer"], project=project, version_links=[])


def test_empty_links_preserve_create_only_project_permission(catalog_project):
    from core.models import AccessRole
    from work.permissions import can_manage_project

    s, original = catalog_project
    role = AccessRole.objects.get(pk="RELEASE_TEST")
    role.capabilities.remove(*role.capabilities.filter(code="portfolio.projects.update"))
    project = create_project(
        actor=s["actor"],
        code="CREATE-ONLY",
        title="Created",
        description="No versions yet",
        unit=original.unit,
        manager=s["actor"],
        planned_start=original.planned_start,
        planned_end=original.planned_end,
        version_links=[],
    )
    assert not can_manage_project(s["actor"], project)
    assert not project.version_links.exists()


def test_disabled_module_preserves_links_and_hides_choices(catalog_project, client):
    s, project = catalog_project
    save_links(s, project)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["releases"]})
    assert configuration_links(project, s["actor"]) == []
    assert all(
        not item["versions"]
        for item in ProjectForm(instance=project, actor=s["actor"]).fields["version_links"].widget.items
    )
    save_links(s, project, [], title="Unrelated setting")
    assert project.version_links.count() == 1 and ProjectReleaseLink.objects.count() == 1
    with pytest.raises(ValidationError):
        save_links(s, project)
    client.force_login(s["actor"])
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/").json()["version_links"] == []


def test_restricted_release_is_preserved_without_exposure(catalog_project, other_unit, client):
    s, project = catalog_project
    save_links(s, project)
    original = s["release"]
    hidden = Release.objects.create(
        **{
            field.name: (
                other_unit
                if field.name == "unit"
                else "SECRET-RELEASE"
                if field.name == "code"
                else getattr(original, field.name)
            )
            for field in Release._meta.fields
            if field.name not in {"id", "created_at", "updated_at"}
        }
    )
    item = ReleaseItem.objects.create(release=hidden, version=s["new"])
    ProjectReleaseLink.objects.create(contribution=project.version_links.get(), item=item)
    save_links(s, project, selection(s, False))
    assert ProjectReleaseLink.objects.filter(item=item).exists()
    assert configuration_links(project, s["actor"]) == selection(s, False)
    with pytest.raises(ValidationError):
        save_links(s, project, [{"version": str(s["new"].pk), "releases": [str(hidden.pk)]}])
    client.force_login(s["actor"])
    for url in (
        reverse("management:project-edit", args=[project.pk]),
        f"/api/v1/portfolio/projects/{project.pk}/",
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert str(hidden.pk) not in response.content.decode()
        assert hidden.code not in response.content.decode()


def test_api_partial_update_and_overview(catalog_project, client):
    s, project = catalog_project
    client.force_login(s["actor"])
    url = f"/api/v1/portfolio/projects/{project.pk}/"
    response = client.patch(url, {"version_links": selection(s)}, content_type="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["version_links"] == selection(s)
    assert response.json()["release_summary"][0]["id"] == str(s["stage"].pk)
    assert client.patch(url, {"title": "Unrelated"}, content_type="application/json").status_code == 200
    assert configuration_links(project, s["actor"]) == selection(s)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.status_code == 200
    body = response.content.decode()
    assert reverse("management:release-detail", args=[s["release"].pk]) in body
    assert "?project=" not in body.split("data-project-tabs", 1)[1].split("</nav>", 1)[0]


def test_settings_atomic_validation_and_no_javascript_submission(catalog_project, client):
    s, project = catalog_project
    client.force_login(s["actor"])
    url = reverse("management:project-edit", args=[project.pk])
    values = {
        "title": "Saved settings",
        "description": project.description,
        "manager": s["actor"].pk,
        "manager_role": "PROJECT_MANAGER",
        "approach": "TRADITIONAL",
        "priority": "NORMAL",
        "planned_start": project.planned_start.isoformat(),
        "planned_end": project.planned_end.isoformat(),
        "version_links_present": "1",
        "version_links_versions": [str(s["old"].pk)],
        "version_links_releases_" + str(s["old"].pk): [str(s["release"].pk)],
    }
    response = client.post(url, values)
    assert response.status_code == 200
    assert response.context["form"].errors.get("version_links")
    project.refresh_from_db()
    assert project.title == "Catalog project"
    values["version_links_versions"] = [str(s["new"].pk)]
    values["version_links_releases_" + str(s["new"].pk)] = [str(s["release"].pk)]
    response = client.post(url, values)
    assert response.status_code == 302, (
        response.context["form"].errors if response.context else response.content
    )
    assert configuration_links(project, s["actor"]) == selection(s)


@pytest.mark.parametrize("item_only", [False, True])
def test_unified_settings_derive_and_remove_item_links(catalog_project, client, item_only):
    s, project = catalog_project
    client.force_login(s["actor"])
    url = reverse("management:project-edit", args=[project.pk])
    response = client.get(url)
    form = response.context["form"]
    assert "products" not in form.fields and "services" not in form.fields
    values = {
        "title": project.title,
        "description": project.description,
        "manager": s["actor"].pk,
        "manager_role": "PROJECT_MANAGER",
        "approach": "TRADITIONAL",
        "priority": "NORMAL",
        "planned_start": project.planned_start.isoformat(),
        "planned_end": project.planned_end.isoformat(),
        "version_links_present": "1",
    }
    key = "version_links_products" if item_only else "version_links_versions"
    values[key] = [str(s["new"].product_id if item_only else s["new"].pk)]
    response = client.post(url, values)
    assert response.status_code == 302, response.context["form"].errors
    assert project.products.filter(pk=s["new"].product_id).exists()
    assert project.version_links.exists() is not item_only
    editor = client.get(url).context["form"].fields["version_links"].widget
    item = next(item for item in editor.items if item["id"] == str(s["new"].product_id))
    assert item["item_only"] is item_only
    values.pop(key)
    assert client.post(url, values).status_code == 302
    assert not project.products.exists()
    assert not project.version_links.exists()


def test_omitted_editor_preserves_portfolio_memberships(catalog_project, client):
    s, project = catalog_project
    save_links(s, project)
    from django.http import QueryDict

    form = ProjectForm(data=QueryDict(""), instance=project, actor=s["actor"])
    form.is_valid()
    assert "products" not in form.cleaned_data
    assert "services" not in form.cleaned_data
    assert "version_links" not in form.cleaned_data


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change_item", [False, True])
def test_concurrent_linking_and_release_item_change(catalog_project, change_item):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL transaction locks")
    s, project = catalog_project
    barrier = Barrier(2)

    def write(change):
        close_old_connections()
        try:
            barrier.wait(timeout=15)
            if change:
                item = ReleaseItem.objects.get(release=s["release"], version=s["new"])
                item.version = s["old"]
                item.save()
            else:
                save_links(s, project)
            return "saved"
        except ValidationError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(write, False), executor.submit(write, change_item)]
        results = [future.result(timeout=30) for future in futures]
    if change_item:
        assert sorted(results) == ["rejected", "saved"]
    else:
        assert results == ["saved", "saved"]
        assert project.version_links.count() == 1
        assert ProjectReleaseLink.objects.filter(contribution__project=project).count() == 1
    for link in ProjectReleaseLink.objects.select_related("contribution", "item"):
        assert link.contribution.version_id == link.item.version_id


@pytest.mark.parametrize("channel", ["html", "api"])
@pytest.mark.parametrize("with_links", [False, True])
def test_current_manager_can_transfer_project_with_catalog_links(
    catalog_project, client, channel, with_links
):
    s, project = catalog_project
    project.manager = s["reviewer"]
    project.save()
    client.force_login(s["reviewer"])
    links = selection(s) if with_links else []
    if channel == "api":
        response = client.patch(
            f"/api/v1/portfolio/projects/{project.pk}/",
            {"manager": s["actor"].pk, "version_links": links},
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
    else:
        values = {
            "title": project.title,
            "description": project.description,
            "manager": s["actor"].pk,
            "manager_role": "PROJECT_MANAGER",
            "approach": "TRADITIONAL",
            "priority": "NORMAL",
            "planned_start": project.planned_start.isoformat(),
            "planned_end": project.planned_end.isoformat(),
            "version_links_present": "1",
        }
        if with_links:
            values.update(
                {
                    "products": [str(s["new"].product_id)],
                    "version_links_versions": [str(s["new"].pk)],
                    "version_links_releases_" + str(s["new"].pk): [str(s["release"].pk)],
                }
            )
        response = client.post(reverse("management:project-edit", args=[project.pk]), values)
        assert response.status_code == 302, response.content
    project.refresh_from_db()
    assert project.manager_id == s["actor"].pk
    assert configuration_links(project, s["actor"]) == links
    # The transfer must not authorize subsequent edits by the former manager.
    with pytest.raises(PermissionDenied):
        update_project(actor=s["reviewer"], project=project, title="Unauthorized", version_links=[])


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_delivery_acceptance_and_project_update_use_consistent_locks(catalog_project):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    from governance.services.releases import accept_delivery

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL transaction locks")
    s, project = catalog_project
    save_links(s, project)
    task = create_task(
        actor=s["actor"],
        project=project,
        assignee=s["actor"],
        title="Completed delivery",
        description="Acceptance evidence",
        structure_type="PACKAGE",
    )
    task.status = "DONE"
    task.save()
    delivery = ReleaseDelivery.objects.create(
        contribution=project.version_links.get(), task=task, stage=s["stage"]
    )
    barrier = Barrier(2)

    def write(accept):
        close_old_connections()
        checked = False

        def check_lock_order(execute, sql, params, many, context):
            nonlocal checked
            if not checked and "pg_advisory_xact_lock" in sql and params == [734_821_057]:
                checked = True
                # Reject the inversion before it can deadlock the concurrent update.
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                        "AND locktype = 'advisory' AND classid = 0 AND objid = %s AND granted)",
                        [734_821_060],
                    )
                    assert not cursor.fetchone()[0], "Release lock acquired before project lock"
            return execute(sql, params, many, context)

        try:
            barrier.wait(timeout=15)
            if accept:
                with connection.execute_wrapper(check_lock_order):
                    accept_delivery(actor=s["actor"], delivery=delivery, notes="Verified")
                assert checked
            else:
                save_links(s, project, title="Updated concurrently")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(write, accept) for accept in (True, False)]
        for future in futures:
            future.result(timeout=30)
    delivery.refresh_from_db()
    project.refresh_from_db()
    assert delivery.accepted_by_id == s["actor"].pk
    assert delivery.accepted_at is not None
    assert project.title == "Updated concurrently"
    assert configuration_links(project, s["actor"]) == selection(s)
