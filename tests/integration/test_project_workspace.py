from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.models import Capability, Role, RoleAssignment
from tests.support.client import without_analysis, without_analysis_html
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
from tests.support.project_workspace import offered_transition as offered_transition
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import (
    CalendarException,
    Project,
    ProjectMember,
    Task,
    TaskDependency,
)
from work.project_queries import workspace_data
from work.project_services import (
    ProjectConflict,
    WorkCalendar,
    apply_schedule,
    create_baseline,
    decide_change,
    dependency_conflicts,
    move_card,
    save_resource,
    simulate_schedule,
)
from work.services import create_project, create_task, transition_project, transition_task, update_task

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


@pytest.mark.parametrize("disabled", [False, True])
def test_kanban_drag_controls_follow_task_availability(project_setup, client, disabled):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    task = task_for(actor, project, "Task on the board")
    if disabled:
        ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert task.title in body
    assert 'class="project-board-announcement" role="status"' in body
    for marker in ("data-card-handle", 'class="project-card-form"', 'class="project-card-actions"'):
        assert (marker in body) is not disabled


def test_read_only_project_creator_keeps_detail_access_without_membership(
    project_setup, client, user_factory
):
    from work.services import update_project

    actor, project = project_setup
    manager = user_factory(role=actor.role_assignments.get().role)
    project = update_project(actor=actor, project=project, manager=manager)
    project.tasks.filter(structure_type="PACKAGE", assignee=actor).update(assignee=project.manager)
    project.memberships.filter(user=actor).delete()
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.context["detailed"]
    assert not response.context["can_manage"]
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    assert "New Project Item" not in without_analysis_html(response.content.decode())


def test_kanban_execution_without_order_permission(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Run without ordering")
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
            "management.tasks.execute",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert "data-card-handle" in html
    assert offered_transition(html, "IN_PROGRESS")
    assert "Move to the end of the column</option>" not in html
    assert not response.context["rows"][0]["can_order"]
    moved = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]),
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"},
    )
    assert moved.status_code == 200


def test_team_link_uses_assignment_permission(project_setup, client):
    actor, project = project_setup
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "portfolio.projects.assign",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "team"]))
    assert response.status_code == 200
    assert reverse("management:project-edit", args=[project.pk]) in without_analysis_html(
        response.content.decode()
    )


@pytest.mark.parametrize("tab", [None, "work", "kanban", "gantt"])
def test_closed_project_hides_task_creation(project_setup, client, tab):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="CANCELLED", justification="End")
    client.force_login(actor)
    url = (
        reverse("management:project-workspace", args=[project.pk, tab])
        if tab
        else reverse("management:project-detail", args=[project.pk])
    )
    response = client.get(url)
    assert response.status_code == 200
    assert not response.context.get("can_create_task", False)
    assert reverse("management:project-task-create", args=[project.pk]) not in without_analysis_html(
        response.content.decode()
    )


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


def _hand_over_to_requester(change):
    """Changes are decided by someone other than their requester: record another requester."""
    from django.contrib.auth import get_user_model

    requester = get_user_model().objects.create(username=f"requester.{change.pk.hex[:8]}")
    type(change).objects.filter(pk=change.pk).update(created_by=requester)
    change.refresh_from_db()
    return requester


def test_change_approval_applies_concrete_scope_cost_and_preserves_baseline(project_setup):
    actor, project = project_setup
    delivery = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={
            "justification": "Need",
            "scope": "Initial scope",
            "sponsor": "Board",
            "success_criteria": "Acceptance",
        },
    )
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": "Service",
            "estimated": Decimal(100),
            "actual": Decimal(0),
        },
    )
    baseline = create_baseline(
        actor=actor, project=project, title="Original", justification="Initial approval"
    )
    snapshot = baseline.snapshot.copy()
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Expand",
            "justification": "Demand",
            "scope_impact": "Expansion",
            "schedule_impact": "No impact",
            "cost_impact": "Plus 50",
            "proposed_scope": "Expanded scope",
            "cost": cost,
            "proposed_estimated": Decimal(150),
        },
    )
    _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=True, justification="Approved")
    charter.refresh_from_db()
    cost.refresh_from_db()
    baseline.refresh_from_db()
    assert charter.scope == "Expanded scope"
    assert cost.estimated == 150
    assert baseline.snapshot == snapshot
    with pytest.raises(ValidationError):
        decide_change(actor=actor, change=change, approve=False, justification="Rejected")


def test_change_decision_notifies_requester(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Adjust scope",
            "justification": "Need",
            "scope_impact": "Small",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Revised scope",
        },
    )
    requester = _hand_over_to_requester(change)
    decide_change(actor=actor, change=change, approve=False, justification="No budget")
    assert Notification.objects.filter(
        recipient=requester, dedup_key=f"work:change:{change.pk}:decided"
    ).exists()


def test_project_reopen_requires_justification(project_setup):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    project.refresh_from_db()
    assert project.status == "COMPLETED"
    project = transition_project(
        actor=actor, project=project, target_status="ACTIVE", justification="Resumed due to new demand"
    )
    assert project.status == "ACTIVE"


def test_completing_project_rejects_pending_changes_and_notifies(project_setup):
    from core.models import Notification

    actor, project = project_setup
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Broaden scope",
            "justification": "Need",
            "scope_impact": "Medium",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Expanded scope",
        },
    )
    transition_project(actor=actor, project=project, target_status="COMPLETED")
    change.refresh_from_db()
    assert change.state == "REJECTED"
    assert change.decided_by_id == actor.pk
    assert change.decision_note == gettext("Rejected automatically: the project was completed.")
    assert Notification.objects.filter(recipient=actor, dedup_key=f"work:change:{change.pk}:decided").exists()


def test_project_change_rejects_effective_end_before_start(project_setup):
    actor, project = project_setup
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor,
            project=project,
            kind="changes",
            values={
                "title": "Invalid deadline",
                "justification": "Test",
                "scope_impact": "None",
                "schedule_impact": "Delay",
                "cost_impact": "None",
                "planned_start": project.planned_end,
                "planned_end": project.planned_start,
            },
        )


@pytest.mark.parametrize("tab", ["work", "kanban", "gantt", "team", "history", "management"])
def test_workspace_pages_and_api(project_setup, client, tab):
    actor, project = project_setup
    task_for(actor, project, "Prepare delivery")
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, tab]))
    assert response.status_code == 200
    api = client.get(f"/api/v1/portfolio/projects/{project.pk}/work/")
    assert api.status_code == 200
    assert any(row["title"] == "Prepare delivery" for row in api.json()["tasks"])


def test_workspace_summary_uses_filtered_leaves_and_excludes_finished_overdue(project_setup, client):
    actor, project = project_setup
    yesterday = timezone.localdate() - timedelta(days=1)
    package = task_for(actor, project, "Delivery", structure_type="PACKAGE", acceptance_criteria="Accepted")
    task_for(
        actor,
        project,
        "Pending portal",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
        priority="URGENT",
    )
    done = task_for(
        actor,
        project,
        "Portal delivered",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
    )
    transition_task(actor=actor, task=done, action="start")
    done.refresh_from_db()
    transition_task(actor=actor, task=done, action="done")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "kanban"])
    response = client.get(url)
    assert response.context["workspace_summary"] == {"total": 2, "done": 1, "overdue": 1, "blocked": 0}
    response = client.get(url, {"priority": "URGENT"})
    assert response.context["workspace_summary"] == {"total": 1, "done": 0, "overdue": 1, "blocked": 0}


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


@pytest.mark.parametrize("as_json", [False, True])
def test_card_move_preserves_workspace_filters(project_setup, client, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Filtered")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=Filtered&priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    assert response.status_code == (200 if as_json else 302)
    assert (response.json()["url"] if as_json else without_analysis(response.url)) == reverse(
        "management:project-workspace", args=[project.pk, "kanban"]
    ) + "?q=Filtered&priority=NORMAL"


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_rejected_card_move_keeps_board_context(project_setup, client, as_json, stale):
    actor, project = project_setup
    project.task_workflow["transitions"]["TODO"]["WAITING"] = "deny"
    project.save()
    task = task_for(actor, project, "Pending task")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=pending",
        {"version": "" if stale else task.updated_at.isoformat(), "action": "wait"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    message = "The card changed" if stale else "This transition is disabled"
    if as_json:
        assert response.status_code == (409 if stale else 400)
        assert message in response.json()["message"]
        assert not list(get_messages(response.wsgi_request))
    else:
        assert response.status_code == 302
        assert without_analysis(response.url).endswith("/kanban/?q=pending")
        assert message in without_analysis_html(client.get(without_analysis(response.url)).content.decode())
    task.refresh_from_db()
    assert task.status == "TODO"


@pytest.mark.parametrize("viewer", ["assignee", "project_manager", "manager", "member"])
def test_kanban_only_offers_authorized_actions(project_setup, client, user_factory, viewer):
    actor, project = project_setup
    task = task_for(actor, project, "Protected card")
    if viewer == "project_manager":
        assignee = user_factory(role=actor.role_assignments.get().role)
        ProjectMember.objects.create(project=project, user=assignee, added_by=actor)
        task.assignee = assignee
        task.save()
        user = actor
    elif viewer == "assignee":
        user = actor
    else:
        role = actor.role_assignments.get().role if viewer == "manager" else Role.VIEWER
        user = user_factory(role=role)
        ProjectMember.objects.create(project=project, user=user, added_by=actor)
    client.force_login(user)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert ("data-card-handle" in html) == (viewer != "member")
    assert offered_transition(html, "IN_PROGRESS") == (viewer in {"assignee", "project_manager"})
    assert offered_transition(html, "CANCELLED") == (viewer != "member")
    assert not offered_transition(html, "TODO")
    assert offered_transition(html, "WAITING") == (viewer in {"assignee", "project_manager"})
    if viewer == "member":
        assert 'class="project-card-form"' not in html
    task.refresh_from_db()
    assert task.status == "TODO"


def test_kanban_manager_can_move_member_card_through_execution(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    task = task_for(actor, project, "Managed execution")
    task.assignee = member
    task.save()
    client.force_login(actor)
    for action, status in [
        ("start", "IN_PROGRESS"),
        ("wait", "WAITING"),
        ("block", "BLOCKED"),
        ("start", "IN_PROGRESS"),
        ("done", "DONE"),
        ("reopen", "TODO"),
    ]:
        board = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
        assert offered_transition(without_analysis_html(board.content.decode()), status)
        response = client.post(
            reverse("management:project-card-move", args=[project.pk, task.pk]),
            {
                "version": task.updated_at.isoformat(),
                "action": action,
                "justification": "Update by the manager",
            },
            headers={"Accept": "application/json"},
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.status == status
        assert task.assignee_id == member.pk


@pytest.mark.parametrize(
    "permission,hidden_actions",
    [
        ("execute", {"start", "block", "done"}),
        ("delete", {"cancel"}),
    ],
)
def test_kanban_actions_respect_explicit_permissions(project_setup, client, permission, hidden_actions):
    actor, project = project_setup
    task_for(actor, project, "Granular permissions")
    actor.role_assignments.get().role.capabilities.remove(
        Capability.objects.get(pk=f"management.tasks.{permission}")
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    for action in {"start", "block", "done", "cancel"}:
        from work.task_workflow import ACTIONS

        assert offered_transition(without_analysis_html(response.content.decode()), ACTIONS[action]) == (
            action not in hidden_actions
        )


@pytest.mark.parametrize("as_json", [False, True])
def test_kanban_denied_move_returns_to_board_with_reason(project_setup, client, user_factory, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Sole assignee")
    manager = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=manager, added_by=actor)
    client.force_login(manager)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
        follow=True,
    )
    if as_json:
        assert response.status_code == 403
        assert (
            "Only the current person responsible or the project manager can perform this action."
            in response.json()["message"]
        )
    else:
        assert response.status_code == 200
        assert [(without_analysis(url), status) for url, status in response.redirect_chain] == [
            (reverse("management:project-workspace", args=[project.pk, "kanban"]) + "?priority=NORMAL", 302)
        ]
        assert (
            "Only the current person responsible or the project manager can perform this action."
            in without_analysis_html(response.content.decode())
        )
    task.refresh_from_db()
    assert task.status == "TODO"


def test_resource_forms_and_api_create(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    for kind in (
        "calendar",
        "charter",
        "stakeholders",
        "costs",
        "risks",
        "changes",
    ):
        assert (
            client.get(reverse("management:project-resource-create", args=[project.pk, kind])).status_code
            == 200
        )
        assert client.get(reverse("management:project-records", args=[project.pk, kind])).status_code == 200
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/stakeholders/",
        {"name": "API", "role": "User", "expectations": "Delivery"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["name"] == "API"
    response = client.post(
        reverse("management:project-resource-create", args=[project.pk, "stakeholders"]),
        {"name": "Form", "role": "User", "expectations": "Delivery"},
    )
    assert response.status_code == 302, response.content


def test_card_version_and_permission_enforcement(project_setup, client, user_factory):
    actor, project = project_setup
    task = task_for(actor, project, "Card")
    version = task.updated_at.isoformat()
    move_card(actor=actor, task=task, version=version, action="start")
    with pytest.raises(ProjectConflict):
        move_card(actor=actor, task=task, version=version, action="done")
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": version, "action": "done"},
        content_type="application/json",
    )
    assert response.status_code == 409
    task.refresh_from_db()
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": task.updated_at.isoformat().replace("+00:00", "Z")},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    outsider = user_factory()
    client.force_login(outsider)
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/work/").status_code in {403, 404}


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


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_card_moves_and_database_evidence_protection(project_setup):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL")
    from django.db import DatabaseError, transaction

    actor, project = project_setup
    task = task_for(actor, project, "Concurrency")
    version = task.updated_at.isoformat()
    barrier = Barrier(2)

    def move():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            move_card(actor=actor, task=task, version=version)
            return "moved"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(move), pool.submit(move)]
        assert sorted(f.result(timeout=30) for f in futures) == ["conflict", "moved"]
    baseline = create_baseline(actor=actor, project=project, title="Protected", justification="Control")
    with pytest.raises(DatabaseError), transaction.atomic():
        type(baseline).objects.filter(pk=baseline.pk).update(title="Tampered")


def test_invalid_resource_forms_return_errors_and_scope_is_enforced(project_setup, client, user_factory):
    actor, project = project_setup
    client.force_login(actor)
    for kind in ("stakeholders", "costs", "risks"):
        response = client.post(
            reverse("management:project-resource-create", args=[project.pk, kind]), {"title": "Incomplete"}
        )
        assert response.status_code == 200
        assert response.context["form"].errors
    other = user_factory()
    ProjectMember.objects.create(project=project, user=other, added_by=actor)
    client.force_login(other)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/calendar/",
        {"date": timezone.localdate().isoformat(), "working": False, "label": "Improper"},
        content_type="application/json",
    )
    assert response.status_code == 403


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


def test_task_changes_preserve_delivery_cost_links(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Delivery with cost", structure_type="PACKAGE")
    save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": package, "description": "Service", "estimated": Decimal(100)},
    )
    with pytest.raises(ValidationError, match="cost"):
        update_task(
            actor=actor,
            task=package,
            structure_type="ACTIVITY",
            parent=project.tasks.get(title="Main delivery"),
        )


def test_task_edit_form_uses_destination_project_parents(project_setup):
    from work.forms import TaskForm

    actor, project = project_setup
    task = task_for(actor, project, "Move")
    other = create_project(
        actor=actor,
        code="DEST",
        title="Destination",
        description="Destination",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    parent = task_for(actor, other, "Delivery", structure_type="PACKAGE")
    form = TaskForm(
        actor=actor,
        instance=task,
        data={"project": str(other.pk), "parent": str(parent.pk)},
    )
    assert form.fields["parent"].queryset.filter(pk=parent.pk).exists()


@pytest.mark.parametrize("transport", ["form", "api"])
def test_project_risk_create_and_edit_without_owner(project_setup, client, user_factory, transport):
    from work.models import ProjectRisk

    actor, project = project_setup
    other = user_factory()
    client.force_login(actor)
    values = {"title": "Delivery delay", "assessment": "High probability", "response": "Replan"}
    if transport == "form":
        values.update(probability=4, impact=5, status="OPEN")
        url = reverse("management:project-resource-create", args=[project.pk, "risks"])
        page = client.get(url)
        form = page.context["form"]
        assert "owner" not in form.fields
        assert "adjustment_reason" not in form.fields
        assert "ui-input" in form.fields["assessment"].widget.attrs["class"]
        assert "ui-select" in form.fields["institutional_risk"].widget.attrs["class"]
        assert "MANAGEMENT &gt; Risks" in without_analysis_html(page.content.decode())
        assert client.post(url, {}).context["form"].errors
        response = client.post(url, values)
        assert response.status_code == 302
    else:
        url = f"/api/v1/portfolio/projects/{project.pk}/risks/"
        response = client.post(url, values, content_type="application/json")
        assert response.status_code == 201, response.content
        assert response.json()["owner"] == actor.pk
    risk = ProjectRisk.objects.get(project=project)
    assert risk.owner == actor
    assert risk.exposure == (20 if transport == "form" else 9)
    values.update(title="Revised delay", owner=other.pk)
    if transport == "form":
        response = client.post(
            reverse("management:project-resource-edit", args=[project.pk, "risks", risk.pk]), values
        )
        assert response.status_code == 302
    else:
        response = client.patch(f"{url}{risk.pk}/", values, content_type="application/json")
        assert response.status_code == 200, response.content
        assert response.json()["owner"] == actor.pk
    risk.refresh_from_db()
    assert risk.title == "Revised delay"
    assert risk.owner_id == actor.pk


@pytest.mark.parametrize(
    "approach,role",
    [
        ("TRADITIONAL", "PROJECT_MANAGER"),
        ("SCRUM", "SCRUM_MASTER"),
        ("SCRUM", "TECHNICAL_LEAD"),
    ],
)
def test_project_risk_follows_current_manager(project_setup, user_factory, approach, role):
    from work.models import ProjectRisk
    from work.project_serializers import RECORD_SERIALIZERS

    actor, project = project_setup
    replacement = user_factory(role="ADMIN")
    product_manager = user_factory(role="ADMIN")
    project.approach, project.manager_role = approach, role
    from tests.support.planning_helpers import link_project_product

    link_project_product(project, product_manager)
    project.save()
    risk = save_resource(
        actor=actor,
        project=project,
        kind="risks",
        values={
            "title": "Delay",
            "assessment": "High",
            "response": "Mitigate",
            "owner": product_manager,
        },
    )
    assert risk.owner == actor
    project.manager = replacement
    project.save()
    risk = ProjectRisk.objects.get(pk=risk.pk)
    assert risk.owner == replacement
    assert RECORD_SERIALIZERS["risks"](risk).data["owner"] == replacement.pk


def test_project_risk_institutional_reference_permissions(project_setup, unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from tests.support.risk_governance import create_risk
    from work.project_forms import record_form

    actor, project = project_setup
    institutional = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    values = {
        "title": "Delay",
        "assessment": "High",
        "response": "Mitigate",
        "institutional_risk": institutional,
    }
    governance_assignment = RoleAssignment.objects.create(
        user=actor,
        role=Role.GOVERNANCE_MANAGER,
    )
    risk = save_resource(actor=actor, project=project, kind="risks", values=values)
    assert risk.institutional_risk == institutional
    governance_assignment.delete()
    restricted = actor
    form = record_form("risks", actor=restricted, project=project)
    assert institutional not in form.fields["institutional_risk"].queryset
    with pytest.raises(PermissionDenied, match="Organizational reference"):
        save_resource(actor=restricted, project=project, kind="risks", values=values)


@pytest.mark.parametrize("approach", ["TRADITIONAL", "SCRUM"])
def test_scope_separates_deliverables_from_schedule(project_setup, client, approach):
    actor, project = project_setup
    project.approach = approach
    project.manager_role = "SCRUM_MASTER" if approach == "SCRUM" else "PROJECT_MANAGER"
    project.save(update_fields=["approach", "manager_role"])
    delivery = update_task(
        actor=actor, task=project.tasks.get(title="Main delivery"), title="System deployed"
    )
    package = task_for(
        actor, project, "Staging environment approved", structure_type="PACKAGE", parent=delivery
    )
    activity = task_for(actor, project, "Configure environment", parent=package)
    child = task_for(actor, project, "Configure access", parent=activity)
    milestone = task_for(
        actor,
        project,
        "Staging completed",
        structure_type="MILESTONE",
        parent=package,
        due_date=timezone.localdate(),
    )
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "work"])
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["scope_rows"] == []
    scope = client.get(reverse("management:project-workspace", args=[project.pk, "management"])).context[
        "scope_rows"
    ]
    execution = response.context["execution_rows"]
    assert [(row["id"], row["structure_label"]) for row in scope] == [
        (str(delivery.pk), "Delivery/Phase"),
        (str(package.pk), "Work Package"),
    ]
    by_id = {row["id"]: row for row in execution}
    assert set(by_id) == {str(activity.pk), str(child.pk), str(milestone.pk)}
    assert by_id[str(activity.pk)]["structure_label"] == "Task"
    assert by_id[str(activity.pk)]["ancestors"] == ""
    assert by_id[str(activity.pk)]["depth"] == 0
    assert by_id[str(activity.pk)]["parent_title"] == package.title
    assert by_id[str(child.pk)]["structure_label"] == "Subtask"
    assert by_id[str(child.pk)]["ancestors"] == str(activity.pk)
    assert by_id[str(child.pk)]["depth"] == 1
    assert by_id[str(milestone.pk)]["structure_label"] == "Milestone"
    html = without_analysis_html(response.content.decode())
    assert 'aria-label="Analytical Project Structure"' not in html
    assert activity.title in html and milestone.title in html
    eap_url = reverse("management:project-workspace", args=[project.pk, "management"])
    assert ">EAP</a>" not in html
    response = client.get(eap_url)
    assert response.status_code == 200
    eap_html = without_analysis_html(response.content.decode())
    assert 'aria-current="page" href="' + eap_url + '">Management</a>' in eap_html
    assert 'aria-label="Tasks and milestones"' not in eap_html
    eap = eap_html.split('aria-label="Analytical Project Structure"')[1].split("</section>")[0]
    assert delivery.title in eap and package.title in eap
    assert activity.title not in eap and milestone.title not in eap
    edit_url = reverse("management:task-edit", args=[package.pk])
    assert edit_url in eap
    overview = client.get(reverse("management:project-detail", args=[project.pk]))
    assert overview.status_code == 200
    overview_html = without_analysis_html(overview.content.decode())
    readonly_eap = overview_html.split('aria-label="Analytical Project Structure"')[1].split("</section>")[0]
    assert delivery.title in readonly_eap and package.title in readonly_eap
    assert activity.title not in readonly_eap and milestone.title not in readonly_eap
    assert "<a " not in readonly_eap and "<form" not in readonly_eap
    assert "project-scope-actions" not in readonly_eap
    assert "<h2>Tasks</h2>" not in overview_html
    gantt_url = reverse("management:project-workspace", args=[project.pk, "gantt"])
    assert f'href="{gantt_url}">Gantt</a>' in html
    # Filtering a delivery includes its entire decomposition, without changing its classification.
    response = client.get(url, {"delivery": str(delivery.pk)})
    assert response.context["scope_rows"] == []
    assert len(response.context["execution_rows"]) == 3
    response = client.get(url, {"q": delivery.title})
    assert response.context["scope_rows"] == []
    assert response.context["execution_rows"] == []


def test_scope_row_marks_delivery_by_structure_role_in_pt_and_en(project_setup, client):
    from core.models import UserIdentity

    actor, project = project_setup
    delivery = project.tasks.get(title="Main delivery")
    task_for(actor, project, "Support package", structure_type="PACKAGE")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "management"])
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row

    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    html = client.get(url).content.decode()
    delivery_row = html.split(f'data-hierarchy-row="{delivery.pk}"', 1)[1].split("</tr>", 1)[0]
    assert 'class="project-scope-delivery"' in delivery_row
    assert "Delivery/Phase" in delivery_row


def test_optional_package_costs_can_be_created_edited_and_viewed_from_scope(project_setup, client):
    actor, project = project_setup
    package = task_for(actor, project, "Package with budget", structure_type="PACKAGE")
    empty = task_for(actor, project, "Package without budget", structure_type="PACKAGE")
    client.force_login(actor)
    workspace_url = reverse("management:project-workspace", args=[project.pk, "management"])
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    response = client.get(workspace_url)
    assert "No registered costs" in without_analysis_html(response.content.decode())
    assert f"{create_url}?delivery={package.pk}" in without_analysis_html(response.content.decode())
    form = client.get(create_url, {"delivery": package.pk}).context["form"]
    assert form["delivery"].value() == package.pk
    assert "adjustment_reason" not in form.fields
    values = {"delivery": str(package.pk), "description": "Licenses", "estimated": "1200.50", "actual": "0"}
    response = client.post(create_url, values)
    assert response.status_code == 302
    assert without_analysis(response.url) == f"{list_url}?delivery={package.pk}"
    cost = package.costs.get()
    edit_url = reverse("management:project-resource-edit", args=[project.pk, "costs", cost.pk])
    assert client.post(edit_url, {**values, "actual": "350.25"}).status_code == 302
    assert (
        client.post(
            create_url, {**values, "description": "Support", "estimated": "200", "actual": "50"}
        ).status_code
        == 302
    )
    response = client.get(workspace_url)
    rows = {row["id"]: row for row in response.context["scope_rows"]}
    assert rows[str(package.pk)]["costs"]["estimated"] == Decimal("1400.50")
    assert rows[str(package.pk)]["costs"]["actual"] == Decimal("400.25")
    assert rows[str(empty.pk)]["costs"] is None
    assert not empty.costs.exists()
    response = client.get(list_url, {"delivery": empty.pk})
    assert response.context["records"] == []
    assert client.get(list_url, {"delivery": package.pk}).context["records"]
    response = client.post(create_url, {**values, "estimated": "-1"})
    assert "estimated" in response.context["form"].errors
    assert package.costs.count() == 2


def test_cost_package_selection_rejects_invalid_activity_and_foreign_project(project_setup, client):
    actor, project = project_setup
    activity = task_for(actor, project, "Task")
    other = create_project(
        actor=actor,
        code="OTHER-COST",
        title="Other project",
        description="Project to validate cost isolation.",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    foreign = task_for(actor, other, "Package from another project", structure_type="PACKAGE")
    client.force_login(actor)
    create_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    list_url = reverse("management:project-records", args=[project.pk, "costs"])
    for invalid in ("invalid", str(activity.pk), str(foreign.pk)):
        assert client.get(create_url, {"delivery": invalid}).status_code == 404
        assert client.get(list_url, {"delivery": invalid}).status_code == 404
    for invalid in (activity, foreign):
        response = client.post(
            create_url,
            {
                "delivery": str(invalid.pk),
                "description": "Invalid",
                "estimated": "100",
                "actual": "0",
            },
        )
        assert "delivery" in response.context["form"].errors
    assert not project.costs.exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_partial_and_direct_page(project_setup, client, view):
    actor, project = project_setup
    task = task_for(actor, project, "Details in the workspace")
    client.force_login(actor)
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert direct.status_code == partial.status_code == 200
    assert b"management-shell" in direct.content
    assert b"data-project-task-content" not in direct.content
    assert b"management-shell" not in partial.content
    assert b"data-project-task-content" in partial.content
    assert "X-Project-Dialog" in partial.headers["Vary"]


def test_task_dialog_edit_validation_and_save(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Before editing")
    client.force_login(actor)
    url = reverse("management:task-edit", args=[task.pk])
    response = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    form = response.context["form"]
    values = {field.name: field.value() if field.value() is not None else "" for field in form}
    values["title"] = ""
    invalid = client.post(url, values, HTTP_X_PROJECT_DIALOG="1")
    assert invalid.status_code == 200
    assert b"data-form-invalid" in invalid.content
    task.refresh_from_db()
    assert task.title == "Before editing"
    values["title"] = "After editing"
    saved = client.post(url, values, HTTP_X_PROJECT_DIALOG="1", follow=True)
    assert saved.status_code == 200
    assert b"data-project-task-content" in saved.content
    assert b"data-form-invalid" not in saved.content
    task.refresh_from_db()
    assert task.title == values["title"]


def test_task_dialog_actions_return_partial_errors(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Dialog action")
    client.force_login(actor)
    invalid = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": ""},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in invalid.content
    assert b"ui-alert-danger" in invalid.content
    saved = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": "Workspace comment"},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in saved.content
    assert task.comments.filter(body="Workspace comment").exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_keeps_access_checks(project_setup, client, user_factory, view):
    actor, project = project_setup
    task = task_for(actor, project, "Private task")
    client.force_login(user_factory())
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert partial.status_code == direct.status_code
    assert partial.status_code in {403, 404}
    assert b"data-project-task-content" not in partial.content


def test_cancelled_project_is_read_only_and_closes_pending_work(project_setup, user_factory):
    from work.services import add_project_member, update_project

    actor, project = project_setup
    package = task_for(actor, project, "Empty delivery", structure_type="PACKAGE")
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Broaden scope",
            "justification": "Need",
            "scope_impact": "Medium",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Expanded scope",
        },
    )
    project = transition_project(
        actor=actor, project=project, target_status="CANCELLED", justification="No funds"
    )
    change.refresh_from_db()
    package.refresh_from_db()
    assert change.state == "REJECTED"
    assert package.status == "CANCELLED"
    assert package.activities.filter(event_type="STATUS_CHANGED").exists()
    with pytest.raises(ValidationError, match="only allow consultation"):
        update_project(actor=actor, project=project, title="Other")
    with pytest.raises(ValidationError, match="only allow consultation"):
        add_project_member(actor=actor, project=project, user=user_factory(role=None), unit=project.unit)


def test_closed_linked_project_is_an_anchor_and_can_be_unlinked(project_setup):
    actor, project = project_setup
    other = create_project(
        actor=actor,
        code="ANCORA",
        title="Closed project",
        description="Closed project",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    a = task_for(actor, other, "Predecessor")
    b = task_for(actor, project, "Successor")
    dependency = save_dependency(actor=actor, predecessor=a, successor=b)
    transition_task(actor=actor, task=a, action="cancel", justification="Out of scope")
    transition_project(actor=actor, project=other, target_status="CANCELLED", justification="Closed")
    assert simulate_schedule(actor=actor, project=project, changes={})["conflicts"] == []
    save_dependency(
        actor=actor,
        predecessor=a,
        successor=b,
        instance=dependency,
        remove=True,
        justification="Source project closed",
    )
    assert not TaskDependency.objects.filter(pk=dependency.pk).exists()


def test_project_risks_list_by_exposure_with_their_owner(project_setup, client):
    from work.models import ProjectRisk

    actor, project = project_setup
    low = ProjectRisk.objects.create(project=project, title="Low", probability=1, impact=2, response="Watch")
    high = ProjectRisk.objects.create(project=project, title="High", probability=5, impact=4, response="Act")
    closed = ProjectRisk.objects.create(
        project=project, title="Closed", probability=5, impact=5, response="Done", status="CLOSED"
    )
    client.force_login(actor)
    page = client.get(reverse("management:project-records", args=[project.pk, "risks"]))
    assert [obj for obj, _values in page.context["records"]] == [high, low, closed]
    values = dict(page.context["records"][0][1])
    assert 20 in values.values()
    assert high.owner == project.manager


def test_project_risk_owner_must_be_an_active_member(project_setup, client, user_factory):
    actor, project = project_setup
    outsider = user_factory()
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/risks/",
        {"title": "x", "response": "y", "risk_owner": outsider.pk},
        content_type="application/json",
    )
    assert response.status_code == 400


def test_active_project_baseline_changes_only_through_a_decided_request(project_setup, user_factory):
    from work.models import ProjectMember
    from work.project_services import decide_change, save_resource
    from work.services import update_project

    actor, project = project_setup
    assert project.status == "ACTIVE"
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, planned_end=project.planned_end + timedelta(days=30))
    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "N", "scope": "Initial", "sponsor": "Board", "success_criteria": "OK"},
    )
    with pytest.raises(ValidationError):
        save_resource(
            actor=actor, project=project, kind="charter", instance=charter, values={"scope": "Wider"}
        )

    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    change = save_resource(
        actor=member,
        project=project,
        kind="changes",
        values={
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    with pytest.raises(PermissionDenied):
        decide_change(actor=member, change=change, approve=True, justification="Self")
    decide_change(actor=actor, change=change, approve=True, justification="Agreed")
    charter.refresh_from_db()
    assert charter.scope == "Wider"


def _change_request(actor, project, **values):
    return save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Move the finish",
            "justification": "Demand",
            "scope_impact": "None",
            "schedule_impact": "Later",
            "cost_impact": "None",
            **values,
        },
    )


def test_portfolio_approver_applies_a_date_change(project_setup, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=["portfolio.projects.read", "portfolio.projects.approve", "management.tasks.read"]
        )
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    # A team member who approves, but doesn't manage the project; the schedule preview needs task access.
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    target = project.planned_end + timedelta(days=30)
    change = _change_request(actor, project, planned_end=target)
    decide_change(actor=approver, change=change, approve=True, justification="Agreed")
    project.refresh_from_db()
    assert project.planned_end == target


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


def test_members_request_changes_and_only_deciders_see_decision_buttons(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory()
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    client.force_login(member)
    records = reverse("management:project-records", args=[project.pk, "changes"])
    create = reverse("management:project-resource-create", args=[project.pk, "changes"])
    assert create in client.get(records).content.decode()
    response = client.post(
        create,
        {
            "title": "Wider scope",
            "justification": "Demand",
            "scope_impact": "More",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Wider",
        },
    )
    assert response.status_code == 302
    assert 'value="approve"' not in client.get(records).content.decode()
    client.force_login(actor)
    assert 'value="approve"' in client.get(records).content.decode()
    _change_request(actor, project, proposed_scope="Narrower")
    assert client.get(records).content.decode().count('value="approve"') == 1


def test_approver_without_schedule_access_gets_a_message_not_a_403(project_setup, client, user_factory):
    from core.models import AccessRole

    actor, project = project_setup
    # A dependency on another team's project the approver doesn't manage or see.
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Other",
        description="Other",
        manager=user_factory(),
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    ProjectMember.objects.create(project=other, user=actor, added_by=actor)
    save_dependency(
        actor=actor,
        predecessor=task_for(actor, other, "Secret"),
        successor=task_for(actor, project, "Activity"),
    )
    role = AccessRole.objects.create(code="TEST_PROJECT_APPROVER", name="Project approver")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.approve"])
    )
    approver = user_factory()
    RoleAssignment.objects.create(user=approver, role=role, unit=project.unit)
    ProjectMember.objects.create(project=project, user=approver, added_by=actor)
    change = _change_request(actor, project, planned_end=project.planned_end + timedelta(days=30))
    client.force_login(approver)
    response = client.post(
        reverse("management:project-record-action", args=[project.pk, "changes", change.pk]),
        {"action": "approve", "justification": "Agreed"},
    )
    assert response.status_code == 302
    assert [m.level_tag for m in get_messages(response.wsgi_request)] == ["error"]
    change.refresh_from_db()
    assert change.state == "PENDING"


def _api_delete(client, url, body):
    response = client.delete(url, body, content_type="application/json")
    if response.status_code == 409:
        token = response.json()["error"]["detail"]["token"]
        response = client.delete(url, {**body, "preview_token": token}, content_type="application/json")
    return response


def test_cost_api_hides_costs_of_restricted_deliveries(project_setup, client, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, CapabilityCode

    actor, project = project_setup
    package = task_for(actor, project, "Budgeted package", structure_type="PACKAGE")
    cost = save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={"delivery": package, "description": "Licenses", "estimated": Decimal("0"), "actual": 0},
    )
    role = AccessRole.objects.create(code="TEST_PROJECT_READER", name="Project reader")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE))
    )
    viewer = user_factory(role=role)
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/costs/"
    client.force_login(actor)
    assert [row["id"] for row in client.get(url).json()] == [str(cost.pk)]
    client.force_login(viewer)
    response = client.get(url)
    assert response.status_code == 200, response.content
    assert response.json() == []
    assert (
        client.patch(f"{url}{cost.pk}/", {"description": "Leak"}, content_type="application/json").status_code
        == 404
    )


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


def test_active_cost_baseline_locks_delivery_and_cancelled_tasks_reject_new_links(project_setup):
    actor, project = project_setup
    first, second = [task_for(actor, project, title, structure_type="PACKAGE") for title in ("P1", "P2")]
    values = {"delivery": first, "description": "Service", "estimated": Decimal(100), "actual": Decimal(0)}
    cost = save_resource(actor=actor, project=project, kind="costs", values=values)
    with pytest.raises(ValidationError) as error:
        save_resource(actor=actor, project=project, kind="costs", instance=cost, values={"delivery": second})
    assert "delivery" in error.value.message_dict
    a, b = task_for(actor, project, "A"), task_for(actor, project, "B")
    transition_task(actor=actor, task=a, action="cancel", justification="Cancelled")
    with pytest.raises(ValidationError, match="cancelled tasks"):
        save_dependency(actor=actor, predecessor=a, successor=b)


def test_closed_project_rejects_card_reorder_and_terminal_tasks_do_not_pin_its_start(project_setup):
    actor, project = project_setup
    early = task_for(actor, project, "Early", start_date=project.planned_start)
    Task.objects.filter(pk=early.pk).update(scheduling_mode="MANUAL")
    later = {
        str(project.pk): {"start": project.planned_start + timedelta(days=7), "end": project.planned_end}
    }

    def start_conflicts():
        from work.project_services import calculate_schedule, schedule_dependencies, schedule_tasks

        _, conflicts, _ = calculate_schedule(
            projects=[project],
            tasks=schedule_tasks([project]),
            dependencies=schedule_dependencies([project]),
            changes={},
            project_dates=later,
        )
        return [conflict for conflict in conflicts if "precede the project start" in conflict]

    assert start_conflicts()
    early = transition_task(actor=actor, task=early, action="cancel", justification="Dropped")
    assert not start_conflicts()
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    early.refresh_from_db()
    with pytest.raises(ValidationError, match="Closed projects"):
        move_card(actor=actor, task=early, version=early.updated_at.isoformat())


def test_wip_limit_warns_on_moves_over_the_limit(project_setup):
    actor, project = project_setup
    Project.objects.filter(pk=project.pk).update(kanban_enabled=True, kanban_wip_limits={"IN_PROGRESS": 1})
    first, second = task_for(actor, project, "First"), task_for(actor, project, "Second")
    moved = move_card(
        actor=actor, task=first, version=first.updated_at.isoformat(), target_status="IN_PROGRESS"
    )
    assert not moved.transition_warnings
    moved = move_card(
        actor=actor, task=second, version=second.updated_at.isoformat(), target_status="IN_PROGRESS"
    )
    assert "over its WIP limit of 1" in " ".join(moved.transition_warnings)
    project.kanban_wip_limits = {"DONE": 3}
    with pytest.raises(ValidationError):
        project.clean()
