from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from tests.support.client import without_analysis_html
from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import CalendarException, ProjectMember, Task, TaskDependency
from work.project_queries import workspace_data
from work.project_services import (
    ProjectConflict,
    WorkCalendar,
    apply_schedule,
    create_baseline,
    dependency_conflicts,
    simulate_schedule,
)
from work.services import create_project, create_task, transition_task, update_task

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def test_disabled_tasks_preserve_project_gantt_without_links_or_editor(project_setup, client):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    task = task_for(actor, project, "Preserved reference")
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "gantt"]))
    assert response.status_code == 200
    assert all(row["url"] == "" for row in response.context["gantt_data"])
    body = without_analysis_html(response.content.decode())
    assert task.title in body
    assert f'href="{reverse("management:task-detail", args=[task.pk])}"' not in body
    assert "data-gantt-editor-toolbar" not in body
    assert 'id="project-gantt-editor-data"' not in body
    assert "js/gantt-columns.js" in body
    assert f'data-gantt-columns-user="{actor.pk}"' in body
    assert f'data-gantt-columns-project="{project.pk}"' in body


def test_hierarchy_rollup_and_execution_exclude_groups_and_milestones(project_setup):
    actor, project = project_setup
    package = task_for(
        actor, project, "Delivery", structure_type="PACKAGE", acceptance_criteria="Delivery accepted"
    )
    activity = task_for(actor, project, "Execute", parent=package)
    child = task_for(actor, project, "Subtask", parent=activity)
    milestone = task_for(
        actor,
        project,
        "Acceptance",
        structure_type="MILESTONE",
        start_date=timezone.localdate(),
        due_date=timezone.localdate(),
        acceptance_criteria="Approved in staging",
        parent=package,
    )
    assert project.progress_percent == 0
    transition_task(actor=actor, task=child, action="done")
    activity.refresh_from_db()
    assert activity.status == "DONE"
    assert project.progress_percent == 100
    with pytest.raises(ValidationError, match="calculated"):
        transition_task(actor=actor, task=package, action="done")
    transition_task(actor=actor, task=milestone, action="done")
    package.refresh_from_db()
    assert package.status == "DONE"
    assert package.start_date == min(child.start_date, milestone.start_date)


def test_work_package_dates_follow_activity_boundaries(project_setup):
    actor, project = project_setup
    delivery = project.tasks.get(title="Main delivery")
    package = task_for(actor, project, "Package", structure_type="PACKAGE", parent=delivery)
    today = timezone.localdate()
    first = task_for(
        actor,
        project,
        "First",
        parent=package,
        scheduling_mode="MANUAL",
        start_date=today,
        due_date=today + timedelta(days=2),
    )
    last = task_for(
        actor,
        project,
        "Last",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=today + timedelta(days=4),
        due_date=today + timedelta(days=8),
    )

    def assert_boundaries(start, end):
        package.refresh_from_db()
        assert (package.start_date, package.due_date) == (start, end)
        data = workspace_data(project, actor)
        row = next(row for row in data["tasks"] if row["id"] == str(package.pk))
        assert (row["start"], row["end"]) == (start.isoformat(), end.isoformat())
        from work.gantt_services import editor_data

        row = next(
            row for row in editor_data(actor=actor, project=project)["tasks"] if row["id"] == str(package.pk)
        )
        assert (row["start"], row["end"]) == (start.isoformat(), end.isoformat())

    assert_boundaries(first.start_date, last.due_date)
    update_task(actor=actor, task=first, start_date=today + timedelta(days=1))
    update_task(actor=actor, task=last, due_date=today + timedelta(days=6))
    assert_boundaries(today + timedelta(days=1), today + timedelta(days=6))


def test_hierarchy_rejects_cycles_and_cross_project_parents(project_setup):
    actor, project = project_setup
    a = task_for(actor, project, "A")
    b = task_for(actor, project, "B", parent=a)
    with pytest.raises(ValidationError, match="cycles"):
        update_task(actor=actor, task=a, parent=b)
    with pytest.raises(ValidationError, match="same project"):
        create_task(actor=actor, title="Personal", assignee=actor, parent=a)
    with pytest.raises(ValidationError, match="same start"):
        task_for(actor, project, "Invalid milestone", structure_type="MILESTONE")


@pytest.mark.parametrize("edit", [False, True])
def test_dependency_api_rejects_standalone_predecessor(client, project_setup, edit):
    actor, project = project_setup
    first = task_for(actor, project, "Original predecessor")
    successor = task_for(actor, project, "Successor")
    standalone = create_task(actor=actor, title="Standalone predecessor", assignee=actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/"
    if edit:
        dependency = save_dependency(actor=actor, predecessor=first, successor=successor)
        url += f"{dependency.pk}/"
    client.force_login(actor)
    before = project.activities.count()
    response = (client.patch if edit else client.post)(
        url,
        {
            "predecessor": str(standalone.pk),
            "successor": str(successor.pk),
            "justification": "Invalid link",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    assert project.activities.count() == before
    assert not TaskDependency.objects.filter(predecessor=standalone).exists()
    if edit:
        dependency.refresh_from_db()
        assert dependency.predecessor == first


@pytest.mark.parametrize("standalone_side", ["predecessor", "successor"])
def test_dependency_service_rejects_standalone_tasks(project_setup, standalone_side):
    actor, project = project_setup
    project_task = task_for(actor, project, "Project task")
    standalone = create_task(actor=actor, title="Standalone task", assignee=actor)
    values = {"predecessor": project_task, "successor": project_task, standalone_side: standalone}
    with pytest.raises(ValidationError, match="Dependencies require project tasks"):
        save_dependency(actor=actor, **values)
    assert not TaskDependency.objects.exists()


def test_dependency_cycle_date_validation_and_execution_guard(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    a, b, c = [task_for(actor, project, title) for title in "ABC"]
    save_dependency(actor=actor, predecessor=a, successor=b)
    save_dependency(actor=actor, predecessor=b, successor=c, lag=1)
    with pytest.raises(ValidationError, match="cycle"):
        save_dependency(actor=actor, predecessor=c, successor=a)
    with pytest.raises(ValidationError, match="Pending dependency"):
        transition_task(actor=actor, task=b, action="start")
    transition_task(actor=actor, task=a, action="cancel", justification="Cancelled")
    assert dependency_conflicts(b)
    with pytest.raises(ValidationError, match="Pending dependency"):
        transition_task(actor=actor, task=b, action="done")


def test_pending_dependency_names_and_links_the_predecessor(project_setup, client):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    first, second = task_for(actor, project, "Gather requirements"), task_for(actor, project, "Build")
    save_dependency(actor=actor, predecessor=first, successor=second)
    with pytest.raises(ValidationError, match="Pending dependency on Gather requirements"):
        transition_task(actor=actor, task=second, action="start")

    client.force_login(actor)
    content = client.get(reverse("management:task-detail", args=[second.pk])).content.decode()
    assert "Pending dependency on:" in content
    assert reverse("management:task-detail", args=[first.pk]) in content


def test_milestone_with_only_a_due_date_starts_that_day(project_setup):
    actor, project = project_setup
    day = timezone.localdate() + timedelta(days=5)
    milestone = task_for(actor, project, "Go-live", structure_type="MILESTONE", start_date=None, due_date=day)
    assert milestone.start_date == milestone.due_date


def test_dependency_component_and_cross_project_cycle(project_setup):
    from work.project_services import connected_project_ids

    actor, project = project_setup
    others = [
        create_project(
            actor=actor,
            manager=actor,
            code=f"LINK-{index}",
            title=f"Linked {index}",
            description="Test",
            planned_start=project.planned_start,
            planned_end=project.planned_end,
        )
        for index in range(3)
    ]
    a, b, c = task_for(actor, project, "A"), task_for(actor, others[0], "B"), task_for(actor, others[1], "C")
    save_dependency(actor=actor, predecessor=a, successor=b)
    save_dependency(actor=actor, predecessor=b, successor=c)
    lone = [task_for(actor, others[2], title) for title in "XY"]
    save_dependency(actor=actor, predecessor=lone[0], successor=lone[1])
    assert connected_project_ids({project.pk}) == {project.pk, others[0].pk, others[1].pk}
    assert connected_project_ids({others[2].pk}) == {others[2].pk}
    with pytest.raises(ValidationError, match="cycle"):
        save_dependency(actor=actor, predecessor=c, successor=a)


def test_dependency_respects_actual_completion_and_business_calendar(project_setup):
    actor, project = project_setup
    friday = date(2026, 9, 4)
    calendar = WorkCalendar(project)
    assert calendar.add(friday, 1) == date(2026, 9, 7)
    CalendarException.objects.create(project=project, date=date(2026, 9, 7), working=False, label="Holiday")
    CalendarException.objects.create(project=project, date=date(2026, 9, 5), working=True, label="On duty")
    calendar = WorkCalendar(project)
    assert calendar.add(friday, 1) == date(2026, 9, 5)
    assert calendar.add(friday, 2) == date(2026, 9, 8)


def test_simulate_apply_atomic_and_stale_proposal(project_setup):
    actor, project = project_setup
    start = timezone.localdate()
    while start.weekday() != 0:
        start += timedelta(days=1)
    a = task_for(actor, project, "A", start_date=start, due_date=start + timedelta(days=1))
    b = task_for(
        actor, project, "B", start_date=start + timedelta(days=2), due_date=start + timedelta(days=3)
    )
    save_dependency(actor=actor, predecessor=a, successor=b)
    proposal = simulate_schedule(
        actor=actor,
        project=project,
        changes={str(a.pk): {"start": start + timedelta(days=2), "end": start + timedelta(days=3)}},
    )
    assert not proposal["conflicts"]
    assert {change["id"] for change in proposal["changes"]} == {str(a.pk), str(b.pk), str(a.parent_id)}
    a.refresh_from_db()
    assert a.start_date == start
    apply_schedule(actor=actor, project=project, token=proposal["token"])
    b.refresh_from_db()
    assert b.start_date == start + timedelta(days=4)
    assert b.due_date == start + timedelta(days=7)
    with pytest.raises(ProjectConflict):
        apply_schedule(actor=actor, project=project, token=proposal["token"])
    baseline = create_baseline(actor=actor, project=project, title="Base 1", justification="Initial planning")
    with pytest.raises(ValidationError, match="immutable"):
        baseline.save()
    with pytest.raises(ValidationError, match="Review the schedule changes"):
        update_task(actor=actor, task=a, due_date=start + timedelta(days=10))


def test_fixed_successor_warns_without_moving_executed_dates(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    start = timezone.localdate()
    while start.weekday() != 0:
        start += timedelta(days=1)
    a = task_for(actor, project, "A", start_date=start, due_date=start)
    b = task_for(
        actor, project, "B", start_date=start + timedelta(days=1), due_date=start + timedelta(days=1)
    )
    save_dependency(actor=actor, predecessor=a, successor=b)
    Task.objects.filter(pk=b.pk).update(status="IN_PROGRESS")
    proposal = simulate_schedule(
        actor=actor,
        project=project,
        changes={str(a.pk): {"start": start + timedelta(days=2), "end": start + timedelta(days=2)}},
    )
    assert not proposal["conflicts"] and proposal["warnings"]
    apply_schedule(actor=actor, project=project, token=proposal["token"])
    a.refresh_from_db()
    assert a.start_date == start + timedelta(days=2)
    b.refresh_from_db()
    assert b.start_date == start + timedelta(days=1)


def test_pending_dependencies_include_only_unmet_requirements(project_setup, client):
    actor, project = project_setup
    successor = task_for(actor, project, "Successor")
    for kind in ("FS", "SS", "FF", "SF"):
        predecessor = task_for(actor, project, f"Predecessor {kind}")
        TaskDependency.objects.create(
            predecessor=predecessor, successor=successor, dependency_type=kind, lag=2, created_by=actor
        )
    ready = task_for(actor, project, "Already satisfied")
    ready.status = "DONE"
    ready.closed_at = timezone.now() - timedelta(days=10)
    ready.save()
    TaskDependency.objects.create(
        predecessor=ready, successor=successor, dependency_type="FF", created_by=actor
    )
    rows = workspace_data(project, actor)["tasks"]
    pending = next(row for row in rows if row["id"] == str(successor.pk))["pending_dependencies"]
    assert {item["title"] for item in pending} == {f"Predecessor {kind}" for kind in ("FS", "SS", "FF", "SF")}
    assert {(item["origin"], item["target"], item["lag"]) for item in pending} == {
        ("conclusion", "start", 3),
        ("start", "start", 2),
        ("conclusion", "conclusion", 2),
        ("start", "conclusion", 2),
    }
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    assert f'popovertarget="dependencies-{successor.pk}"' in without_analysis_html(response.content.decode())


def test_cross_project_and_restricted_dependency_access(project_setup, user_factory):
    actor, project = project_setup
    other_owner = user_factory()
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Other",
        description="Other",
        manager=other_owner,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    a = task_for(actor, other, "Secret from another project")
    b = task_for(actor, project, "B")
    save_dependency(actor=actor, predecessor=a, successor=b)
    viewer = user_factory()
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    data = workspace_data(project, viewer)
    assert data["dependencies"] == []
    assert "Secret" not in str(data)
    row = next(row for row in data["tasks"] if row["id"] == str(b.pk))
    assert row["blocked_by_dependency"]
    assert row["pending_dependencies"] == [{"title": "Restricted task"}]
    with pytest.raises(PermissionDenied):
        simulate_schedule(actor=viewer, project=project, changes={})


def test_closed_project_shows_no_pending_dependency(project_setup, client):
    actor, project = project_setup
    before, after = task_for(actor, project, "Before"), task_for(actor, project, "After")
    save_dependency(actor=actor, predecessor=before, successor=after)

    def blocked():
        return next(r for r in workspace_data(project, actor)["tasks"] if r["id"] == str(after.pk))[
            "blocked_by_dependency"
        ]

    assert blocked()
    type(project).objects.filter(pk=project.pk).update(status="COMPLETED")
    project.refresh_from_db()
    assert not blocked()
    client.force_login(actor)
    response = client.get(reverse("management:task-detail", args=[after.pk]))
    assert response.context["pending_predecessors"] == []


def test_gantt_omits_filtered_predecessors_and_lists_unscheduled_tasks(project_setup, client):
    actor, project = project_setup
    predecessor = task_for(actor, project, "Preparation")
    successor = task_for(actor, project, "Scheduled delivery", priority="HIGH")
    unscheduled = task_for(
        actor,
        project,
        "Unscheduled",
        start_date=None,
        due_date=None,
        priority="HIGH",
        scheduling_mode="MANUAL",
    )
    save_dependency(actor=actor, predecessor=predecessor, successor=successor)
    client.force_login(actor)
    response = client.get(
        reverse("management:project-workspace", args=[project.pk, "gantt"]), {"priority": "HIGH"}
    )
    assert response.context["gantt_data"][0]["dependencies"] == []
    assert response.context["gantt_data"][0]["blocked_by_dependency"]
    assert len(response.context["dependencies"]) == 1
    assert [row["id"] for row in response.context["unscheduled_rows"]] == [str(unscheduled.pk)]


def test_gantt_orders_siblings_without_position_by_start_then_title(project_setup, client):
    actor, project = project_setup
    today = timezone.localdate()
    late = task_for(
        actor, project, "Late start", start_date=today + timedelta(days=5), due_date=today + timedelta(days=8)
    )
    beta = task_for(
        actor, project, "Beta", start_date=today + timedelta(days=1), due_date=today + timedelta(days=3)
    )
    alpha = task_for(
        actor, project, "Alpha", start_date=today + timedelta(days=1), due_date=today + timedelta(days=3)
    )
    Task.objects.filter(pk__in=[late.pk, beta.pk, alpha.pk]).update(position=0)
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "gantt"]))
    ids = [row["id"] for row in response.context["scheduled_rows"]]
    assert [ids.index(str(task.pk)) for task in (alpha, beta, late)] == sorted(
        ids.index(str(task.pk)) for task in (alpha, beta, late)
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_cycle_creation_serialized_postgresql(project_setup):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL to validate concurrent locks")
    actor, project = project_setup
    a, b = [task_for(actor, project, name) for name in "AB"]
    barrier = Barrier(2)

    def create(left, right):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            save_dependency(actor=actor, predecessor=left, successor=right)
            return "created"
        except ValidationError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create, a, b), pool.submit(create, b, a)]
        assert sorted(f.result(timeout=30) for f in futures) == ["created", "rejected"]
    assert TaskDependency.objects.count() == 1


def test_rollup_reopen_and_unrelated_updates_do_not_change_groups(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Package", structure_type="PACKAGE")
    child = task_for(actor, project, "Child", parent=package)
    package.refresh_from_db()
    before = package.updated_at
    task_for(actor, project, "Independent")
    package.refresh_from_db()
    assert package.updated_at == before
    transition_task(actor=actor, task=child, action="done")
    transition_task(actor=actor, task=child, action="reopen", justification="Rework")
    package.refresh_from_db()
    assert package.status == "TODO"
    update_task(
        actor=actor,
        task=package,
        title="Revised delivery",
        start_date=package.start_date,
        due_date=package.due_date,
    )
    package.refresh_from_db()
    assert package.title == "Revised delivery"
    with pytest.raises(ValidationError, match="calculated"):
        update_task(actor=actor, task=package, due_date=package.due_date + timedelta(days=1))


def test_invalid_schedule_token_renders_conflict(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    response = client.post(reverse("management:project-schedule", args=[project.pk]), {"token": "invalid"})
    assert response.status_code == 409
    assert "simulation" in without_analysis_html(response.content.decode())


def test_cancelled_empty_package_stays_cancelled_in_workspace(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Cancelled delivery", structure_type="PACKAGE")
    transition_task(actor=actor, task=package, action="cancel", justification="Cancelled scope")
    row = next(row for row in workspace_data(project, actor)["tasks"] if row["id"] == str(package.pk))
    assert row["status"] == "CANCELLED"


def test_moving_task_refreshes_former_project_rollup(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    first = task_for(actor, project, "First", parent=package)
    last = task_for(
        actor, project, "Last", parent=package, due_date=timezone.localdate() + timedelta(days=10)
    )
    other = create_project(
        actor=actor,
        code="MOVE",
        title="Destination",
        description="Destination",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    update_task(actor=actor, task=last, project=other, parent=other.tasks.get(title="Main delivery"))
    package.refresh_from_db()
    assert package.due_date == first.due_date
    update_task(actor=actor, task=first, parent=project.tasks.get(title="Main delivery"))
    package.refresh_from_db()
    assert package.start_date is None and package.due_date is None


def test_schedule_simulation_cannot_move_an_active_project_dates(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Activity")
    with pytest.raises(ValidationError):
        simulate_schedule(
            actor=actor,
            project=project,
            changes={str(task.pk): {"start": task.start_date, "end": task.due_date}},
            project_dates={
                str(project.pk): {
                    "start": project.planned_start,
                    "end": project.planned_end + timedelta(days=9),
                }
            },
        )


def _api_delete(client, url, body):
    response = client.delete(url, body, content_type="application/json")
    if response.status_code == 409:
        token = response.json()["error"]["detail"]["token"]
        response = client.delete(url, {**body, "preview_token": token}, content_type="application/json")
    return response


def test_dependency_delete_uses_stored_endpoints_and_rejects_non_object_bodies(project_setup, client):
    actor, project = project_setup
    first = task_for(actor, project, "First")
    other = task_for(actor, project, "Other")
    successor = task_for(actor, project, "Successor")
    dependency = save_dependency(actor=actor, predecessor=first, successor=successor)
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/{dependency.pk}/"
    client.force_login(actor)
    assert client.delete(url, [], content_type="application/json").status_code == 400
    calendar = CalendarException.objects.create(project=project, date=project.planned_start, working=False)
    calendar_url = f"/api/v1/portfolio/projects/{project.pk}/calendar/{calendar.pk}/"
    assert client.delete(calendar_url, ["justification"], content_type="application/json").status_code == 400
    response = _api_delete(client, url, {"predecessor": str(other.pk), "lag": 7, "justification": "Unlink"})
    assert response.status_code == 204, response.content
    assert not TaskDependency.objects.filter(pk=dependency.pk).exists()
    metadata = project.activities.filter(event_type="DEPENDENCY_CHANGED").latest("created_at").metadata
    assert (metadata["predecessor"], metadata["lag"]) == (str(first.pk), 0)


def test_dependency_api_hides_whether_foreign_tasks_exist(project_setup, client, user_factory):
    actor, project = project_setup
    other = create_project(
        actor=actor,
        code="FOREIGN",
        title="Foreign",
        description="Foreign",
        manager=user_factory(),
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    foreign = task_for(actor, other, "Foreign successor")
    predecessor = task_for(actor, project, "Predecessor")
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/"
    client.force_login(actor)
    errors = [
        client.post(
            url,
            {"predecessor": str(predecessor.pk), "successor": str(pk), "justification": "Link"},
            content_type="application/json",
        )
        for pk in (foreign.pk, predecessor.project.pk)
    ]
    assert [response.status_code for response in errors] == [400, 400]
    assert all("successor" in response.json()["error"]["detail"] for response in errors)


@pytest.mark.locale("pt-br")
def test_project_tab_titles_are_translated(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    for tab, label in (("team", "Equipe"), ("history", "Histórico")):
        html = client.get(reverse("management:project-workspace", args=[project.pk, tab])).content.decode()
        assert f"<title>{project.code} · {label}" in html


def test_dates_and_estimated_hours_change_in_one_update(project_setup):
    from decimal import Decimal

    actor, project = project_setup
    task = task_for(actor, project, "Estimate and move")
    # The next working day: a weekend due date would move to a working day and fail on some calendar days.
    due = WorkCalendar(project).add(task.due_date, 1)
    updated = update_task(actor=actor, task=task, due_date=due, estimated_hours=Decimal("5.00"))
    assert (updated.due_date, updated.estimated_hours) == (due, Decimal("5.00"))
