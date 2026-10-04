from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import SavedTaskFilter, Task
from work.project_services import save_resource
from work.services import transition_task
from work.task_query import compile_query

pytestmark = pytest.mark.django_db


def titles(actor, text, project):
    condition, order, _ = compile_query(text, actor)
    return [
        task.title
        for task in Task.objects.filter(project=project, structure_type="ACTIVITY")
        .filter(condition)
        .order_by(*order, "title")
    ]


def test_queries_filter_order_and_reject_unknown_fields(project_setup, client):  # noqa: F811
    actor, project = project_setup
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "tags", "label": "Tags", "field_type": "LABELS"},
    )
    today = timezone.localdate()
    urgent = task_for(actor, project, "Urgent fix", priority="URGENT", due_date=today + timedelta(days=3))
    task_for(
        actor, project, "Later docs", due_date=today + timedelta(days=30), custom_values={"tags": "docs,ui"}
    )
    transition_task(actor=actor, task=urgent, action="start")
    assert titles(actor, "status = in_progress", project) == ["Urgent fix"]
    assert titles(actor, 'priority IN (HIGH, URGENT) OR title ~ "docs"', project) == [
        "Later docs",
        "Urgent fix",
    ]
    assert titles(actor, "type = ACTIVITY AND due < today+7", project) == ["Urgent fix"]
    assert titles(actor, "cf.tags = ui", project) == ["Later docs"]
    assert titles(actor, "type = ACTIVITY AND NOT (assignee != me) ORDER BY due DESC", project) == [
        "Later docs",
        "Urgent fix",
    ]
    assert titles(actor, "type = ACTIVITY AND cf.tags IS EMPTY", project) == ["Urgent fix"]
    for bad in ("password = x", "status =", "due < yesterday", "(status = TODO", "title = a ORDER BY nope"):
        with pytest.raises(ValidationError):
            compile_query(bad, actor)

    client.force_login(actor)
    url = reverse("management:task-list")
    response = client.get(url, {"tab": "managed", "query": "title ~ docs"})
    assert [task.title for task in response.context["page"]] == ["Later docs"]
    html = response.content.decode()
    assert "Query: <strong>title ~ docs</strong>" in html
    assert "Clear filters" in html
    assert "Invalid query" in client.get(url, {"query": "nope = 1"}).content.decode()
    client.post(reverse("management:task-filter-save"), {"name": "Docs", "query": "title ~ docs"})
    assert SavedTaskFilter.objects.get(owner=actor).query == "title ~ docs"
    api = client.get("/api/v1/tasks/", {"query": "title ~ docs"})
    assert [row["title"] for row in api.json()["results"]] == ["Later docs"]
    assert client.get("/api/v1/tasks/", {"query": "nope = 1"}).status_code == 400


@pytest.mark.parametrize(
    "query",
    [
        "due < today+99999999999",
        "due > today-99999999999",
        "due < today+9999999",
        "percent = NaN",
        "estimate IN (1, Infinity)",
        "percent = -Infinity",
        "estimate = sNaN",
        "cf.score = Infinity",
        "cf.score = NaN",
        "cf.score = 1e999999999",
    ],
)
def test_invalid_numeric_and_relative_date_queries_are_validation_errors(project_setup, client, query):  # noqa: F811
    actor, _ = project_setup
    client.force_login(actor)
    response = client.get("/api/v1/tasks/", {"query": query})
    assert response.status_code == 400
    response = client.get(reverse("management:task-list"), {"query": query})
    assert response.status_code == 200
    assert response.context["query_error"]
    client.post(reverse("management:task-filter-save"), {"name": "Invalid", "query": query})
    assert not SavedTaskFilter.objects.filter(owner=actor).exists()
