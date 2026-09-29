from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import CapabilityCode, Role
from core.permissions import has_action_capability, has_capability
from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from work.models import ProjectStatus, Task, TaskActivity, TaskOrigin, TaskStatus
from work.services import (
    TaskClaimConflict,
    add_checklist_item,
    claim_task,
    configure_pool_policy,
    create_project,
    create_task,
    edit_checklist_item,
    move_checklist_item,
    remove_checklist_item,
    return_task_to_pool,
    set_checklist_item_not_applicable,
    transition_project,
    transition_task,
)


@pytest.mark.django_db
def test_admin_has_no_work_capabilities_by_default(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    assert not has_capability(admin, CapabilityCode.PROJECTS_MANAGE, unit_id="")
    assert not has_capability(admin, CapabilityCode.TASKS_MANAGE, unit_id="")
    # Business roles participate in tasks and see projects; they do not manage them.
    unit_id = str(unit.pk)
    assert has_capability(manager, CapabilityCode.PROJECTS_MANAGE, unit_id=unit_id)
    assert not has_action_capability(manager, CapabilityCode.PROJECTS_MANAGE, "create", unit_id=unit_id)
    for action in ("read", "create", "execute", "assign"):
        assert has_action_capability(manager, CapabilityCode.TASKS_MANAGE, action, unit_id=unit_id)
    for action in ("update", "delete", "reassign"):
        assert not has_action_capability(manager, CapabilityCode.TASKS_MANAGE, action, unit_id=unit_id)


@pytest.mark.django_db
def test_builtin_roles_enable_work_and_products_out_of_the_box(unit, user_factory):
    project_manager = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    unit_id = str(unit.pk)

    for capability in (
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
        CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
    ):
        assert has_action_capability(project_manager, capability, "create", unit_id=unit_id)
    assert has_action_capability(project_manager, CapabilityCode.TASKS_MANAGE, "reassign", unit_id=unit_id)
    assert has_capability(project_manager, CapabilityCode.PRODUCTS_MANAGE, unit_id=unit_id)
    assert not has_action_capability(
        project_manager, CapabilityCode.PRODUCTS_MANAGE, "create", unit_id=unit_id
    )
    assert has_action_capability(architect, CapabilityCode.PRODUCTS_MANAGE, "create", unit_id=unit_id)
    assert has_capability(viewer, CapabilityCode.PRODUCTS_MANAGE, unit_id=unit_id)

    today = timezone.localdate()
    project = create_project(
        actor=project_manager,
        code="PM-1",
        title="Built-in role project",
        description="Created without custom grants.",
        manager=project_manager,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        unit=unit,
    )
    assert project.created_by == project_manager


@pytest.mark.django_db
def test_project_task_checklist_and_terminal_rules(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="prj-1",
        title="Integrated rollout",
        description="Test project.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Prepare delivery",
        assignee=manager,
        start_date=today,
        due_date=today + timedelta(days=5),
    )
    from tests.support.task_workflow import policy

    policy(admin, project, require_checklist=True)
    item = add_checklist_item(actor=manager, task=task, title="Validate acceptance")

    with pytest.raises(ValidationError, match="checklist"):
        transition_task(actor=manager, task=task, action="done")

    item.completed_at = timezone.now()
    item.completed_by = manager
    item.save()
    transition_task(actor=manager, task=task, action="done")
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE
    assert project.progress_percent == 100


@pytest.mark.django_db
def test_checklist_item_edit_remove_reorder_and_not_applicable(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="prj-checklist",
        title="Checklist project",
        description="Test project.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Prepare delivery",
        assignee=manager,
        start_date=today,
        due_date=today + timedelta(days=5),
    )
    from tests.support.task_workflow import policy

    policy(admin, project, require_checklist=True)
    first = add_checklist_item(actor=manager, task=task, title="Validate acceptance")
    second = add_checklist_item(actor=manager, task=task, title="Review risks")

    edit_checklist_item(actor=manager, item=first, title="Validate formal acceptance")
    first.refresh_from_db()
    assert first.title == "Validate formal acceptance"

    move_checklist_item(actor=manager, item=second, direction="up")
    assert list(task.checklist.order_by("position").values_list("pk", flat=True)) == [second.pk, first.pk]
    with pytest.raises(ValidationError, match="edge"):
        move_checklist_item(actor=manager, item=second, direction="up")

    with pytest.raises(ValidationError, match="does not apply"):
        set_checklist_item_not_applicable(actor=manager, item=first, not_applicable=True, reason="")
    set_checklist_item_not_applicable(
        actor=manager, item=first, not_applicable=True, reason="Does not apply to this scope."
    )
    first.refresh_from_db()
    assert first.not_applicable
    assert first.not_applicable_reason == "Does not apply to this scope."

    second.refresh_from_db()
    second.completed_at = timezone.now()
    second.completed_by = manager
    second.save()
    # The N/A item satisfies the completion gate without ever being completed.
    transition_task(actor=manager, task=task, action="done")
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE

    events = set(TaskActivity.objects.filter(task=task).values_list("event_type", flat=True))
    assert {"CHECKLIST_EDITED", "CHECKLIST_REORDERED", "CHECKLIST_NOT_APPLICABLE"} <= events

    with pytest.raises(ValidationError, match="immutable"):
        edit_checklist_item(actor=manager, item=first, title="Another title")
    with pytest.raises(ValidationError, match="immutable"):
        remove_checklist_item(actor=manager, item=second)
    with pytest.raises(ValidationError, match="immutable"):
        move_checklist_item(actor=manager, item=first, direction="down")
    with pytest.raises(ValidationError, match="immutable"):
        set_checklist_item_not_applicable(actor=manager, item=first, not_applicable=False)


@pytest.mark.django_db
def test_checklist_item_removal_shrinks_the_list(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    task = create_task(actor=manager, title="Personal task", unit=unit, assignee=manager)
    item = add_checklist_item(actor=manager, task=task, title="Removable item")
    remove_checklist_item(actor=manager, item=item)
    assert not task.checklist.filter(pk=item.pk).exists()
    assert TaskActivity.objects.filter(task=task, event_type="CHECKLIST_REMOVED").exists()


@pytest.mark.django_db(transaction=True)
def test_pool_claim_is_single_winner(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(first, unit=unit)
    grant_work_management(second, unit=unit)
    role = first.role_assignments.get(role=Role.GOVERNANCE_MANAGER).role
    task = create_task(
        actor=admin,
        title="Pool activity",
        unit=unit,
        required_role=role,
    )
    configure_pool_policy(
        actor=admin,
        unit=unit,
        required_role=role,
        self_claim_enabled=True,
    )

    claim_task(actor=first, task=task)
    with pytest.raises(TaskClaimConflict):
        claim_task(actor=second, task=task)

    task.refresh_from_db()
    assert task.assignee == first
    assert task.required_role == role

    with pytest.raises(ValidationError, match="justification"):
        return_task_to_pool(actor=first, task=task, justification="")
    return_task_to_pool(actor=first, task=task, justification="Priority reallocated.")
    task.refresh_from_db()
    assert task.assignee is None
    assert task.status == TaskStatus.TODO
    assert task.required_role == role


@pytest.mark.django_db
def test_governance_responsibility_is_materialized_and_source_managed(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    change_type = ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL")
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-WORK",
        title="Synchronized change",
        description="Validate the materialization.",
        unit=unit,
        change_type=change_type,
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
    )

    task = Task.objects.get(source_type="governance", source_object_id=str(change.pk))
    assert task.assignee == owner
    assert task.origin == TaskOrigin.MODULE
    assert task.source_managed
    with pytest.raises(ValidationError, match="source module"):
        transition_task(actor=owner, task=task, action="done")


@pytest.mark.django_db
def test_work_routes_and_api_are_authenticated(client, unit, user_factory):
    assert client.get("/manage/pendencias/").status_code == 404
    assert client.get(reverse("management:project-list")).status_code == 302
    assert client.get("/api/v1/portfolio/projects/").status_code in {401, 403}

    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    # The Administrator role grants no project data, so the list is closed.
    assert client.get(reverse("management:project-list")).status_code == 403
    assert client.get(reverse("management:task-list")).status_code == 200
    assert client.get("/api/v1/portfolio/projects/").status_code == 200
    assert client.get("/api/v1/tasks/").status_code == 200
    assert client.get("/api/v1/tasks/pool-policies/").status_code == 200


@pytest.mark.django_db
def test_project_api_list_rows_skip_task_detail_with_flat_queries(client, user_factory):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    manager = user_factory()
    grant_work_management(manager)
    today = timezone.localdate()
    today -= timedelta(days=today.weekday())  # Monday: the dates below stay on working days

    def add(count):
        for _ in range(count):
            project = create_project(
                actor=manager,
                code=f"LIST-{Task.objects.count()}",
                title="List",
                description="Test",
                manager=manager,
                planned_start=today,
                planned_end=today + timedelta(days=28),
            )
            create_task(
                actor=manager,
                title="Delivery",
                assignee=manager,
                project=project,
                start_date=today,
                due_date=today + timedelta(days=42),
            )

    client.force_login(manager)
    counts = []
    for batch in (2, 4):
        add(batch)
        # Measure growth after lazy module/permission configuration is loaded.
        client.get("/api/v1/portfolio/projects/")
        with CaptureQueriesContext(connection) as queries:
            rows = client.get("/api/v1/portfolio/projects/").json()["results"]
        counts.append(len(queries))
    assert counts[0] == counts[1]
    assert len(rows) == 6 and not {"tasks", "outcomes", "release_summary"} & set(rows[0])
    detail = client.get(f"/api/v1/portfolio/projects/{rows[0]['id']}/").json()
    assert detail["tasks"]
    for field in ("forecast_finish", "forecast_variance", "progress", "health"):
        assert detail[field] == rows[0][field]
    assert rows[0]["forecast_variance"] == 14
