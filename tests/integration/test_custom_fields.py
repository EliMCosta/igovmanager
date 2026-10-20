import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import Task
from work.project_services import save_resource

pytestmark = pytest.mark.django_db


def define(actor, project, key, field_type, **values):
    return save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": key, "label": key.title(), "field_type": field_type, **values},
    )


def test_custom_fields_validate_and_flow_through_form_and_api(project_setup, client):  # noqa: F811
    actor, project = project_setup
    define(actor, project, "severity", "CHOICE", options="Low\nHigh", required=True)
    define(actor, project, "tags", "LABELS")
    define(actor, project, "points", "NUMBER")
    task = task_for(
        actor, project, "Tracked", custom_values={"severity": "High", "tags": "ui, api,ui", "points": "3"}
    )
    assert task.custom_values == {"severity": "High", "tags": ["api", "ui"], "points": 3}
    for values, message in (
        ({"tags": "x"}, "Severity is required"),
        ({"severity": "Medium"}, "valid option"),
        ({"severity": "Low", "other": 1}, "Unknown custom fields"),
    ):
        with pytest.raises(ValidationError, match=message):
            task_for(actor, project, "Invalid", custom_values=values)
    with pytest.raises(ValidationError, match="cannot change"):
        definition = project.task_fields.get(key="points")
        definition.field_type = "TEXT"
        definition.full_clean()

    client.force_login(actor)
    url = reverse("management:task-edit", args=[task.pk])
    form = client.get(url).context["form"]
    assert form["cf_tags"].value() == "api, ui"
    data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
    data.update({"cf_severity": "Low", "cf_points": "5"})
    data = {key: getattr(value, "pk", value) for key, value in data.items()}
    client.post(url, data)
    assert Task.objects.get(pk=task.pk).custom_values["severity"] == "Low"
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/",
        {"custom_values": {"severity": "High", "points": 8}},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["custom_values"] == {"severity": "High", "points": 8}
    assert "Severity" in client.get(reverse("management:task-detail", args=[task.pk])).content.decode()


def test_choice_options_in_use_cannot_be_removed(project_setup, client):  # noqa: F811
    from work.services import transition_task

    actor, project = project_setup
    definition = define(actor, project, "severity", "CHOICE", options="Low\nHigh\nUnused")
    task = task_for(actor, project, "Existing selection", custom_values={"severity": "High"})
    with pytest.raises(ValidationError, match="already in use"):
        save_resource(
            actor=actor,
            project=project,
            kind="fields",
            instance=definition,
            values={"options": "Low\nCritical"},
        )
    definition.refresh_from_db()
    assert definition.option_list == ["Low", "High", "Unused"]
    client.force_login(actor)
    url = reverse("management:project-resource-edit", args=[project.pk, "fields", definition.pk])
    response = client.post(
        url,
        {"key": "severity", "label": "Severity", "field_type": "CHOICE", "options": "Low", "active": "on"},
    )
    assert response.status_code == 200
    assert "options" in response.context["form"].errors
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        instance=definition,
        values={"options": "Low\nHigh\nCritical"},
    )
    transition_task(actor=actor, task=task, action="start")
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS" and task.custom_values == {"severity": "High"}
    # Deactivation preserves historic selections and does not block execution.
    save_resource(actor=actor, project=project, kind="fields", instance=definition, values={"active": False})
    transition_task(actor=actor, task=task, action="done")
    task.refresh_from_db()
    assert task.status == "DONE" and task.custom_values == {"severity": "High"}


def test_gantt_custom_fields_validate_in_preview_and_persist_on_apply(project_setup, client):  # noqa: F811
    from tests.support.gantt_editor import working

    actor, project = project_setup
    define(actor, project, "severity", "CHOICE", options="Low\nHigh", required=True)
    define(actor, project, "points", "NUMBER")
    define(actor, project, "day", "DATE")
    define(actor, project, "tags", "LABELS")
    define(actor, project, "retired", "TEXT", active=False)
    client.force_login(actor)
    prefix = f"/api/v1/portfolio/projects/{project.pk}/gantt/"
    data = client.get(prefix + "data/").json()
    fields = {field["key"]: field for field in data["custom_fields"]}
    assert fields["severity"]["required"] and fields["severity"]["options"] == ["Low", "High"]
    assert "retired" not in fields
    day = working(project)
    operation = {
        "type": "create",
        "ref": "new:custom",
        "title": "Gantt custom",
        "structure_type": "ACTIVITY",
        "start": day,
        "end": day,
        "assignee": actor.pk,
    }
    for values in ({}, {"severity": "Invalid"}):
        preview = client.post(
            prefix + "simulate/",
            {"version": data["version"], "operations": [{**operation, "custom_values": values}]},
            content_type="application/json",
        )
        assert preview.status_code == 200
        assert preview.json()["conflicts"] and preview.json()["token"] is None
        assert not Task.objects.filter(title="Gantt custom").exists()
    values = {"severity": "High", "points": "2.5", "day": day, "tags": "ui,api,ui"}
    preview = client.post(
        prefix + "simulate/",
        {"version": data["version"], "operations": [{**operation, "custom_values": values}]},
        content_type="application/json",
    ).json()
    assert not preview["conflicts"] and preview["token"]
    expected = {"severity": "High", "points": 2.5, "day": day, "tags": ["api", "ui"]}
    assert (
        next(change for change in preview["changes"] if change["id"] == "new:custom")["after"][
            "custom_values"
        ]
        == expected
    )
    result = client.post(prefix + "apply/", {"token": preview["token"]}, content_type="application/json")
    assert result.status_code == 200, result.content
    task = Task.objects.get(pk=result.json()["ids"]["new:custom"])
    assert task.custom_values == expected
    workspace = result.json()["workspace"]
    assert workspace["custom_fields"] == data["custom_fields"]
    assert next(row for row in workspace["tasks"] if row["id"] == str(task.pk))["custom_values"] == expected
    # A later draft can change the fields without changing the title.
    preview = client.post(
        prefix + "simulate/",
        {
            "version": workspace["version"],
            "operations": [
                {
                    "type": "update",
                    "ref": str(task.pk),
                    "title": task.title,
                    "custom_values": {"severity": "Low"},
                }
            ],
        },
        content_type="application/json",
    ).json()
    assert not preview["conflicts"]
    result = client.post(prefix + "apply/", {"token": preview["token"]}, content_type="application/json")
    assert result.status_code == 200, result.content
    task.refresh_from_db()
    assert task.custom_values == {"severity": "Low"}


def test_project_task_completion_requires_fields_made_required_later(project_setup):  # noqa: F811
    from work.services import transition_task

    actor, project = project_setup
    task = task_for(actor, project, "Existing task")
    define(actor, project, "risk", "TEXT", required=True)
    transition_task(actor=actor, task=task, action="start")
    task.refresh_from_db()
    with pytest.raises(ValidationError, match="Fill in the required fields before completing: Risk"):
        transition_task(actor=actor, task=task, action="done", justification="Done")


@pytest.mark.parametrize("values", [["a"], "abc", 5, True, [[1, 2]]])
def test_custom_values_of_the_wrong_type_are_rejected(project_setup, client, values):  # noqa: F811
    actor, project = project_setup
    task = task_for(actor, project, "Typed")
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/", {"custom_values": values}, content_type="application/json"
    )
    assert response.status_code == 400, response.content
    from work.custom_fields import clean_presets

    # A routine's presets, also without a template.
    with pytest.raises(ValidationError, match="Custom fields must be an object"):
        clean_presets(values, None)
