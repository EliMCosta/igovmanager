from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.urls import reverse

from governance.services.planning_value import logged_effort
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work.models import Project, Task, with_schedule_rollups
from work.ppm_queries import ManagementData
from work.project_queries import workspace_data
from work.scheduling import schedule_float

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("ppm", [True, False])
def test_progress_weighs_estimated_hours_everywhere(project_setup, client, ppm):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    done = task_for(actor, project, "Done", estimated_hours=Decimal("30"))
    task_for(actor, project, "Short", estimated_hours=Decimal("10"))
    task_for(actor, project, "No estimate")  # weighs the average estimate, 20 hours
    Task.objects.filter(pk=done.pk).update(status="DONE")

    assert project.progress_percent == 50  # 30 of 60 hours; by count it would be 33
    assert with_schedule_rollups(Project.objects.filter(pk=project.pk)).get().progress_percent == 50
    assert ManagementData(actor).row(project)["metrics"]["progress"] == 50
    data = workspace_data(project, actor)
    assert data["outcomes"]["execution"] == 50
    package = next(row for row in data["tasks"] if row["title"] == "Main delivery")
    assert package["progress"] == 50
    if not ppm:
        ModuleConfiguration.objects.create(disabled_keys=["ppm"])
    client.force_login(actor)
    response = client.get(reverse("management:project-list"))
    assert next(item for item in response.context["page"] if item.pk == project.pk).list_progress == 50


def test_progress_counts_tasks_without_any_estimate(project_setup):
    actor, project = project_setup
    done = task_for(actor, project, "Done")
    task_for(actor, project, "Open")
    task_for(actor, project, "Other")
    Task.objects.filter(pk=done.pk).update(status="DONE")
    assert project.progress_percent == 33


def test_zero_hour_open_tasks_keep_the_project_below_done(project_setup):
    actor, project = project_setup
    done = task_for(actor, project, "Done", estimated_hours=Decimal("8"))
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
    assert schedule_float(project, rows, []) == {"long": 0, "short": 0}  # both finish on Friday's work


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
    assert schedule_float(project, rows, [link]) == {"design": 0, "build": 0, "notes": 4}
    # A two-day lead lets design finish two days later without moving build.
    assert schedule_float(project, rows, [{**link, "lag": -2}])["design"] == 2
    # A deadline before the chain's finish leaves negative float on the chain.
    deadline = [*rows[:1], {**rows[1], "deadline": "2026-10-08"}, *rows[2:]]
    assert schedule_float(project, deadline, [link]) == {"design": -1, "build": -1, "notes": 4}
    # So does an approved target earlier than the forecast finish.
    project.planned_end = date(2026, 10, 7)
    assert schedule_float(project, rows, [link]) == {"design": -2, "build": -2, "notes": 2}


def test_external_successor_limits_float(project_setup):
    _, project = project_setup
    rows = [
        {"id": "a", "start": "2026-10-05", "end": "2026-10-05", "status": "TODO", "group": False},
        {"id": "b", "start": "2026-10-05", "end": "2026-10-09", "status": "TODO", "group": False},
    ]
    successor = SimpleNamespace(start_date=date(2026, 10, 7), due_date=date(2026, 10, 7))
    link = SimpleNamespace(predecessor_id="a", successor=successor, dependency_type="FS", lag=0)
    assert schedule_float(project, rows, [])["a"] == 4
    assert schedule_float(project, rows, [], [link])["a"] == 1


def test_gantt_rows_carry_the_critical_flag(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Only")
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


def test_partial_progress_counts_in_every_rollup(project_setup):
    from work.services import transition_task, update_task

    actor, project = project_setup
    started = task_for(actor, project, "Started", estimated_hours=Decimal("8"))
    waiting = task_for(actor, project, "Waiting", estimated_hours=Decimal("8"))
    transition_task(actor=actor, task=started, action="start")
    update_task(actor=actor, task=started, percent_complete=50)
    update_task(actor=actor, task=waiting, percent_complete=80)  # not started: stays at 0
    assert Task.objects.get(pk=waiting.pk).percent_complete == 0
    assert project.progress_percent == 25
    assert with_schedule_rollups(Project.objects.filter(pk=project.pk)).get().progress_percent == 25
    assert workspace_data(project, actor)["outcomes"]["execution"] == 25
    transition_task(actor=actor, task=started, action="done")
    assert Task.objects.get(pk=started.pk).percent_complete == 100


def test_earned_value_uses_progress_costs_and_planned_dates(project_setup, client):
    from datetime import timedelta

    from django.utils import timezone

    from work.evm import earned_value
    from work.models import ProjectCost
    from work.services import transition_task, update_task

    actor, project = project_setup
    today = timezone.localdate()
    delivery = project.tasks.get(title="Main delivery")
    past = task_for(
        actor,
        project,
        "Past",
        estimated_hours=Decimal("8"),
        start_date=today - timedelta(days=10),
        due_date=today - timedelta(days=5),
    )
    future = task_for(
        actor,
        project,
        "Future",
        estimated_hours=Decimal("8"),
        start_date=today + timedelta(days=5),
        due_date=today + timedelta(days=10),
    )
    for task, action in ((past, "start"), (past, "done"), (future, "start")):
        transition_task(actor=actor, task=task, action=action)
    update_task(actor=actor, task=future, percent_complete=50)
    ProjectCost.objects.create(
        project=project,
        delivery=delivery,
        description="Team",
        estimated=Decimal("1000"),
        actual=Decimal("600"),
    )
    rows = workspace_data(project, actor)["tasks"]
    ev = earned_value(project, actor, rows)
    assert (ev["budget"], ev["planned_value"], ev["earned_value"], ev["actual_cost"]) == (1000, 500, 750, 600)
    assert (ev["spi"], ev["cpi"], ev["estimate_at_completion"]) == (Decimal("1.5"), Decimal("1.25"), 800)
    client.force_login(actor)
    page = client.get(reverse("management:project-workspace", args=[project.pk, "management"]))
    assert page.context["earned_value"]["cpi"] == Decimal("1.25")
    assert "Cost performance index (CPI)" in page.content.decode()
    api = client.get(f"/api/v1/portfolio/projects/{project.pk}/earned-value/")
    assert api.status_code == 200 and api.json()["cpi"] == "1.25"


def test_resource_load_flags_overallocated_weeks(project_setup, client):
    from datetime import timedelta

    from django.utils import timezone

    from work.resources import resource_load

    actor, project = project_setup
    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday()) + timedelta(days=7)
    task_for(actor, project, "Full week", start_date=monday, due_date=monday + timedelta(days=4))
    task_for(actor, project, "Extra", start_date=monday, due_date=monday, estimated_hours=Decimal("4"))
    load = resource_load(project, actor, weeks=2, today=monday)
    week, following = next(row for row in load["rows"] if row["user"] == actor)["weeks"]
    assert (week["project_hours"], week["total_hours"], week["capacity_hours"]) == (44, 44, 40)
    assert week["overallocated"] and not following["overallocated"]
    client.force_login(actor)
    page = client.get(reverse("management:project-workspace", args=[project.pk, "team"]))
    assert "Workload and capacity" in page.content.decode()


def test_resource_load_respects_task_visibility(project_setup, client, unit):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import AccessRole, Capability, RoleAssignment
    from work.permissions import can_view_task

    actor, project = project_setup
    membership = project.memberships.get(user=actor)
    membership.unit = unit
    membership.save()
    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday()) + timedelta(days=7)
    visible = task_for(
        actor,
        project,
        "Visible load",
        unit=unit,
        start_date=monday,
        due_date=monday,
        estimated_hours=Decimal("8"),
    )
    hidden = task_for(
        actor, project, "Restricted load", start_date=monday, due_date=monday, estimated_hours=Decimal("37")
    )
    actor.role_assignments.get().role.capabilities.set(
        Capability.objects.filter(code="portfolio.projects.read")
    )
    reader = AccessRole.objects.create(code="LOAD_READER", name="Scoped task reader")
    reader.capabilities.add(Capability.objects.get(code="management.tasks.read"))
    assignment = RoleAssignment.objects.create(user=actor, role=reader, unit=unit)
    assert can_view_task(actor, visible) and not can_view_task(actor, hidden)
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "team"])
    response = client.get(url)
    assert response.status_code == 200
    cells = next(row for row in response.context["resource_load"]["rows"] if row["user"] == actor)["weeks"]
    assert sum(cell["project_hours"] for cell in cells) == 8
    assert sum(cell["total_hours"] for cell in cells) == 8
    assignment.delete()
    response = client.get(url)
    cells = next(row for row in response.context["resource_load"]["rows"] if row["user"] == actor)["weeks"]
    assert sum(cell["total_hours"] for cell in cells) == 0


def test_resource_load_includes_remaining_work_from_previous_weeks(project_setup):
    from datetime import timedelta

    from django.utils import timezone

    from work.resources import resource_load
    from work.services import transition_task, update_task

    actor, project = project_setup
    today = timezone.localdate()
    monday = today - timedelta(days=today.weekday())
    task = task_for(
        actor,
        project,
        "Old pending work",
        start_date=monday - timedelta(days=7),
        due_date=monday - timedelta(days=3),
        estimated_hours=Decimal("40"),
    )
    transition_task(actor=actor, task=task, action="start")
    update_task(actor=actor, task=task, percent_complete=50)
    data = resource_load(project, actor, today=monday)
    cells = next(row for row in data["rows"] if row["user"] == actor)["weeks"]
    assert cells[0]["project_hours"] == cells[0]["total_hours"] == 20
    assert sum(cell["total_hours"] for cell in cells[1:]) == 0
    transition_task(actor=actor, task=task, action="done")
    data = resource_load(project, actor, today=monday)
    assert sum(cell["total_hours"] for row in data["rows"] for cell in row["weeks"]) == 0


@pytest.mark.parametrize("missing_estimate", [None, Decimal("0")])
def test_earned_value_uses_the_same_weights_for_planning_and_execution(project_setup, missing_estimate):
    from datetime import timedelta

    from django.utils import timezone

    from work.evm import earned_value
    from work.models import ProjectCost
    from work.services import transition_task

    actor, project = project_setup
    today = timezone.localdate()
    past = task_for(
        actor,
        project,
        "Completed on schedule",
        start_date=today - timedelta(days=7),
        due_date=today - timedelta(days=3),
        estimated_hours=Decimal("100"),
    )
    task_for(
        actor,
        project,
        "Future unestimated work",
        start_date=today + timedelta(days=7),
        due_date=today + timedelta(days=10),
        estimated_hours=missing_estimate,
    )
    transition_task(actor=actor, task=past, action="start")
    transition_task(actor=actor, task=past, action="done")
    ProjectCost.objects.create(
        project=project,
        delivery=past.parent,
        description="Cost",
        estimated=Decimal("1000"),
        actual=Decimal("500"),
    )
    data = earned_value(project, actor, workspace_data(project, actor)["tasks"])
    assert data["planned_value"] == data["earned_value"] == Decimal("500")
    assert data["schedule_variance"] == 0
    assert data["spi"] == 1


def test_external_ss_zero_lag_to_non_working_day_computes_accurate_negative_float(project_setup):
    _, project = project_setup
    project.planned_end = date(2026, 11, 20)
    rows = [{"id": "a", "start": "2026-11-16", "end": "2026-11-16", "status": "TODO", "group": False}]
    # Saturday 2026-11-14 -> latest working start for A is Friday 2026-11-13 (-1 working day from Mon 11-16).
    successor = SimpleNamespace(start_date=date(2026, 11, 14), due_date=date(2026, 11, 14))
    link = SimpleNamespace(predecessor_id="a", successor=successor, dependency_type="SS", lag=0)
    assert schedule_float(project, rows, [], [link]) == {"a": -1}


def test_external_dependencies_to_non_working_days_cover_all_types_lags_and_holidays(project_setup):
    from work.project_models import CalendarException

    _, project = project_setup
    project.planned_end = date(2026, 11, 30)
    sat = SimpleNamespace(start_date=date(2026, 11, 14), due_date=date(2026, 11, 14))

    def row(start, end):
        return [
            {"id": "a", "start": start, "end": end, "status": "TODO", "group": False},
            {"id": "cap", "start": "2026-11-20", "end": "2026-11-20", "status": "TODO", "group": False},
        ]

    def ext(dep_type, lag, successor=sat):
        return [SimpleNamespace(predecessor_id="a", successor=successor, dependency_type=dep_type, lag=lag)]

    # FS+0 and FS+2 to weekend Saturday 2026-11-14 (last working day Friday 11-13)
    assert schedule_float(project, row("2026-11-12", "2026-11-12"), [], ext("FS", 0))["a"] == 0
    assert schedule_float(project, row("2026-11-13", "2026-11-13"), [], ext("FS", 0))["a"] == -1
    assert schedule_float(project, row("2026-11-16", "2026-11-16"), [], ext("FS", 0))["a"] == -2
    assert schedule_float(project, row("2026-11-10", "2026-11-10"), [], ext("FS", 2))["a"] == 0
    assert schedule_float(project, row("2026-11-11", "2026-11-11"), [], ext("FS", 2))["a"] == -1

    # Multi-day predecessors with positive and negative shift to Saturday 2026-11-14
    assert schedule_float(project, row("2026-11-11", "2026-11-13"), [], ext("SS", 1))["a"] == 1
    assert schedule_float(project, row("2026-11-12", "2026-11-16"), [], ext("SS", 1))["a"] == 0
    assert schedule_float(project, row("2026-11-13", "2026-11-17"), [], ext("SS", 1))["a"] == -1
    assert schedule_float(project, row("2026-11-10", "2026-11-12"), [], ext("FF", 1))["a"] == 0
    assert schedule_float(project, row("2026-11-11", "2026-11-13"), [], ext("FF", 1))["a"] == -1
    assert schedule_float(project, row("2026-11-12", "2026-11-16"), [], ext("SF", 1))["a"] == 0
    assert schedule_float(project, row("2026-11-13", "2026-11-17"), [], ext("SF", 1))["a"] == -1
    assert schedule_float(project, row("2026-11-13", "2026-11-16"), [], ext("FF", -1))["a"] == 0
    assert schedule_float(project, row("2026-11-16", "2026-11-17"), [], ext("FF", -1))["a"] == -1

    # Zero-shift variants (SS+0, FF+0, SF+0, FS-1) to Saturday 2026-11-14
    for dep_type, lag in (("SS", 0), ("FF", 0), ("SF", 0), ("FS", -1)):
        assert schedule_float(project, row("2026-11-13", "2026-11-13"), [], ext(dep_type, lag))["a"] == 0
        assert schedule_float(project, row("2026-11-16", "2026-11-16"), [], ext(dep_type, lag))["a"] == -1

    # Negative-lag milestones (SS-2, FS-2) to Saturday 2026-11-14
    assert schedule_float(project, row("2026-11-17", "2026-11-17"), [], ext("SS", -2))["a"] == 0
    assert schedule_float(project, row("2026-11-18", "2026-11-18"), [], ext("SS", -2))["a"] == -1
    assert schedule_float(project, row("2026-11-16", "2026-11-16"), [], ext("FS", -2))["a"] == 0
    assert schedule_float(project, row("2026-11-17", "2026-11-17"), [], ext("FS", -2))["a"] == -1

    # Internal chain propagation: a -> b -> ext(Sat 11-14) via FS+0
    chain_rows = [
        {"id": "a", "start": "2026-11-09", "end": "2026-11-12", "status": "TODO", "group": False},
        {"id": "b", "start": "2026-11-13", "end": "2026-11-13", "status": "TODO", "group": False},
    ]
    chain_deps = [
        {"predecessor": "a", "successor": "b", "lag": 0, "dependency_type": "FS", "external": False}
    ]
    chain_ext = [SimpleNamespace(predecessor_id="b", successor=sat, dependency_type="FS", lag=0)]
    assert schedule_float(project, chain_rows, chain_deps, chain_ext) == {"a": -1, "b": -1}

    # Holiday exception on Wednesday 2026-11-11 (last working day Tuesday 11-10)
    CalendarException.objects.create(project=project, date=date(2026, 11, 11), working=False, label="Holiday")
    holiday = SimpleNamespace(start_date=date(2026, 11, 11), due_date=date(2026, 11, 11))
    assert schedule_float(project, row("2026-11-09", "2026-11-09"), [], ext("FS", 0, holiday))["a"] == 0
    assert schedule_float(project, row("2026-11-10", "2026-11-10"), [], ext("FS", 0, holiday))["a"] == -1
