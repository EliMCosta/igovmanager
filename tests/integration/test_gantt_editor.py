from datetime import date, timedelta

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tests.support.gantt_editor import project_setup as _fixture_project_setup
from tests.support.gantt_editor import review as review
from tests.support.gantt_editor import working as working
from tests.support.project_workspace import make_project_setup as make_project_setup
from tests.support.project_workspace import task_for as task_for
from work.gantt_services import apply_gantt, editor_data
from work.models import Task, TaskDependency
from work.project_services import ProjectConflict, WorkCalendar
from work.services import update_project, update_task

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def test_recalculation_without_changes_confirms_schedule_without_changing_tasks(project_setup):
    actor, project = project_setup
    day = date.fromisoformat(working(project))
    task = task_for(
        actor, project, "Current schedule", start_date=day, due_date=day, scheduling_mode="MANUAL"
    )
    type(project).objects.filter(pk=project.pk).update(schedule_needs_recalculation=True)
    project.refresh_from_db()
    before = editor_data(actor=actor, project=project)
    result = review(actor, project, [{"type": "recalculate", "ref": str(project.pk)}])
    assert result["changes"] == []
    assert result["conflicts"] == []
    project.refresh_from_db()
    task.refresh_from_db()
    assert not project.schedule_needs_recalculation
    assert (task.start_date, task.due_date) == (day, day)
    assert result["version"] != before["version"]
    assert result["version"] == editor_data(actor=actor, project=project)["version"]


def test_editor_assignment_choices_follow_executor_unit(
    project_setup, user_factory, client, unit, other_unit
):
    from django.urls import reverse

    from core.models import AccessRole, Capability, RoleAssignment
    from work.models import ProjectMember
    from work.services import create_project

    actor, original = project_setup
    other_unit.parent = unit
    other_unit.save()
    project = create_project(
        actor=actor,
        code="CROSS-UNIT-GANTT",
        title="Cross-unit project",
        description="The team works in two units",
        manager=actor,
        unit=unit,
        planned_start=original.planned_start,
        planned_end=original.planned_end,
    )
    role = actor.role_assignments.get().role
    lead_member = user_factory(role=role, unit=unit)
    executor = user_factory(role=role, unit=other_unit)
    for person, member_unit in ((lead_member, unit), (executor, other_unit)):
        ProjectMember.objects.create(project=project, user=person, unit=member_unit, added_by=actor)
    task = task_for(actor, project, "Work in the executor unit", unit=other_unit)
    package = task_for(actor, project, "Executor package", structure_type="PACKAGE", unit=other_unit)
    specialist = AccessRole.objects.create(code="GANTT_SPECIALIST", name="Specialist")
    RoleAssignment.objects.create(user=actor, role=specialist)
    RoleAssignment.objects.create(user=executor, role=specialist, unit=unit)
    role_task = task_for(actor, project, "Specialist work", unit=other_unit, required_role=specialist)
    permission = Capability.objects.get(code="portfolio.products.read")
    reviewer = AccessRole.objects.create(code="GANTT_REVIEWER", name="Reviewer")
    reviewer.capabilities.add(permission)
    RoleAssignment.objects.create(user=actor, role=reviewer)
    cap_task = task_for(actor, project, "Product work", unit=other_unit, required_capability=permission)

    client.force_login(actor)
    response = client.get(reverse("project-gantt-data", args=[project.pk]))
    assert response.status_code == 200
    data = response.json()
    row = next(row for row in data["tasks"] if row["id"] == str(task.pk))
    assert row["capabilities"]["assign"]
    assert {user["id"] for user in data["users"]} == {actor.pk, lead_member.pk}
    assert {user["id"] for user in data["users_by_unit"][row["unit"]]} == {actor.pk, executor.pk}

    def owners(payload, item):
        row = next(row for row in payload["tasks"] if row["id"] == str(item.pk))
        return {user["id"] for user in payload["assignment_groups"][row["assignment_group"]]}

    assert owners(data, package) == {actor.pk, lead_member.pk, executor.pk}
    assert owners(data, role_task) == {actor.pk}  # The specialist role at a parent unit does not qualify.
    assert owners(data, cap_task) == {actor.pk}

    RoleAssignment.objects.create(user=executor, role=specialist, unit=other_unit)
    RoleAssignment.objects.create(user=executor, role=reviewer, unit=unit)
    data = client.get(reverse("project-gantt-data", args=[project.pk])).json()
    assert owners(data, role_task) == {actor.pk, executor.pk}
    assert owners(data, cap_task) == {actor.pk, executor.pk}  # Required read access reaches descendants.
    expected = [(task, executor), (package, lead_member), (role_task, executor), (cap_task, executor)]
    result = review(
        actor,
        project,
        [{"type": "assign", "ref": str(item.pk), "assignee": owner.pk} for item, owner in expected],
    )
    assert not result["conflicts"]
    apply_gantt(actor=actor, project=project, token=result["token"])
    for item, owner in expected:
        item.refresh_from_db()
        assert item.assignee_id == owner.pk


def test_editor_assignment_queries_stay_constant_across_units(project_setup, user_factory, unit, other_unit):
    from work.models import ProjectMember

    actor, project = project_setup
    role = actor.role_assignments.get().role
    for team_unit in (unit, other_unit):
        member = user_factory(role=role, unit=team_unit)
        ProjectMember.objects.create(project=project, user=member, unit=team_unit, added_by=actor)
    task_for(actor, project, "First activity", unit=unit)
    second = task_for(actor, project, "Second activity", unit=unit)
    editor_data(actor=actor, project=project)  # Warm related objects on the shared project instance.
    with CaptureQueriesContext(connection) as before:
        original = editor_data(actor=actor, project=project)
    Task.objects.filter(pk=second.pk).update(unit=other_unit)
    with CaptureQueriesContext(connection) as after:
        expanded = editor_data(actor=actor, project=project)
    assert str(other_unit.pk) not in original["users_by_unit"]
    assert member.pk in {user["id"] for user in expanded["users_by_unit"][str(other_unit.pk)]}
    assert len(after) == len(before)


@pytest.mark.parametrize("permission", ["create", "reassign"])
def test_preview_rejects_missing_operation_permission(project_setup, permission):
    actor, project = project_setup
    task = task_for(actor, project, "Specific permission")
    actor.role_assignments.get().role.capabilities.remove(f"management.tasks.{permission}")
    operation = (
        {
            "type": "create",
            "ref": "new:denied",
            "title": "No permission",
            "structure_type": "ACTIVITY",
            "start": working(project),
            "end": working(project),
            "assignee": actor.pk,
        }
        if permission == "create"
        else {"type": "assign", "ref": str(task.pk), "assignee": actor.pk}
    )
    data = editor_data(actor=actor, project=project)
    if permission == "create":
        assert not data["can_create"]
    else:
        assert not data["tasks"][0]["capabilities"]["assign"]
    with pytest.raises(PermissionDenied):
        review(actor, project, [operation])


def test_gantt_execution_does_not_require_task_update_permission(project_setup, user_factory):
    from work.models import ProjectMember

    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    task = task_for(actor, project, "Manager execution")
    task.assignee = member
    task.save()
    actor.role_assignments.get().role.capabilities.remove("management.tasks.update")
    data = editor_data(actor=actor, project=project)
    permissions = next(row for row in data["tasks"] if row["id"] == str(task.pk))["capabilities"]
    assert permissions["execute"]
    assert permissions["dependencies"]
    assert not permissions["manage"]
    assert "start" in permissions["actions"]
    result = review(actor, project, [{"type": "transition", "ref": str(task.pk), "action": "start"}])
    assert not result["conflicts"]
    apply_gantt(actor=actor, project=project, token=result["token"])
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS"
    assert task.assignee_id == member.pk


def test_mixed_batch_preview_is_read_only_and_apply_is_atomic(project_setup):
    actor, project = project_setup
    day = working(project)
    original = task_for(
        actor, project, "Original", start_date=date.fromisoformat(day), due_date=date.fromisoformat(day)
    )
    operations = [
        {"type": "update", "ref": str(original.pk), "title": "Changed"},
        {
            "type": "create",
            "ref": "new:one",
            "title": "New",
            "structure_type": "ACTIVITY",
            "start": day,
            "end": day,
            "assignee": actor.pk,
        },
        {
            "type": "dependency",
            "ref": "link:one",
            "predecessor": str(original.pk),
            "successor": "new:one",
            "lag": 0,
        },
    ]
    with CaptureQueriesContext(connection) as queries:
        result = review(actor, project, operations)
    assert not result["conflicts"]
    assert result["token"]
    assert not any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)
    original.refresh_from_db()
    assert original.title == "Original"
    assert not Task.objects.filter(title="New").exists()
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    original.refresh_from_db()
    assert original.title == "Changed"
    new = Task.objects.get(pk=applied["ids"]["new:one"])
    assert new.start_date > original.due_date
    assert TaskDependency.objects.filter(predecessor=original, successor=new).exists()
    with pytest.raises(ProjectConflict):
        apply_gantt(actor=actor, project=project, token=result["token"])


def test_conflicts_and_concurrent_edit_preserve_data(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Original")
    result = review(actor, project, [{"type": "update", "ref": str(task.pk), "title": "Pending"}])
    update_task(actor=actor, task=task, title="Concurrent")
    with pytest.raises(ProjectConflict):
        apply_gantt(actor=actor, project=project, token=result["token"])
    task.refresh_from_db()
    assert task.title == "Concurrent"
    bad = review(
        actor, project, [{"type": "dates", "ref": str(task.pk), "start": "2000-01-03", "end": "2000-01-04"}]
    )
    assert bad["conflicts"] and bad["token"] is None


def test_ordered_create_assign_start_and_fixed_dates(project_setup):
    actor, project = project_setup
    day = working(project)
    ops = [
        {
            "type": "create",
            "ref": "new:one",
            "title": "New",
            "structure_type": "ACTIVITY",
            "start": day,
            "end": day,
            "assignee": actor.pk,
        },
        {"type": "assign", "ref": "new:one", "assignee": actor.pk},
        {"type": "transition", "ref": "new:one", "action": "start"},
    ]
    result = review(actor, project, ops)
    assert not result["conflicts"]
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    task = Task.objects.get(pk=applied["ids"]["new:one"])
    assert task.status == "IN_PROGRESS"
    bad = review(actor, project, [{"type": "dates", "ref": str(task.pk), "start": day, "end": day}])
    assert bad["conflicts"]


def test_invalid_token_and_other_actor(project_setup, user_factory):
    actor, project = project_setup
    task = task_for(actor, project, "Original")
    result = review(actor, project, [{"type": "update", "ref": str(task.pk), "title": "Other"}])
    with pytest.raises(ProjectConflict):
        apply_gantt(actor=actor, project=project, token="invalid")
    with pytest.raises(PermissionDenied):
        apply_gantt(actor=user_factory(role="ADMIN"), project=project, token=result["token"])


def test_rollback_includes_audit_and_notifications(project_setup, monkeypatch):
    from django.core.exceptions import ValidationError

    from core.models import BackgroundJob, Notification
    from work import gantt_services

    actor, project = project_setup
    first = task_for(actor, project, "First")
    second = task_for(actor, project, "Second")
    result = review(
        actor,
        project,
        [
            {"type": "update", "ref": str(first.pk), "title": "Pending"},
            {"type": "assign", "ref": str(second.pk), "assignee": actor.pk},
        ],
    )
    counts = (
        project.activities.count(),
        first.activities.count(),
        Notification.objects.count(),
        BackgroundJob.objects.count(),
    )

    def reject(**kwargs):
        raise ValidationError("Assignee unavailable")

    monkeypatch.setattr(gantt_services, "assign_task", reject)
    with pytest.raises(ValidationError):
        apply_gantt(actor=actor, project=project, token=result["token"])
    first.refresh_from_db()
    assert first.title == "First"
    assert counts == (
        project.activities.count(),
        first.activities.count(),
        Notification.objects.count(),
        BackgroundJob.objects.count(),
    )


def test_dependency_cycles_removal_and_grouping_in_order(project_setup):
    actor, project = project_setup
    day = date.fromisoformat(working(project))
    first = task_for(actor, project, "First", start_date=day, due_date=day)
    second = task_for(actor, project, "Second", start_date=day, due_date=day)
    create_link = {
        "type": "dependency",
        "ref": "link:one",
        "predecessor": str(first.pk),
        "successor": str(second.pk),
        "lag": 0,
    }
    cycle = review(
        actor,
        project,
        [
            create_link,
            {**create_link, "ref": "link:two", "predecessor": str(second.pk), "successor": str(first.pk)},
        ],
    )
    assert any("cycle" in conflict for conflict in cycle["conflicts"])
    saved = apply_gantt(actor=actor, project=project, token=review(actor, project, [create_link])["token"])
    dep_id = saved["ids"]["link:one"]
    result = review(
        actor,
        project,
        [
            {"type": "remove_dependency", "ref": dep_id, "justification": "Turn into a group"},
            {
                "type": "create",
                "ref": "new:child",
                "parent": str(first.pk),
                "title": "Child",
                "structure_type": "ACTIVITY",
                "assignee": actor.pk,
                "start": day.isoformat(),
                "end": day.isoformat(),
            },
        ],
    )
    assert not result["conflicts"]
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    assert not TaskDependency.objects.filter(pk=dep_id).exists()
    assert Task.objects.get(pk=applied["ids"]["new:child"]).parent_id == first.pk
    denied = review(
        actor,
        project,
        [{"type": "dates", "ref": str(first.pk), "start": day.isoformat(), "end": day.isoformat()}],
    )
    assert denied["conflicts"]


def test_milestones_holidays_and_status_requirements(project_setup):
    from work.models import CalendarException
    from work.services import add_checklist_item

    actor, project = project_setup
    project.task_workflow["require_milestone_criteria"] = True
    project.task_workflow["require_checklist"] = True
    project.save()
    day = date.fromisoformat(working(project))
    milestone = task_for(
        actor, project, "Milestone", structure_type="MILESTONE", start_date=day, due_date=day
    )
    bad = review(
        actor,
        project,
        [
            {
                "type": "dates",
                "ref": str(milestone.pk),
                "start": day.isoformat(),
                "end": (day + timedelta(days=1)).isoformat(),
            }
        ],
    )
    assert bad["conflicts"]
    bad = review(actor, project, [{"type": "transition", "ref": str(milestone.pk), "action": "done"}])
    assert any("acceptance criteria" in error for error in bad["conflicts"])
    task = task_for(actor, project, "With checklist", start_date=day, due_date=day)
    add_checklist_item(actor=actor, task=task, title="Verify")
    bad = review(actor, project, [{"type": "transition", "ref": str(task.pk), "action": "done"}])
    assert any("checklist" in error for error in bad["conflicts"])
    CalendarException.objects.create(project=project, date=day, working=False, label="Holiday")
    bad = review(
        actor,
        project,
        [{"type": "dates", "ref": str(task.pk), "start": day.isoformat(), "end": day.isoformat()}],
    )
    assert not bad["conflicts"]
    changed = next(c for c in bad["changes"] if c["id"] == str(task.pk))
    assert changed["after"]["start"] > day.isoformat()


def test_api_contract_authorization_and_expiry(project_setup, client, user_factory, monkeypatch):
    import time

    from rest_framework.test import APIClient

    actor, project = project_setup
    task = task_for(actor, project, "Original")
    api = APIClient()
    api.force_authenticate(actor)
    prefix = f"/api/v1/portfolio/projects/{project.pk}/gantt/"
    data = api.get(prefix + "data/").json()
    assert data["dependency_graph"] == []
    operation = {"type": "update", "ref": str(task.pk), "title": "Changed"}
    response = api.post(
        prefix + "simulate/", {"version": data["version"], "operations": [operation]}, format="json"
    )
    assert response.status_code == 200
    token = response.json()["token"]
    assert token
    invalid = api.post(
        prefix + "simulate/",
        {"version": data["version"], "operations": [{**operation, "source_managed": True}]},
        format="json",
    )
    assert invalid.status_code == 400
    expired = time.time() + 3601
    with monkeypatch.context() as patch:
        patch.setattr("django.core.signing.time.time", lambda: expired)
        response = api.post(prefix + "apply/", {"token": token}, format="json")
    assert response.status_code == 409
    response = api.post(prefix + "apply/", {"token": token}, format="json")
    assert response.status_code == 200
    assert any(row["title"] == "Changed" for row in response.json()["workspace"]["tasks"])
    api.force_authenticate(user_factory())
    assert api.post(
        prefix + "simulate/", {"version": data["version"], "operations": [operation]}, format="json"
    ).status_code in {403, 404}
    client.force_login(actor)
    response = client.get(f"/manage/portfolio/projects/{project.pk}/views/gantt/")
    assert response.status_code == 200
    assert b"gantt-editor.js" in response.content
    assert b'data-simulate-url="' in response.content


def test_external_impacts_are_reviewed_but_audit_stays_in_its_project(project_setup):
    from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
    from work.services import create_project

    actor, project = project_setup
    other = create_project(
        actor=actor,
        manager=actor,
        code="CONNECTED",
        title="Other project",
        description="Other",
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    day = date.fromisoformat(working(project))
    calendar = WorkCalendar(project)
    first = task_for(actor, project, "Predecessor", start_date=day, due_date=day)
    second = task_for(
        actor, other, "External successor", start_date=calendar.add(day, 1), due_date=calendar.add(day, 1)
    )
    save_dependency(actor=actor, predecessor=first, successor=second)
    assert editor_data(actor=actor, project=project)["dependency_graph"] == [
        {"predecessor": str(first.pk), "successor": str(second.pk)}
    ]
    moved = calendar.add(day, 2).isoformat()
    result = review(actor, project, [{"type": "dates", "ref": str(first.pk), "start": moved, "end": moved}])
    assert not result["conflicts"]
    assert any(change["id"] == str(second.pk) and change["indirect"] for change in result["changes"])
    apply_gantt(actor=actor, project=project, token=result["token"])
    own_audit = project.activities.get(event_type="GANTT_APPLIED")
    other_audit = other.activities.get(event_type="GANTT_APPLIED")
    assert "External successor" not in str(own_audit.metadata)
    assert "External successor" in str(other_audit.metadata)
    second.refresh_from_db()
    assert second.start_date > date.fromisoformat(moved)


def test_fixed_external_successor_warns_and_preserves_source_dates(project_setup):
    from tests.support.planning_helpers import save_reviewed_dependency as save_dependency

    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    day = date.fromisoformat(working(project))
    calendar = WorkCalendar(project)
    first = task_for(actor, project, "Predecessor", start_date=day, due_date=day)
    second = task_for(
        actor, project, "Fixed successor", start_date=calendar.add(day, 1), due_date=calendar.add(day, 1)
    )
    save_dependency(actor=actor, predecessor=first, successor=second)
    Task.objects.filter(pk=second.pk).update(status="IN_PROGRESS")
    moved = calendar.add(day, 2).isoformat()
    result = review(
        actor,
        project,
        [
            {"type": "update", "ref": str(first.pk), "title": "Draft"},
            {"type": "dates", "ref": str(first.pk), "start": moved, "end": moved},
        ],
    )
    assert result["token"] and not result["conflicts"]
    assert result["warnings"]
    first.refresh_from_db()
    assert first.title == "Predecessor"


def test_audit_resolves_temporary_references(project_setup):
    actor, project = project_setup
    day = working(project)
    result = review(
        actor,
        project,
        [
            {
                "type": "create",
                "ref": "new:one",
                "title": "New",
                "structure_type": "ACTIVITY",
                "start": day,
                "end": day,
                "assignee": actor.pk,
            }
        ],
    )
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    assert any(change["id"] == applied["ids"]["new:one"] for change in applied["changes"])
    assert "new:one" not in str(project.activities.get(event_type="GANTT_APPLIED").metadata)


def test_existing_external_dependency_can_change_lag_but_not_endpoints(project_setup):
    from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
    from work.services import create_project

    actor, project = project_setup
    other = create_project(
        actor=actor,
        manager=actor,
        code="EXTERNAL",
        title="External",
        description="External",
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    day = date.fromisoformat(working(project))
    predecessor = task_for(actor, other, "External", start_date=day, due_date=day)
    successor = task_for(actor, project, "Internal", start_date=day, due_date=day)
    dep = save_dependency(actor=actor, predecessor=predecessor, successor=successor)
    op = {
        "type": "dependency",
        "ref": str(dep.pk),
        "predecessor": str(predecessor.pk),
        "successor": str(successor.pk),
        "lag": 2,
        "justification": "Wait for release",
    }
    result = review(actor, project, [op])
    assert not result["conflicts"]
    apply_gantt(actor=actor, project=project, token=result["token"])
    dep.refresh_from_db()
    assert dep.lag == 2
    result = review(actor, project, [{**op, "predecessor": str(successor.pk)}])
    assert result["conflicts"]
    with pytest.raises(PermissionDenied):
        review(actor, project, [{**op, "ref": "link:external"}])


def test_new_child_can_be_completed_then_reopened_in_same_draft(project_setup):
    actor, project = project_setup
    day = working(project)
    package = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    result = review(
        actor,
        project,
        [
            {
                "type": "create",
                "ref": "new:child",
                "title": "Child",
                "parent": str(package.pk),
                "structure_type": "ACTIVITY",
                "start": day,
                "end": day,
                "assignee": actor.pk,
            },
            {"type": "transition", "ref": "new:child", "action": "done"},
            {
                "type": "transition",
                "ref": "new:child",
                "action": "reopen",
                "justification": "Resume validation",
            },
        ],
    )
    assert not result["conflicts"]
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    assert Task.objects.get(pk=applied["ids"]["new:child"]).status == "TODO"


def test_review_reuses_workspace_structure_labels(project_setup):
    actor, project = project_setup
    delivery = project.tasks.get(title="Main delivery")
    package = task_for(actor, project, "Package", structure_type="PACKAGE", parent=delivery)
    task = task_for(actor, project, "Execution", parent=package)
    child = task_for(actor, project, "Part of the execution", parent=task)
    milestone = task_for(
        actor,
        project,
        "Acceptance",
        structure_type="MILESTONE",
        parent=package,
        due_date=timezone.localdate(),
    )
    expected = dict(
        zip(
            (str(item.pk) for item in (delivery, package, task, child, milestone)),
            ("Delivery/Phase", "Work package", "Task", "Subtask", "Milestone"),
            strict=True,
        )
    )
    data = editor_data(actor=actor, project=project)
    assert {row["id"]: row["structure_label"] for row in data["tasks"]} == expected
    result = review(
        actor,
        project,
        [{"type": "update", "ref": row["id"], "title": row["title"] + " revised"} for row in data["tasks"]],
    )
    assert not result["conflicts"]
    for change in result["changes"]:
        assert change["before"]["structure_label"] == expected[change["id"]]
        assert change["after"]["structure_label"] == expected[change["id"]]
    applied = apply_gantt(actor=actor, project=project, token=result["token"])
    assert {row["id"]: row["structure_label"] for row in applied["workspace"]["tasks"]} == expected
    assert Task.objects.get(pk=child.pk).structure_type == "ACTIVITY"


def test_editor_computes_each_visible_task_capability_once(project_setup):
    from collections import Counter
    from unittest.mock import patch

    from work.gantt_services import capabilities

    actor, project = project_setup
    task_for(actor, project, "Once A")
    task_for(actor, project, "Once B")
    with patch("work.gantt_services.capabilities", wraps=capabilities) as calculate:
        data = editor_data(actor=actor, project=project)
    counts = Counter(str(call.args[1].pk) for call in calculate.call_args_list)
    for row in data["tasks"]:
        assert counts[row["id"]] == 1
        assert row["capabilities"]["actions"] == row["board_actions"]


def test_gantt_display_filters_do_not_mutate_editor_graph(client, project_setup):
    from unittest.mock import patch

    from django.urls import reverse

    from work.project_queries import workspace_data

    actor, project = project_setup
    first = task_for(actor, project, "Visible first")
    second = task_for(actor, project, "Hidden second")
    client.force_login(actor)
    with patch("work.gantt_services.workspace_data", wraps=workspace_data) as build:
        response = client.get(
            reverse("management:project-workspace", args=[project.pk, "gantt"]), {"q": "Visible first"}
        )
    assert response.status_code == 200
    assert build.call_count == 1
    editor_rows = response.context["gantt_editor_data"]["tasks"]
    assert {str(first.pk), str(second.pk)} <= {row["id"] for row in editor_rows}
    assert all("end_date" not in row and "ancestors" not in row for row in editor_rows)


def test_gantt_recalculate_clears_stale_package_dates_without_crashing(project_setup):
    actor, project = project_setup
    package = task_for(actor, project, "Empty package", structure_type="PACKAGE")
    day = date.fromisoformat(working(project))
    Task.objects.filter(pk=package.pk).update(start_date=day, due_date=day)
    result = review(actor, project, [{"type": "recalculate", "ref": str(project.pk)}])
    assert not result["conflicts"]
    change = next(c for c in result["changes"] if c["id"] == str(package.pk))
    assert (change["after"]["start"], change["after"]["end"]) == (None, None)


def test_assignee_without_reassign_releases_only_pool_tasks(project_setup):
    actor, project = project_setup
    role = actor.role_assignments.get().role
    role.capabilities.remove("management.tasks.reassign")
    task = task_for(actor, project, "Own task")
    Task.objects.filter(pk=task.pk).update(assignee=actor)
    release = {"type": "assign", "ref": str(task.pk), "assignee": None, "justification": "Cannot do it"}
    with pytest.raises(PermissionDenied):
        review(actor, project, [release])
    Task.objects.filter(pk=task.pk).update(required_role=role)
    preview = review(actor, project, [release])
    assert not preview["conflicts"]
    apply_gantt(actor=actor, project=project, token=preview["token"])
    task.refresh_from_db()
    assert task.assignee_id is None


def test_manager_cannot_preview_non_pool_release_in_scrum(project_setup):
    actor, project = project_setup
    project = update_project(actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER")
    project = update_project(actor=actor, project=project, gantt_enabled=True)
    task = task_for(actor, project, "Individual task")
    release = {"type": "assign", "ref": str(task.pk), "assignee": None, "justification": "Return task"}
    preview = review(actor, project, [release])
    assert preview["conflicts"] == ["Operation 1: This task has no task pool role registered."]
    assert preview["token"] is None
