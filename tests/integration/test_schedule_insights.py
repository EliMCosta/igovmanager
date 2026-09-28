from decimal import Decimal

import pytest
from django.urls import reverse

from governance.services.planning_value import logged_effort
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work.models import Project, Task, with_schedule_rollups
from work.ppm_queries import ManagementData
from work.project_queries import workspace_data
from work.scheduling import critical_task_ids

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("ppm", [True, False])
def test_progress_weighs_estimated_hours_everywhere(project_setup, client, ppm):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    done = task_for(actor, project, "Feita", estimated_hours=Decimal("30"))
    task_for(actor, project, "Curta", estimated_hours=Decimal("10"))
    task_for(actor, project, "Sem estimativa")  # weighs the average estimate, 20 hours
    Task.objects.filter(pk=done.pk).update(status="DONE")

    assert project.progress_percent == 50  # 30 of 60 hours; by count it would be 33
    assert with_schedule_rollups(Project.objects.filter(pk=project.pk)).get().progress_percent == 50
    assert ManagementData(actor).row(project)["metrics"]["progress"] == 50
    data = workspace_data(project, actor)
    assert data["outcomes"]["execution"] == 50
    package = next(row for row in data["tasks"] if row["title"] == "Entrega principal")
    assert package["progress"] == 50
    if not ppm:
        ModuleConfiguration.objects.create(disabled_keys=["ppm"])
    client.force_login(actor)
    response = client.get(reverse("management:project-list"))
    assert next(item for item in response.context["page"] if item.pk == project.pk).list_progress == 50


def test_progress_counts_tasks_without_any_estimate(project_setup):
    actor, project = project_setup
    done = task_for(actor, project, "Feita")
    task_for(actor, project, "Aberta")
    task_for(actor, project, "Outra")
    Task.objects.filter(pk=done.pk).update(status="DONE")
    assert project.progress_percent == 33


def test_zero_hour_open_tasks_keep_the_project_below_done(project_setup):
    actor, project = project_setup
    done = task_for(actor, project, "Feita", estimated_hours=Decimal("8"))
    task_for(actor, project, "Trivial", estimated_hours=Decimal("0"))
    Task.objects.filter(pk=done.pk).update(status="DONE")
    assert project.progress_percent == 50
    assert with_schedule_rollups(Project.objects.filter(pk=project.pk)).get().progress_percent == 50


def test_critical_path_holds_when_the_latest_task_ends_on_a_weekend(project_setup):
    _, project = project_setup
    rows = [
        {"id": "long", "start": "2026-01-08", "end": "2026-01-10", "status": "TODO", "group": False},
        {"id": "short", "start": "2026-01-08", "end": "2026-01-09", "status": "TODO", "group": False},
    ]
    assert critical_task_ids(project, rows, []) == {"long", "short"}  # both finish on Friday's work


def test_critical_path_flags_the_zero_float_chain(project_setup):
    _, project = project_setup

    def row(key, start, end, status="TODO"):
        return {"id": key, "start": start, "end": end, "status": status, "group": False}

    rows = [
        row("design", "2026-10-05", "2026-10-06"),  # Mon-Tue
        row("build", "2026-10-07", "2026-10-09"),  # Wed-Fri, finish-to-start after design
        row("notes", "2026-10-05", "2026-10-05"),  # four days of float
        row("kickoff", "2026-10-05", "2026-10-05", status="DONE"),  # finished work is never flagged
    ]
    link = {
        "predecessor": "design",
        "successor": "build",
        "lag": 0,
        "dependency_type": "FS",
        "external": False,
    }
    assert critical_task_ids(project, rows, [link]) == {"design", "build"}
    # A two-day lead lets design finish two days later without moving build.
    assert critical_task_ids(project, rows, [{**link, "lag": -2}]) == {"build"}


def test_gantt_rows_carry_the_critical_flag(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Única")
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "gantt"]))
    flags = {row["id"]: row["critical"] for row in response.context["gantt_data"]}
    assert flags[str(task.pk)] is True
    assert b"project-text-critical" in response.content


def test_logged_effort_rolls_linked_projects_up_against_the_action_estimate():
    evidence = [{"logged_hours": Decimal("40")}, {"logged_hours": Decimal("20")}, {"logged_hours": None}]
    assert logged_effort(evidence, Decimal("15")) == {
        "logged": Decimal("7.5"),
        "estimated": Decimal("15"),
        "percent": 50,
    }
    assert logged_effort(evidence, None)["percent"] is None
    assert logged_effort([{"logged_hours": None}], Decimal("15")) is None
