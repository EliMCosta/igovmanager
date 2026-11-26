from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    Notification,
    Role,
    RoleAssignment,
)
from governance.models import PlanningAction
from governance.services.planning import create_plan_revision, submit_plan_revision
from tests.support.planning import (
    _approve_plan,
    _approved_foundation,
    _cycle,
    _decision,
    _revision,
    _strategic_content,
    _tactical_content,
)
from tests.support.planning_workspace import (
    _grant_planning_portfolio,
)
from tests.support.planning_workspace import (
    planning_case as _fixture_planning_case,
)
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from tests.support.work import grant_work_management
from work.execution import link_execution
from work.models import (
    PlanningActionProjectLink,
    PlanningActionTaskLink,
    ProjectMember,
    Task,
    TaskKind,
    TaskOrigin,
    TaskStatus,
    TaskStructure,
    TaskTemplate,
)
from work.permissions import can_view_task, task_queryset_for_user
from work.planning import link_plan_portfolio, link_project
from work.ppm_queries import ManagementData
from work.ppm_services import save_group, suggested_group_dates
from work.project_services import apply_schedule, save_dependency, simulate_schedule
from work.project_templates import item_rows, template_from_project
from work.services import (
    add_attachment,
    add_project_member,
    create_project,
    create_task,
    follow_task,
    may_edit_task,
    remove_attachment,
    remove_project_member,
    transition_project,
    transition_task,
    update_task,
)
from work.task_templates import save_template as save_task_template

planning_case = _fixture_planning_case
project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def _grant_capabilities(user, *capabilities, unit=None, code="WORK_BUGFIX_ROLE"):
    role, _ = AccessRole.objects.get_or_create(code=code, defaults={"name": code})
    codes = {
        granular
        for capability in capabilities
        for granular in granular_codes_for_capability(capability)
    }
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    return RoleAssignment.objects.create(user=user, role=role, unit=unit)


def test_process_token_visibility_q_matches_can_view_for_project_pool_and_empty_unit(
    unit, user_factory
):
    manager = user_factory(role=Role.VIEWER, unit=unit)
    grant_work_management(manager, unit=unit)

    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="PROC-LEAK",
        title="Confidential project",
        description="Restricted to project members",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )

    step_role = AccessRole.objects.create(code="STEP_ANALYST", name="Step analyst")
    # Non-member who holds TASKS_MANAGE (read/update) and the pool's required_role in the same unit.
    outsider = user_factory(role=step_role, unit=unit)
    grant_work_management(outsider, unit=unit)

    project_process_task = Task.objects.create(
        title="Confidential project process step",
        project=project,
        unit=unit,
        required_role=step_role,
        source_managed=True,
        origin=TaskOrigin.MODULE,
        source_type="governance.processtoken",
        source_object_id="00000000-0000-0000-0000-000000000001",
        source_key="bpms:test:project-step",
        source_snapshot={"process_unit": ""},
    )

    assert not can_view_task(outsider, project_process_task)
    assert not task_queryset_for_user(outsider).filter(pk=project_process_task.pk).exists()

    # Global PROCESSES_MANAGE.execute holder must not see tasks whose snapshot has empty/null process_unit.
    global_operator = user_factory(role=None)
    _grant_capabilities(
        global_operator,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.PROCESSES_MANAGE,
        unit=None,
        code="GLOBAL_PROC_OP",
    )
    empty_unit_task = Task.objects.create(
        title="Empty process unit step",
        unit=unit,
        assignee=manager,
        source_managed=True,
        origin=TaskOrigin.MODULE,
        source_type="governance.processtoken",
        source_object_id="00000000-0000-0000-0000-000000000002",
        source_key="bpms:test:empty-unit",
        source_snapshot={"process_unit": ""},
    )
    null_unit_task = Task.objects.create(
        title="Null process unit step",
        unit=unit,
        assignee=manager,
        source_managed=True,
        origin=TaskOrigin.MODULE,
        source_type="governance.processtoken",
        source_object_id="00000000-0000-0000-0000-000000000003",
        source_key="bpms:test:null-unit",
        source_snapshot={"process_unit": None},
    )

    for task in (empty_unit_task, null_unit_task):
        assert not can_view_task(global_operator, task)
        assert not task_queryset_for_user(global_operator).filter(pk=task.pk).exists()


def test_simulate_and_apply_schedule_reject_closed_projects(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Only task")
    transition_task(actor=actor, task=task, target_status="DONE")
    transition_project(actor=actor, project=project, target_status="CANCELLED", justification="Cancelled")

    new_start = project.planned_start + timedelta(days=5)
    new_end = project.planned_end + timedelta(days=5)
    with pytest.raises(ValidationError):
        simulate_schedule(
            actor=actor,
            project=project,
            changes={},
            project_dates={str(project.pk): {"start": new_start, "end": new_end}},
        )

    # Also verify a connected closed project's dates cannot be altered from an open project.
    open_project = create_project(
        actor=actor,
        code="OPEN-CONN",
        title="Open connected project",
        description="Depends on closed project",
        manager=actor,
        unit=project.unit,
        planned_start=date(2027, 1, 4),
        planned_end=date(2027, 3, 31),
    )
    open_task = task_for(
        actor,
        open_project,
        "Follow-up",
        start_date=date(2027, 1, 11),
        due_date=date(2027, 1, 15),
    )
    save_dependency(
        actor=actor,
        predecessor=task,
        successor=open_task,
    )
    with pytest.raises(ValidationError):
        simulate_schedule(
            actor=actor,
            project=open_project,
            changes={},
            project_dates={str(project.pk): {"start": new_start, "end": new_end}},
        )
    # Scheduling the open project itself without changing the connected closed project still works.
    sim = simulate_schedule(
        actor=actor,
        project=open_project,
        changes={str(open_task.pk): {"start": date(2027, 1, 18), "end": date(2027, 1, 22)}},
    )
    apply_schedule(actor=actor, project=open_project, token=sim["token"])
    open_task.refresh_from_db()
    assert open_task.start_date == date(2027, 1, 18)


def test_update_task_rejects_package_in_closed_project(project_setup, client):
    actor, project = project_setup
    package = project.tasks.filter(structure_type=TaskStructure.PACKAGE).first()
    assert package is not None
    transition_project(actor=actor, project=project, target_status="CANCELLED", justification="Closed")
    package.refresh_from_db()

    assert not may_edit_task(actor, package)
    with pytest.raises(ValidationError):
        update_task(actor=actor, task=package, title="Tampered title after close")

    client.force_login(actor)
    detail = client.get(reverse("management:task-detail", args=[package.pk]))
    assert detail.status_code == 200
    assert detail.context["can_edit_task"] is False


def test_remove_attachment_requires_current_task_access(unit, other_unit, user_factory):
    manager = user_factory(role=Role.VIEWER, unit=unit)
    grant_work_management(manager, unit=unit)

    member = user_factory(role=Role.VIEWER, unit=unit)
    _grant_capabilities(member, CapabilityCode.TASKS_MANAGE, unit=unit, code="UPLOADER_TASKS_DEL")
    # Give member read + create + delete on tasks in unit, but NOT update (so not can_manage_task),
    # and initially make them a project member so they can view the project task and upload evidence.
    RoleAssignment.objects.filter(user=member, role__code="UPLOADER_TASKS_DEL").delete()
    limited_role = AccessRole.objects.create(code="LIMITED_ATTACH", name="Limited attach")
    limited_role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                "management.tasks.read",
                "management.tasks.create",
                "management.tasks.execute",
                "management.tasks.delete",
            ]
        )
    )
    RoleAssignment.objects.create(user=member, role=limited_role, unit=unit)

    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="ATT-SEC",
        title="Attachment security",
        description="Project",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    membership = add_project_member(actor=manager, project=project, user=member, unit=unit)
    task = create_task(actor=manager, project=project, unit=unit, title="Secret work", assignee=member)
    upload = SimpleUploadedFile("evidence.txt", b"confidential", content_type="text/plain")
    attachment = add_attachment(actor=member, task=task, upload=upload)

    # Reassign task and remove member from project so member loses visibility to the task.
    Task.objects.filter(pk=task.pk).update(assignee=manager)
    remove_project_member(actor=manager, member=membership)
    task.refresh_from_db()
    assert not can_view_task(member, task)

    with pytest.raises(PermissionDenied):
        remove_attachment(actor=member, attachment=attachment)


def test_role_assignment_deletion_protects_project_member_unit_not_project_unit(
    unit, other_unit, user_factory
):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="MEM-UNIT",
        title="Cross-unit project",
        description="Unit A project with Unit B member",
        manager=admin,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )

    # Case 1: member represents other_unit and holds roles in both unit and other_unit.
    # Deleting their ONLY role in other_unit must be blocked because ProjectMember requires other_unit.
    member = user_factory(role=Role.VIEWER, unit=unit)
    other_assignment = RoleAssignment.objects.create(
        user=member, role=AccessRole.objects.get(code=Role.VIEWER), unit=other_unit
    )
    add_project_member(actor=admin, project=project, user=member, unit=other_unit)
    with pytest.raises(ValidationError, match="backs an open project or task"):
        other_assignment.delete()

    # Case 2: member represents other_unit and holds a role in other_unit plus a global role,
    # with NO role in project.unit. Deleting the global role must succeed because other_unit is still covered.
    member2 = user_factory(role=Role.VIEWER, unit=other_unit)
    global_assignment = RoleAssignment.objects.create(
        user=member2, role=AccessRole.objects.get(code=Role.VIEWER), unit=None
    )
    add_project_member(actor=admin, project=project, user=member2, unit=other_unit)
    global_assignment.delete()
    assert not RoleAssignment.objects.filter(pk=global_assignment.pk).exists()
    ProjectMember.objects.get(project=project, user=member2).full_clean()


def test_ppm_planning_portfolio_ignores_superseded_and_draft_revisions(planning_case):
    manager, approver, _, _, _, revision1, action1 = planning_case
    _grant_planning_portfolio(manager)

    # Approve revision 1 with project_old linked.
    submit_plan_revision(revision1, manager, approver)
    _approve_plan(revision1, approver, **_decision("ATA-REV1"))
    revision1.refresh_from_db()

    plan = revision1.plan
    plan.refresh_from_db()
    portfolio = save_group(
        actor=manager,
        kind="portfolio",
        values={
            "title": "Plan portfolio",
            "description": "Tracks current plan revision",
            "objective": "Execute plan",
            "manager": manager,
            "planned_start": revision1.start_date,
            "planned_end": revision1.end_date,
        },
    )
    link_plan_portfolio(actor=manager, plan=plan, portfolio=portfolio)

    project_old = create_project(
        actor=manager,
        code="REV-OLD",
        title="Old revision project",
        description="Only in superseded revision",
        manager=manager,
        planned_start=date(2026, 1, 10),
        planned_end=date(2026, 2, 10),
    )
    link_project(actor=manager, action=action1, project=project_old)

    # Create revision 2, unlink project_old, link project_current, and approve revision 2.
    revision2 = create_plan_revision(plan, manager)
    action2 = PlanningAction.objects.get(plan_revision=revision2, predecessor_action=action1)
    action2.title = f"{action2.title} (rev 2)"
    action2.save(update_fields=["title", "updated_at"])
    link_project(actor=manager, action=action2, project=project_old, remove=True)
    project_current = create_project(
        actor=manager,
        code="REV-CUR",
        title="Current revision project",
        description="In current revision",
        manager=manager,
        planned_start=date(2026, 3, 1),
        planned_end=date(2026, 6, 30),
    )
    link_project(actor=manager, action=action2, project=project_current)
    revision2 = submit_plan_revision(revision2, manager, approver)
    _approve_plan(revision2, approver, **_decision("ATA-REV2"))

    # Create a draft revision 3 with project_draft linked (not yet approved).
    revision3 = create_plan_revision(plan, manager)
    action3 = PlanningAction.objects.get(plan_revision=revision3, predecessor_action=action2)
    project_draft = create_project(
        actor=manager,
        code="REV-DRF",
        title="Draft revision project",
        description="Only in unapproved draft revision",
        manager=manager,
        planned_start=date(2026, 8, 1),
        planned_end=date(2026, 11, 30),
    )
    link_project(actor=manager, action=action3, project=project_draft)

    portfolio.refresh_from_db()
    data = ManagementData(manager)
    assert data.project_ids(portfolio) == {project_current.pk}
    assert suggested_group_dates(manager, portfolio) == {
        "start": project_current.planned_start.isoformat(),
        "end": project_current.planned_end.isoformat(),
    }


def test_update_task_kind_syncs_planning_action_task_link_kind(planning_case, unit):
    manager, _, _, _, _, _revision, action = planning_case
    task = create_task(
        actor=manager,
        title="Plan linked activity",
        unit=unit,
        assignee=manager,
        kind=TaskKind.REVIEW,
    )
    link_execution(actor=manager, action=action, target=task, kind="tasks")
    link = PlanningActionTaskLink.objects.get(action=action, task=task)
    assert link.kind == "CONTEXT"

    update_task(actor=manager, task=task, kind=TaskKind.EXECUTE)
    link.refresh_from_db()
    assert link.kind == "EXECUTION"

    update_task(actor=manager, task=task, kind=TaskKind.FOLLOW_UP)
    link.refresh_from_db()
    assert link.kind == "CONTEXT"

    # Re-confirming a drifted link via link_execution also reconciles its kind.
    PlanningActionTaskLink.objects.filter(pk=link.pk).update(kind="EXECUTION")
    link_execution(actor=manager, action=action, target=task, kind="tasks")
    link.refresh_from_db()
    assert link.kind == "CONTEXT"


def test_reopening_task_via_target_status_notifies_followers(project_setup, user_factory):
    actor, project = project_setup
    follower = user_factory(role=Role.VIEWER, unit=project.unit)
    add_project_member(actor=actor, project=project, user=follower, unit=project.unit)
    task = task_for(actor, project, "Reopen notice task")
    follow_task(actor=follower, task=task, enabled=True)

    task = transition_task(actor=actor, task=task, target_status=TaskStatus.DONE)
    Notification.objects.filter(recipient=follower).delete()

    transition_task(
        actor=actor,
        task=task,
        target_status=TaskStatus.TODO,
        justification="Reopened from board",
    )
    keys = list(Notification.objects.filter(recipient=follower).values_list("dedup_key", flat=True))
    assert any(":reopened:" in key for key in keys)


def test_drifted_planning_project_link_can_be_unlinked(unit, other_unit, user_factory, client):
    from work.services import update_project

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="D")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, _indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, need, manager)

    project = create_project(
        actor=manager,
        code="DRIFT-PRJ",
        title="Drifted project",
        description="Moves outside cycle unit",
        manager=manager,
        unit=unit,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).exists()

    # Move project outside the cycle's covered units via update_project.
    update_project(actor=manager, project=project, unit=other_unit)

    # Unlinking via the management HTML view must succeed.
    client.force_login(manager)
    url = reverse("management:planning-action-projects", args=[action.pk])
    response = client.post(url, {"kind": "projects", "operation": "remove", "project": str(project.pk)})
    assert response.status_code == 302
    assert urlparse(response["Location"]).path == url
    assert not PlanningActionProjectLink.objects.filter(action=action, project=project).exists()

    # Re-create drifted link and verify direct service unlink also succeeds.
    PlanningActionProjectLink.objects.create(action=action, project=project, created_by=manager)
    link_project(actor=manager, action=action, project=project, remove=True)
    assert not PlanningActionProjectLink.objects.filter(action=action, project=project).exists()


def test_ppm_dashboard_redirect_preserves_multiple_health_filters(client, user_factory):
    actor = user_factory(role=None)
    _grant_capabilities(
        actor,
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
        CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
        code="PPM_HEALTH_REDIRECT",
    )
    client.force_login(actor)
    response = client.get(
        reverse("management:ppm-dashboard"),
        [("health", "GREEN"), ("health", "YELLOW")],
    )
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["report_health"] == ["GREEN", "YELLOW"]


def test_template_from_project_skips_inactive_task_template_and_role(project_setup, user_factory):
    actor, project = project_setup
    admin = user_factory(role=None)
    _grant_capabilities(
        admin,
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.SETTINGS_FLOWS_MANAGE,
        code="TMPL_MIRROR_ADMIN",
    )
    add_project_member(actor=actor, project=project, user=admin, unit=None)

    task_tmpl = save_task_template(
        actor=admin,
        template=TaskTemplate(name="Legacy checklist type", active=True),
    )
    inactive_role = AccessRole.objects.create(code="LEGACY_STEP_ROLE", name="Legacy role")
    t1 = task_for(actor, project, "Task with deactivated refs", template=task_tmpl)
    Task.objects.filter(pk=t1.pk).update(status=TaskStatus.DONE, required_role=inactive_role)

    # Deactivate both template and role after the task used them.
    TaskTemplate.objects.filter(pk=task_tmpl.pk).update(active=False)
    AccessRole.objects.filter(pk=inactive_role.pk).update(active=False)

    mirror = template_from_project(actor=admin, project=project)
    rows = {row["title"]: row for row in item_rows(mirror)}
    assert "Task with deactivated refs" in rows
    assert rows["Task with deactivated refs"]["task_template"] is None
    assert rows["Task with deactivated refs"]["required_role"] is None
