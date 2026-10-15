from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import Project, ProjectTemplate, Task, TaskDependency
from work.project_templates import item_rows, save_template, template_from_project
from work.services import add_project_member, create_project, transition_task

pytestmark = pytest.mark.django_db

MONDAY = date(2027, 1, 4)


def office_move(admin, **values):
    return save_template(
        actor=admin,
        template=ProjectTemplate(
            name="Office move",
            project_description="Move the office.",
            justification="Lease ends",
            scope="Whole floor",
            sponsor="CIO",
            success_criteria="Everyone works on day one",
            **values,
        ),
        items=[
            {"code": "1", "title": "Preparation", "structure_type": "PACKAGE"},
            {"code": "1.1", "title": "Survey", "parent": "1", "working_duration": 3},
            {"code": "1.2", "title": "Plan", "parent": "1", "working_duration": 2, "predecessors": "1.1"},
            {"code": "2", "title": "Move", "structure_type": "PACKAGE"},
            {
                "code": "2.1",
                "title": "Pack",
                "parent": "2",
                "working_duration": 1,
                "predecessors": "1.2 FS+1",
            },
            {
                "code": "2.2",
                "title": "Moved",
                "parent": "2",
                "structure_type": "MILESTONE",
                "predecessors": "2.1",
            },
        ],
        stakeholders=[{"name": "Staff", "role": "Users", "expectations": "No downtime"}],
        risks=[{"title": "Delay", "probability": 4, "impact": 3, "response": "Buffer"}],
        costs=[{"delivery": "2", "description": "Truck", "estimated": Decimal("500")}],
    )


def template_manager(user_factory):
    """Mirroring needs template management and the project's detail."""
    role = AccessRole.objects.create(code="TEST_TEMPLATE_MANAGER", name="Test template manager")
    codes = (
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.SETTINGS_FLOWS_MANAGE,
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={c for code in codes for c in granular_codes_for_capability(code)}
        )
    )
    return user_factory(role=role)


def new_project(actor, template, code="OFF-1"):
    return create_project(
        actor=actor,
        code=code,
        title="Office move 2027",
        description="Move",
        manager=actor,
        planned_start=MONDAY,
        planned_end=date(2027, 3, 1),
        template=template,
    )


def test_template_rows_follow_the_project_hierarchy_rules(project_setup, user_factory):  # noqa: F811
    actor, _project = project_setup
    admin = user_factory(role=Role.ADMIN)
    template = office_move(admin)
    assert [row["predecessors"] for row in item_rows(template)] == ["", "", "1.1", "", "1.2 FS+1", "2.1"]
    assert [row["working_duration"] for row in item_rows(template)] == [0, 3, 2, 0, 1, 0]
    with pytest.raises(PermissionDenied):
        save_template(actor=actor, template=ProjectTemplate(name="Other"))

    package = {"code": "1", "title": "Package", "structure_type": "PACKAGE"}
    invalid = [
        {"items": [{"code": "1", "title": "Loose task", "working_duration": 1}]},
        {
            "items": [
                package,
                {"code": "1.1", "title": "Task", "parent": "1"},
                {"code": "1.1.1", "title": "Sub", "parent": "1.1", "structure_type": "PACKAGE"},
            ]
        },
        {
            "items": [
                package,
                {"code": "1.1", "title": "A", "parent": "1", "predecessors": "1.2"},
                {"code": "1.2", "title": "B", "parent": "1", "predecessors": "1.1"},
            ]
        },
        {"items": [package, {"code": "1.1", "title": "A", "parent": "1", "predecessors": "1"}]},
        {"items": [package, {"code": "1.1", "title": "A", "parent": "1", "predecessors": "1.0 XX"}]},
        {
            "items": [package, {"code": "1.1", "title": "A", "parent": "1"}],
            "costs": [{"delivery": "1.1", "description": "Desk", "estimated": 1}],
        },
    ]
    for rows in invalid:
        with pytest.raises(ValidationError):
            save_template(actor=admin, template=ProjectTemplate(name="Broken"), **rows)
    with pytest.raises(ValidationError):
        save_template(actor=admin, template=ProjectTemplate(name="Half charter", scope="Only scope"))
    assert not ProjectTemplate.objects.filter(name__in=["Broken", "Half charter"]).exists()
    # An agile template may hold loose tasks.
    save_template(
        actor=admin,
        template=ProjectTemplate(name="Sprint zero", approach="SCRUM"),
        items=[{"code": "1", "title": "Set up board", "working_duration": 1}],
    )


def test_project_created_from_template_gets_its_plan(project_setup, user_factory):  # noqa: F811
    actor, _project = project_setup
    template = office_move(user_factory(role=Role.ADMIN))
    project = new_project(actor, template)

    tasks = {task.title: task for task in project.tasks.all()}
    assert set(tasks) == {"Preparation", "Survey", "Plan", "Move", "Pack", "Moved"}  # no Main delivery
    assert project.template == template
    assert (tasks["Survey"].parent, tasks["Moved"].structure_type) == (tasks["Preparation"], "MILESTONE")
    assert (tasks["Survey"].start_date, tasks["Survey"].due_date) == (MONDAY, date(2027, 1, 6))
    assert tasks["Plan"].start_date == date(2027, 1, 7)
    assert tasks["Pack"].start_date > tasks["Plan"].due_date
    assert tasks["Moved"].start_date == tasks["Moved"].due_date >= tasks["Pack"].due_date
    assert TaskDependency.objects.filter(successor__project=project).count() == 3
    assert not Project.objects.get(pk=project.pk).schedule_needs_recalculation
    assert project.charter.sponsor == "CIO"
    assert list(project.stakeholders.values_list("name", flat=True)) == ["Staff"]
    risk = project.project_risks.get()
    assert (risk.title, risk.exposure, risk.owner) == ("Delay", 12, actor)
    assert project.costs.get().delivery == tasks["Move"]
    assert project.activities.get(event_type="CREATED").metadata["template"] == "Office move"

    template.active = False
    template.save()
    with pytest.raises(ValidationError):
        new_project(actor, template, code="OFF-2")


def test_template_mirrors_an_existing_project(project_setup, user_factory):  # noqa: F811
    actor, _project = project_setup
    admin = template_manager(user_factory)
    project = new_project(actor, office_move(admin))
    move = project.tasks.get(title="Move")
    task_for(
        actor, project, "Clean up", parent=move, position=9, start_date=MONDAY, due_date=date(2027, 1, 12)
    )
    dropped = task_for(actor, project, "Dropped", parent=move, start_date=MONDAY, due_date=MONDAY)
    transition_task(actor=actor, task=dropped, target_status="CANCELLED", justification="Not needed")
    with pytest.raises(PermissionDenied):
        template_from_project(actor=actor, project=project)

    add_project_member(
        actor=actor, project=project, user=admin, unit=None
    )  # mirroring needs the project's detail
    mirror = template_from_project(actor=admin, project=project)
    assert (mirror.name, mirror.active, mirror.sponsor) == ("Office move 2027 (template)", False, "CIO")
    rows = {row["code"]: row for row in item_rows(mirror)}
    assert list(rows) == ["1", "1.1", "1.2", "2", "2.1", "2.2", "2.3"]
    assert (rows["2.1"]["predecessors"], rows["2.2"]["predecessors"]) == ("1.2 FS+1", "2.1")
    assert (rows["2.3"]["title"], rows["2.3"]["working_duration"]) == ("Clean up", 7)
    assert mirror.costs.get().delivery.code == "2"
    assert (mirror.stakeholders.count(), mirror.risks.count()) == (1, 1)
    assert template_from_project(actor=admin, project=project).name == "Office move 2027 (template) 2"

    mirror.active = True
    mirror.save()
    copy = new_project(actor, mirror, code="OFF-3")
    assert sorted(copy.tasks.values_list("title", flat=True)) == sorted(
        ["Preparation", "Survey", "Plan", "Move", "Pack", "Moved", "Clean up"]
    )
    assert not Task.objects.filter(project=copy, title="Dropped").exists()


def test_template_pages_project_form_and_api(project_setup, user_factory, client):  # noqa: F811
    actor, _project = project_setup
    admin = template_manager(user_factory)
    client.force_login(admin)
    management = {
        f"{name}-{key}": value
        for name in ("items", "stakeholders", "risks", "costs")
        for key, value in (("TOTAL_FORMS", "0"), ("INITIAL_FORMS", "0"))
    }
    response = client.post(
        reverse("management:project-template-create"),
        {
            **management,
            "name": "Rollout",
            "active": "on",
            "approach": "TRADITIONAL",
            "priority": "HIGH",
            "project_description": "Roll out a system.",
            "items-TOTAL_FORMS": "3",
            "items-0-code": "1",
            "items-0-title": "Rollout",
            "items-0-structure_type": "PACKAGE",
            "items-0-working_duration": "0",
            "items-1-code": "1.1",
            "items-1-title": "Install",
            "items-1-structure_type": "ACTIVITY",
            "items-1-parent": "1",
            "items-1-working_duration": "2",
            "items-2-structure_type": "ACTIVITY",
            "items-2-working_duration": "1",
            "costs-TOTAL_FORMS": "1",
            "costs-0-delivery": "1",
            "costs-0-description": "Licences",
            "costs-0-estimated": "100",
        },
    )
    assert response.status_code == 302, response.context and [
        response.context["form"].errors,
        *(formset.errors for formset in response.context["formsets"].values()),
    ]
    template = ProjectTemplate.objects.get(name="Rollout")
    assert [row["code"] for row in item_rows(template)] == ["1", "1.1"]
    assert "Rollout" in client.get(reverse("management:project-template-list")).content.decode()
    edit = client.get(reverse("management:project-template-edit", args=[template.pk]))
    assert edit.context["formsets"]["items"].initial[1]["parent"] == "1"

    project = new_project(actor, template)
    add_project_member(actor=actor, project=project, user=admin, unit=None)
    assert (
        reverse("management:project-save-as-template", args=[project.pk])
        in client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    )
    response = client.post(reverse("management:project-save-as-template", args=[project.pk]))
    mirror = ProjectTemplate.objects.get(name="Office move 2027 (template)")
    assert response.url.startswith(reverse("management:project-template-edit", args=[mirror.pk]))

    client.force_login(actor)
    assert client.get(reverse("management:project-template-list")).status_code == 403
    client.post(reverse("management:project-save-as-template", args=[project.pk]))
    assert ProjectTemplate.objects.count() == 2  # refused
    create_url = f"{reverse('management:project-create')}?template={template.pk}"
    page = client.get(create_url)
    assert page.context["form"].initial["priority"] == "HIGH"
    assert [item.name for item in page.context["task_templates"]] == ["Rollout"]  # inactive mirror left out

    api = client.get("/api/v1/portfolio/projects/templates/").json()
    assert [row["name"] for row in api["results"]] == ["Rollout"]
    assert (api["results"][0]["items"][1]["parent"], api["results"][0]["items"][1]["working_duration"]) == (
        "1",
        2,
    )
    assert api["results"][0]["costs"] == [
        {"delivery": "1", "description": "Licences", "estimated": "100.0000"}
    ]
    created = client.post(
        "/api/v1/portfolio/projects/",
        {
            "code": "API-1",
            "title": "Rollout by API",
            "description": "Rollout",
            "manager": actor.pk,
            "planned_start": MONDAY.isoformat(),
            "planned_end": "2027-03-01",
            "template": str(template.pk),
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.json()
    project = Project.objects.get(code="API-1")
    assert (project.template, project.priority) == (template, "HIGH")
    assert project.tasks.get(title="Install").parent.title == "Rollout"

    client.force_login(admin)
    payload = {
        "name": "Patched",
        "items": [{"code": "A", "title": "Only delivery", "structure_type": "PACKAGE"}],
        "costs": [],  # a kept cost would point to a removed delivery
    }
    patched = client.patch(
        f"/api/v1/portfolio/projects/templates/{template.pk}/", payload, content_type="application/json"
    )
    assert patched.status_code == 200, patched.json()
    assert [row["code"] for row in patched.json()["items"]] == ["A"]
    assert (patched.json()["name"], patched.json()["costs"]) == ("Patched", [])
    broken = client.patch(
        f"/api/v1/portfolio/projects/templates/{template.pk}/",
        {"items": [{"code": "A", "title": "Loose", "working_duration": 1}]},
        content_type="application/json",
    )
    assert broken.status_code == 400
    mirrored = client.post(
        "/api/v1/portfolio/projects/templates/",
        {"source_project": str(Project.objects.get(code="OFF-1").pk), "name": "From API"},
        content_type="application/json",
    )
    assert mirrored.status_code == 201, mirrored.json()
    assert (mirrored.json()["active"], len(mirrored.json()["items"])) == (False, 2)
