from datetime import date

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import Contract
from tests.support.contracts import contract as contract
from tests.support.contracts import supplier as supplier
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work import flows, routines
from work.custom_fields import missing_required
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.models import Task, TaskFieldDefinition, TaskTemplate
from work.project_services import save_resource
from work.services import create_task, toggle_checklist_item, transition_task, update_task
from work.task_templates import save_template

pytestmark = pytest.mark.django_db


def change_request(admin, **values):
    return save_template(
        actor=admin,
        template=TaskTemplate(
            name="Change request",
            task_description="Describe the change.",
            kind="REVIEW",
            priority="HIGH",
            checklist="Assess impact\n\nApprove",
            **values,
        ),
        fields=[
            TaskFieldDefinition(
                key="risk", label="Risk", field_type="CHOICE", options="Low\nHigh", required=True
            ),
            TaskFieldDefinition(key="window", label="Window", field_type="DATE"),
        ],
    )


def test_template_gives_any_task_its_fields_defaults_and_checklist(project_setup, user_factory):  # noqa: F811
    actor, project = project_setup
    template = change_request(user_factory(role=Role.ADMIN))
    with pytest.raises(PermissionDenied):
        save_template(actor=actor, template=TaskTemplate(name="Other"))

    task = task_for(actor, None, "Upgrade DB", template=template, custom_values={"risk": "High"})
    assert (task.template, task.kind, task.priority, task.description) == (
        template,
        "REVIEW",
        "HIGH",
        "Describe the change.",
    )
    assert task.custom_values == {"risk": "High"}
    assert list(task.checklist.values_list("title", flat=True)) == ["Assess impact", "Approve"]
    # A default cleared by the creator stays cleared.
    blank = task_for(actor, None, "Blank", template=template, custom_values={"risk": "Low"}, description="")
    assert blank.description == ""
    for values, message in (
        ({}, "Risk is required"),
        ({"risk": "High", "other": 1}, "Unknown custom fields"),
    ):
        with pytest.raises(ValidationError, match=message):
            task_for(actor, None, "Invalid", template=template, custom_values=values)

    # Project and template fields merge; one key on both sides is refused at definition.
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "cost", "label": "Cost", "field_type": "NUMBER"},
    )
    merged = task_for(actor, project, "Merged", template=template, custom_values={"risk": "Low", "cost": "5"})
    assert merged.custom_values == {"risk": "Low", "cost": 5}
    with pytest.raises(ValidationError, match="already use this key"):
        save_resource(
            actor=actor,
            project=project,
            kind="fields",
            values={"key": "risk", "label": "R", "field_type": "TEXT"},
        )


def test_template_pages_task_form_and_api(project_setup, user_factory, client):  # noqa: F811
    actor, _project = project_setup
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    response = client.post(
        reverse("management:task-template-create"),
        {
            "name": "Incident",
            "kind": "EXECUTE",
            "priority": "NORMAL",
            "active": "on",
            "fields-TOTAL_FORMS": "2",
            "fields-INITIAL_FORMS": "0",
            "fields-0-key": "severity",
            "fields-0-label": "Severity",
            "fields-0-field_type": "TEXT",
            "fields-0-active": "on",
            "fields-1-field_type": "TEXT",
            "fields-1-active": "on",
        },
    )
    assert response.status_code == 302, response.context and response.context["formset"].errors
    template = TaskTemplate.objects.get(name="Incident")
    assert list(template.task_fields.values_list("key", flat=True)) == ["severity"]
    assert "Incident" in client.get(reverse("management:task-template-list")).content.decode()

    client.force_login(actor)
    assert client.get(reverse("management:task-template-list")).status_code == 403
    create_url = f"{reverse('management:task-create')}?template={template.pk}"
    page = client.get(create_url)
    assert "cf_severity" in page.context["form"].fields
    form = page.context["form"]
    data = {name: getattr(form[name].value(), "pk", form[name].value()) for name in form.fields}
    data = {key: value for key, value in data.items() if value is not None}
    data.update(title="Outage", assignee=actor.pk, cf_severity="Sev 1")
    response = client.post(create_url, data)
    assert response.status_code == 302, response.context["form"].errors
    task = Task.objects.get(title="Outage")
    assert (task.template, task.custom_values) == (template, {"severity": "Sev 1"})
    assert "Sev 1" in client.get(reverse("management:task-detail", args=[task.pk])).content.decode()

    api = client.get("/api/v1/tasks/templates/").json()
    assert [row["name"] for row in api["results"]] == ["Incident"]
    assert (
        client.post("/api/v1/tasks/templates/", {"name": "X"}, content_type="application/json").status_code
        == 403
    )
    response = client.post(
        "/api/v1/tasks/",
        {
            "title": "Via API",
            "assignee": actor.pk,
            "template": str(template.pk),
            "custom_values": {"severity": "2"},
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["template"] == str(template.pk)

    client.force_login(admin)
    response = client.patch(
        f"/api/v1/tasks/templates/{template.pk}/",
        {"custom_fields": [{"key": "team", "label": "Team", "field_type": "TEXT"}]},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert {row["key"] for row in response.json()["custom_fields"]} == {"severity", "team"}
    TaskTemplate.objects.filter(pk=template.pk).update(active=False)
    client.force_login(actor)
    response = client.post(
        "/api/v1/tasks/",
        {"title": "Late", "assignee": actor.pk, "template": str(template.pk)},
        content_type="application/json",
    )
    assert response.status_code == 400 and "template" in response.json()["error"]["detail"]
    # Its tasks still send it back unchanged.
    via_api = Task.objects.get(title="Via API")
    response = client.patch(
        f"/api/v1/tasks/{via_api.pk}/", {"template": str(template.pk)}, content_type="application/json"
    )
    assert response.status_code == 200, response.content


def test_routine_tasks_inherit_the_template_and_the_executor_completes_its_fields(unit, user_factory, client):
    template = change_request(user_factory(role=Role.ADMIN))
    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    routine = routines.save_routine(
        actor,
        {
            "title": "Daily change",
            "unit": unit,
            "owner": actor,
            "assignee": actor,
            "template": template,
            "custom_values": {"window": today},
        },
        schedule_values={
            "effective_from": today,
            "start_date": today,
            "frequency": "DAILY",
            "interval": 1,
            "due_after_days": 0,
        },
    )
    routine = routines.change_state(actor, routine, "activate")
    assert routines.generate(routine.pk)["generated"] == 1
    task = routine.occurrences.get().task
    # Generated without the required "risk": the executor fills it in before completing.
    assert (task.template, task.kind, task.custom_values) == (
        template,
        "REVIEW",
        {"window": today.isoformat()},
    )
    for item in task.checklist.all():
        toggle_checklist_item(actor=actor, item=item)
    with pytest.raises(ValidationError, match="Fill in the required fields"):
        transition_task(actor=actor, task=task, action="done")
    client.force_login(actor)
    page = client.get(f"{reverse('management:routine-create')}?template={template.pk}")
    assert {"cf_risk", "cf_window"} <= set(page.context["form"].fields)
    assert not page.context["form"].fields["cf_risk"].required  # presets: the executor completes them
    url = reverse("management:task-fields-edit", args=[task.pk])
    assert {"cf_risk", "cf_window"} <= set(client.get(url).context["form"].fields)
    assert client.post(url, {"cf_risk": "Low", "cf_window": today.isoformat()}).status_code == 302
    task.refresh_from_db()
    assert task.custom_values["risk"] == "Low"
    assert transition_task(actor=actor, task=task, action="done").status == "DONE"


def test_flow_step_tasks_inherit_the_template_and_take_executor_values(
    unit, user_factory, contract, client  # noqa: F811
):
    template = change_request(user_factory(role=Role.ADMIN))
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    step = FlowTemplateStep(
        position=1,
        title="Assess",
        duration_days=1,
        assignee=manager,
        task_template=template,
        custom_values={"risk": "High"},
    )
    flows.save_template(
        FlowTemplate(flow_type="contract-renewal", name="Renewal", is_default=True), [{"instance": step}]
    )
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=date(2026, 10, 23), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    run = flows.start_run(
        actor=manager, flow_type_code="contract-renewal", subject=contract, today=date(2026, 10, 5)
    )
    task = run.steps.get().task
    assert (task.source_managed, task.template, task.kind, task.custom_values) == (
        True,
        template,
        "REVIEW",
        {"risk": "High"},
    )
    assert task.checklist.count() == 2
    # Values belong to whoever carries the task out; the rest stays with the flow.
    assert update_task(actor=manager, task=task, custom_values={"risk": "Low"}).custom_values == {
        "risk": "Low"
    }
    for changes in ({"title": "Other"}, {}, {"preview_token": "x"}):
        with pytest.raises(ValidationError, match="controlled by the source"):
            update_task(actor=manager, task=task, **changes)
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/", {"custom_values": {"risk": "High"}}, content_type="application/json"
    )
    assert response.status_code == 200 and response.json()["custom_values"] == {"risk": "High"}
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    flow = FlowTemplate.objects.get(name="Renewal")
    formset = client.get(reverse("management:flow-template-edit", args=[flow.pk])).context["formset"]
    assert formset.forms[0]["cf_risk"].value() == "High"
    # Not only tasks: the step's preset keeps "High" an option.
    Task.objects.filter(pk=task.pk).update(custom_values={"risk": "Low"})
    risk = template.task_fields.get(key="risk")
    risk.options = "Low"
    with pytest.raises(ValidationError, match="already in use"):
        save_template(actor=admin, template=template, fields=[risk])


def test_gantt_creates_tasks_from_a_template(project_setup, user_factory, client):  # noqa: F811
    from tests.support.gantt_editor import working

    actor, project = project_setup
    template = change_request(user_factory(role=Role.ADMIN))
    client.force_login(actor)
    prefix = f"/api/v1/portfolio/projects/{project.pk}/gantt/"
    data = client.get(prefix + "data/").json()
    assert [(row["name"], [f["key"] for f in row["custom_fields"]]) for row in data["task_templates"]] == [
        ("Change request", ["risk", "window"])
    ]
    day = working(project)
    operation = {
        "type": "create",
        "ref": "new:templated",
        "title": "From template",
        "structure_type": "ACTIVITY",
        "start": day,
        "end": day,
        "assignee": actor.pk,
        "template": str(template.pk),
    }

    def simulate(values):
        return client.post(
            prefix + "simulate/",
            {"version": data["version"], "operations": [{**operation, "custom_values": values}]},
            content_type="application/json",
        ).json()

    assert simulate({})["conflicts"]
    preview = simulate({"risk": "High"})
    assert not preview["conflicts"] and preview["token"]
    result = client.post(prefix + "apply/", {"token": preview["token"]}, content_type="application/json")
    assert result.status_code == 200, result.content
    task = Task.objects.get(pk=result.json()["ids"]["new:templated"])
    assert (task.template, task.custom_values, task.checklist.count()) == (template, {"risk": "High"}, 2)
    assert (task.kind, task.description) == ("REVIEW", "Describe the change.")

    # An update's values replace the stored ones alike in the preview and once applied.
    version = client.get(prefix + "data/").json()["version"]
    update = {"type": "update", "ref": str(task.pk), "title": "Renamed", "custom_values": {"window": day}}
    preview = client.post(
        prefix + "simulate/", {"version": version, "operations": [update]}, content_type="application/json"
    ).json()
    previewed = next(change for change in preview["changes"] if change["id"] == str(task.pk))
    result = client.post(prefix + "apply/", {"token": preview["token"]}, content_type="application/json")
    assert result.status_code == 200, result.content
    task.refresh_from_db()
    assert previewed["after"]["custom_values"] == task.custom_values == {"window": day}


def test_templated_task_cannot_join_a_clashing_project(project_setup, user_factory, client):  # noqa: F811
    actor, project = project_setup
    template = change_request(user_factory(role=Role.ADMIN))
    task = create_task(actor=actor, title="Loose", assignee=actor, template=template, enforce_required=False)
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "window", "label": "Window", "field_type": "TEXT"},
    )
    delivery = project.tasks.get(title="Main delivery")
    with pytest.raises(ValidationError, match="both define the fields: window"):
        update_task(actor=actor, task=task, project=project, parent=delivery)

    # A clash that got stored anyway is shown, and it blocks completion.
    Task.objects.filter(pk=task.pk).update(project=project, parent=delivery)
    client.force_login(actor)
    page = client.get(reverse("management:task-detail", args=[task.pk]))
    assert page.status_code == 200 and "window" in page.context["field_error"]
    task.refresh_from_db()
    with pytest.raises(ValidationError, match="both define"):
        missing_required(task)
