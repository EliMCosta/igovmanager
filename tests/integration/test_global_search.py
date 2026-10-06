import pytest
from django.urls import reverse

from core.models import Role
from tests.support.work import grant_work_management
from work.services import create_task

pytestmark = pytest.mark.django_db


def test_search_returns_only_records_the_user_can_open(client, unit, other_unit, user_factory):
    mine = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(mine, unit=unit)
    other = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    grant_work_management(other, unit=other_unit)
    visible = create_task(actor=mine, title="Renew firewall licence", unit=unit, assignee=mine)
    create_task(actor=other, title="Renew firewall elsewhere", unit=other_unit, assignee=other)

    client.force_login(mine)
    url = reverse("management:global-search")
    results = client.get(url, {"q": "firewall"}).json()["results"]
    urls = [row["url"] for row in results]
    assert reverse("management:task-detail", args=[visible.pk]) in urls
    assert all("elsewhere" not in row["label"] for row in results)
    assert client.get(url, {"q": "fi"}).json()["results"] == []
    assert client.get(url, {"q": "x" * 101}).json()["results"] == []


def test_search_ranks_mirror_tasks_after_their_source_record(client, unit, user_factory):
    from datetime import date

    from work.models import Task
    from work.services import create_project

    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(user, unit=unit)
    project = create_project(
        actor=user,
        manager=user,
        unit=unit,
        code="FW-1",
        title="Firewall refresh",
        description="Refresh",
        planned_start=date(2026, 1, 5),
        planned_end=date(2026, 3, 31),
    )
    mirror = create_task(actor=user, title="Firewall refresh follow-up", unit=unit, assignee=user)
    Task.objects.filter(pk=mirror.pk).update(source_type="project", source_object_id=str(project.pk))

    client.force_login(user)
    results = client.get(reverse("management:global-search"), {"q": "firewall"}).json()["results"]
    urls = [row["url"] for row in results]
    assert urls.index(reverse("management:project-detail", args=[project.pk])) < urls.index(
        reverse("management:task-detail", args=[mirror.pk])
    )


def test_search_requires_sign_in(client):
    response = client.get(reverse("management:global-search"), {"q": "firewall"})
    assert response.status_code in {302, 401, 403}


def test_palette_knows_the_search_endpoint(client, user_factory):
    client.force_login(user_factory(role=Role.VIEWER))
    page = client.get(reverse("management:task-list")).content.decode()
    assert f'data-search-url="{reverse("management:global-search")}"' in page
