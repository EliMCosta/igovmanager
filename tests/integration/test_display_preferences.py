import pytest
from django.urls import reverse

from core.models import Role, UserIdentity


@pytest.mark.django_db
def test_theme_and_density_are_saved_on_the_profile_and_rendered_before_paint(client, user_factory):
    user = user_factory()
    client.force_login(user)
    save = reverse("set-display-preferences")
    html = client.get(reverse("management:task-list")).content.decode().split("<html", 1)[1].split(">", 1)[0]
    assert html == f' lang="en" data-preferences-url="{save}"'

    assert client.post(save, {"theme": "dark"}).status_code == 204
    assert client.post(save, {"density": "compact"}).status_code == 204
    assert UserIdentity.objects.filter(user=user, theme="dark", density="compact").exists()
    html = client.get(reverse("management:task-list")).content.decode().split("<html", 1)[1].split(">", 1)[0]
    assert html.endswith(' data-theme-choice="dark" data-density="compact"')

    for payload in ({}, {"theme": "sepia"}, {"density": "dark"}):
        assert client.post(save, payload).status_code == 400
    client.logout()
    assert client.post(save, {"theme": "light"}).status_code == 302
    assert UserIdentity.objects.get(user=user).theme == "dark"


@pytest.mark.django_db
def test_task_and_project_views_are_remembered_for_the_session(client, user_factory):
    client.force_login(user_factory(role=Role.PROJECT_MANAGER))
    tasks = reverse("management:task-list")
    assert client.get(tasks, {"view": "kanban"}).context["board_view"] is True
    assert client.get(tasks).context["board_view"] is True
    assert client.get(tasks, {"view": "list"}).context["board_view"] is False
    assert client.get(tasks).context["board_view"] is False

    projects = reverse("management:project-list")
    assert client.get(projects, {"view": "gantt"}).context["selected_view"] == "gantt"
    assert client.get(projects).context["selected_view"] == "gantt"
    assert client.get(projects, {"view": "list"}).context["selected_view"] == "list"
    assert client.get(projects).context["selected_view"] == "list"
