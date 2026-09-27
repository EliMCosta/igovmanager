from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext

from core.form_presentation import form_layout
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.project_workspace import make_project_setup as workspace_setup
from work.forms import TaskForm
from work.gantt_services import apply_gantt, editor_data, simulate_gantt
from work.models import Project, ProjectMember, Task
from work.permissions import can_claim_task, can_view_task
from work.project_queries import workspace_data
from work.project_services import move_card
from work.services import (
    TaskClaimConflict,
    claim_task,
    create_project,
    create_task,
    transition_project,
    transition_task,
    update_project,
    update_task,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_setup(user_factory):
    return workspace_setup(user_factory)


def new_project(project_setup, approach="SCRUM", **kwargs):
    actor, original = project_setup
    return create_project(
        actor=actor,
        code=f"NEW-{approach}",
        title="Approach defaults",
        description="Project",
        manager=actor,
        unit=kwargs.pop("unit", original.unit),
        planned_start=original.planned_start,
        planned_end=original.planned_end,
        approach=approach,
        manager_role="TECHNICAL_LEAD" if approach == "SCRUM" else "PROJECT_MANAGER",
        **kwargs,
    )


@pytest.mark.parametrize(
    "approach,view,mode,deliveries", [("SCRUM", "kanban", "MANUAL", 0), ("TRADITIONAL", "gantt", "AUTO", 1)]
)
def test_creation_defaults_model_services_and_navigation(
    project_setup, client, approach, view, mode, deliveries
):
    actor, _ = project_setup
    project = new_project(project_setup, approach)
    assert project.default_work_view == view
    assert project.default_scheduling_mode == mode
    assert project.tasks.count() == deliveries
    assert Project(approach=approach).default_work_view == view
    client.force_login(actor)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    tabs = response.content.decode().split("data-project-tabs", 1)[1].split("</nav>", 1)[0]
    assert reverse("management:project-workspace", args=[project.pk, view]) in tabs
    data = client.get(f"/api/v1/portfolio/projects/{project.pk}/").json()
    assert data[f"{view}_enabled"] is True
    assert data["default_scheduling_mode"] == mode


def test_view_toggles_and_disabled_endpoints(project_setup, client):
    actor, _ = project_setup
    project = new_project(project_setup)
    client.force_login(actor)
    for suffix in ("gantt/data/", "gantt/simulate/", "gantt/apply/"):
        response = (
            client.get(f"/api/v1/portfolio/projects/{project.pk}/{suffix}")
            if "data" in suffix
            else client.post(
                f"/api/v1/portfolio/projects/{project.pk}/{suffix}",
                {"version": "stale", "operations": [], "token": "stale"},
                content_type="application/json",
            )
        )
        assert response.status_code == 404
    assert client.get(reverse("management:project-workspace", args=[project.pk, "gantt"])).status_code == 404
    with pytest.raises(Http404):
        editor_data(actor=actor, project=project)
    response = client.patch(
        f"/api/v1/portfolio/projects/{project.pk}/",
        {"gantt_enabled": True, "kanban_enabled": False},
        content_type="application/json",
    )
    assert response.status_code == 200
    project.refresh_from_db()
    assert project.default_work_view == "gantt"
    assert client.get(reverse("management:project-workspace", args=[project.pk, "gantt"])).status_code == 200
    task = create_task(actor=actor, project=project, title="Generic task")
    with pytest.raises(Http404):
        move_card(actor=actor, task=task, version=task.updated_at.isoformat())
    assert (
        client.post(
            f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
            {"task": str(task.pk), "version": task.updated_at.isoformat()},
            content_type="application/json",
        ).status_code
        == 404
    )
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/work/").status_code == 200
    project = update_project(actor=actor, project=project, gantt_enabled=False)
    assert project.default_work_view == "work"
    assert client.get(reverse("management:project-workspace", args=[project.pk, "work"])).status_code == 200


@pytest.mark.parametrize("structure_type", ["ACTIVITY", "MILESTONE"])
def test_agile_gantt_creates_unassigned_items_without_delivery(project_setup, structure_type):
    actor, _ = project_setup
    project = new_project(project_setup, gantt_enabled=True)
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[
            {
                "type": "create",
                "ref": "new:task",
                "title": "Independent Agile item",
                "structure_type": structure_type,
                "start": project.planned_start.isoformat(),
                "end": project.planned_start.isoformat(),
            }
        ],
    )
    assert not result["conflicts"], result
    assert not project.tasks.exists()
    committed = apply_gantt(actor=actor, project=project, token=result["token"])
    task = project.tasks.get(pk=committed["ids"]["new:task"])
    assert task.parent_id is None and task.assignee_id is None
    assert task.structure_type == structure_type and task.scheduling_mode == "MANUAL"
    assert not project.tasks.filter(structure_type="PACKAGE").exists()


def test_agile_unscheduled_unassigned_execution(project_setup, client):
    actor, _ = project_setup
    project = new_project(project_setup)
    task = create_task(actor=actor, project=project, title="Standalone")
    assert task.parent_id is None and task.assignee_id is None
    assert task.start_date is task.due_date is task.working_duration is None
    assert not can_claim_task(actor, task)  # Activation is still required.
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    task.refresh_from_db()
    for target in ("IN_PROGRESS", "WAITING", "BLOCKED", "DONE"):
        with pytest.raises(ValidationError) as error:
            transition_task(actor=actor, task=task, target_status=target, justification="Aguardando insumo")
        assert error.value.messages == [gettext("Assign or claim this task before executing it.")]
    assert can_claim_task(actor, task)
    task = claim_task(actor=actor, task=task)
    task = move_card(actor=actor, task=task, version=task.updated_at.isoformat(), target_status="IN_PROGRESS")
    task = transition_task(actor=actor, task=task, target_status="DONE")
    assert task.start_date is task.due_date is task.working_duration is None
    assert task.status == "DONE"
    project.refresh_from_db()
    assert not project.schedule_needs_recalculation
    with pytest.raises(TaskClaimConflict):
        claim_task(actor=actor, task=task)


def test_cancellation_does_not_require_assignment(project_setup):
    actor, _ = project_setup
    task = create_task(actor=actor, project=new_project(project_setup), title="Cancelled idea")
    task = transition_task(
        actor=actor, task=task, target_status="CANCELLED", justification="No longer needed"
    )
    assert task.status == "CANCELLED" and task.assignee_id is None


def test_agile_still_requires_institutional_planning(project_setup):
    actor, _ = project_setup
    project = new_project(project_setup)
    from tests.support.planning_helpers import link_project_product

    link_project_product(project, actor)
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    task = create_task(actor=actor, project=project, title="Needs planning", assignee=actor)
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="IN_PROGRESS")


def test_agile_form_api_and_disclosures(project_setup, client):
    actor, _ = project_setup
    project = new_project(project_setup)
    form = TaskForm(actor=actor, project=project)
    layout = form_layout(form)
    assert [group["open"] for group in layout["sections"]] == [True, False, False, False, False]
    bound = TaskForm(
        {"title": "Minimal form", "priority": "NORMAL", "scheduling_mode": "MANUAL"},
        actor=actor,
        project=project,
    )
    assert bound.is_valid(), bound.errors
    client.force_login(actor)
    response = client.post(
        "/api/v1/tasks/",
        {"project": str(project.pk), "title": "Minimal API"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    task = Task.objects.get(pk=response.json()["id"])
    assert task.parent_id is task.assignee_id is task.start_date is task.due_date is None
    assert workspace_data(project, actor)["tasks"][0]["assignee_name"] == gettext("Unassigned")
    for tab in ("kanban", "work"):
        response = client.get(reverse("management:project-workspace", args=[project.pk, tab]))
        assert response.status_code == 200
        assert "Minimal API" in response.content.decode()
    project = update_project(actor=actor, project=project, gantt_enabled=True)
    assert client.get(reverse("management:project-workspace", args=[project.pk, "gantt"])).status_code == 200


def test_switch_resets_only_defaults_and_validates_existing_tasks(project_setup):
    actor, original = project_setup
    task = create_task(actor=actor, project=original, title="Existing", assignee=actor)
    before = (task.parent_id, task.start_date, task.due_date, task.scheduling_mode)
    workflow = original.task_workflow
    project = update_project(
        actor=actor, project=original, approach="SCRUM", manager_role="TECHNICAL_LEAD", gantt_enabled=True
    )
    assert (
        project.kanban_enabled and not project.gantt_enabled and project.default_scheduling_mode == "MANUAL"
    )
    assert project.task_workflow == workflow
    task.refresh_from_db()
    assert (task.parent_id, task.start_date, task.due_date, task.scheduling_mode) == before
    standalone = create_task(actor=actor, project=project, title="Standalone")
    with pytest.raises(ValidationError) as error:
        update_project(actor=actor, project=project, approach="TRADITIONAL", manager_role="PROJECT_MANAGER")
    assert "approach" in error.value.message_dict
    project.refresh_from_db()
    assert project.is_agile
    from work.services import assign_task

    standalone = assign_task(actor=actor, task=standalone, assignee=actor)
    standalone = update_task(actor=actor, task=standalone, parent=task.parent)
    project = update_project(
        actor=actor, project=project, approach="TRADITIONAL", manager_role="PROJECT_MANAGER"
    )
    assert project.gantt_enabled and not project.kanban_enabled and project.default_scheduling_mode == "AUTO"
    standalone.refresh_from_db()
    assert standalone.scheduling_mode == "MANUAL" and standalone.start_date is None
    assert project.activities.filter(metadata__after__gantt_enabled="True").exists()


def test_switch_from_scrum_to_traditional_creates_missing_delivery(project_setup):
    actor, _ = project_setup
    project = new_project(project_setup, "SCRUM")
    assert not project.tasks.filter(structure_type="PACKAGE", parent__isnull=True).exists()
    project = update_project(
        actor=actor, project=project, approach="TRADITIONAL", manager_role="PROJECT_MANAGER"
    )
    assert project.tasks.filter(structure_type="PACKAGE", parent__isnull=True).count() == 1
    delivery = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
    child = create_task(
        actor=actor, project=project, title="Primeiro pacote", parent=delivery, assignee=actor
    )
    assert child.parent_id == delivery.pk


def test_traditional_and_nonproject_assignment_still_required(project_setup):
    actor, project = project_setup
    for scope in (project, None):
        with pytest.raises(ValidationError):
            create_task(actor=actor, project=scope, title="Missing assignment")
        with pytest.raises(ValidationError):
            Task.objects.create(project=scope, title="Direct missing assignment", created_by=actor)


def test_claim_and_settings_permissions_do_not_expand(project_setup, user_factory, client):
    actor, _ = project_setup
    project = new_project(project_setup)
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    task = create_task(actor=actor, project=project, title="Unassigned")
    outsider = user_factory()
    assert not can_claim_task(outsider, task)
    assert not can_view_task(outsider, task)
    with pytest.raises(PermissionDenied):
        claim_task(actor=outsider, task=task)
    with pytest.raises(PermissionDenied):
        update_project(actor=outsider, project=project, gantt_enabled=True)
    ProjectMember.objects.create(project=project, user=outsider, added_by=actor)
    assert not can_claim_task(outsider, task)  # Membership alone is insufficient.
    client.force_login(outsider)
    assert client.patch(
        f"/api/v1/portfolio/projects/{project.pk}/", {"gantt_enabled": True}, content_type="application/json"
    ).status_code in (403, 404)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_agile_claims(project_setup, user_factory):
    if connection.vendor != "postgresql":
        pytest.skip("Row locking requires PostgreSQL")
    actor, _ = project_setup
    project = new_project(project_setup)
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    other = user_factory(role=actor.role_assignments.first().role)
    ProjectMember.objects.create(project=project, user=other, unit=project.unit, added_by=actor)
    task = create_task(actor=actor, project=project, title="Claim once")
    barrier = Barrier(2)

    def claim(user):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                claim_task(actor=user, task=task)
                return "claimed"
            except TaskClaimConflict:
                return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(claim, [actor, other])) == ["claimed", "conflict"]


def test_settings_form_switch_and_api_creation(project_setup, client):
    from django.forms.models import model_to_dict

    from work.forms import ProjectForm

    actor, _ = project_setup
    project = new_project(project_setup, "TRADITIONAL")
    data = model_to_dict(project)
    data.update(approach="SCRUM", manager_role="TECHNICAL_LEAD")
    form = ProjectForm(data, instance=project, actor=actor)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["kanban_enabled"] and not form.cleaned_data["gantt_enabled"]
    assert form.cleaned_data["default_scheduling_mode"] == "MANUAL"
    project = update_project(actor=actor, project=project, **form.cleaned_data)
    assert project.is_agile and project.default_work_view == "kanban"
    client.force_login(actor)
    response = client.post(
        "/api/v1/portfolio/projects/",
        {
            "code": "API-AGILE",
            "title": "Agile via API",
            "description": "Minimal Agile project",
            "manager": actor.pk,
            "approach": "SCRUM",
            "manager_role": "TECHNICAL_LEAD",
            "planned_start": project.planned_start.isoformat(),
            "planned_end": project.planned_end.isoformat(),
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    created = Project.objects.get(pk=response.json()["id"])
    assert created.default_scheduling_mode == "MANUAL" and created.default_work_view == "kanban"
    assert not created.tasks.exists()


def test_claim_requires_matching_membership_and_preserves_pool_policy(project_setup, user_factory, unit):
    from work.models import TaskPoolPolicy

    actor, _ = project_setup
    project = new_project(project_setup, unit=unit)
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    role = actor.role_assignments.first().role
    other = user_factory(role=role)
    membership = ProjectMember.objects.create(project=project, user=other, unit=None, added_by=actor)
    task = create_task(actor=actor, project=project, title="Unit-scoped claim")
    assert not can_claim_task(other, task)
    membership.unit = unit
    membership.save()
    assert can_claim_task(other, task)
    other.is_active = False
    other.save()
    assert not can_claim_task(other, task)
    pooled = create_task(actor=actor, project=project, title="Configured pool", required_role=role)
    policy = TaskPoolPolicy.objects.create(
        unit=unit, required_role=role, self_claim_enabled=False, configured_by=actor
    )
    assert not can_claim_task(actor, pooled)
    policy.self_claim_enabled = True
    policy.save()
    assert can_claim_task(actor, pooled)
    assert pooled.unassigned_label == gettext("Task pool")


def test_agile_scheduling_errors_expand_and_keep_form_values(project_setup):
    actor, _ = project_setup
    project = new_project(project_setup)
    form = TaskForm(
        {
            "title": "Preserve draft",
            "priority": "NORMAL",
            "scheduling_mode": "MANUAL",
            "start_date": project.planned_end.isoformat(),
            "due_date": project.planned_start.isoformat(),
        },
        actor=actor,
        project=project,
    )
    assert not form.is_valid()
    assert form["title"].value() == "Preserve draft"
    layout = form_layout(form)
    scheduling = next(
        group for group in layout["sections"] if any(field.name == "start_date" for field in group["fields"])
    )
    assert scheduling["secondary"] and scheduling["open"]


def test_moving_task_uses_current_target_approach(project_setup):
    actor, target = project_setup
    stale_target = update_project(
        actor=actor, project=target, approach="SCRUM", manager_role="TECHNICAL_LEAD"
    )
    update_project(actor=actor, project=stale_target, approach="TRADITIONAL", manager_role="PROJECT_MANAGER")
    source = new_project(project_setup)
    task = create_task(actor=actor, project=source, title="Unassigned standalone")
    with pytest.raises(ValidationError):
        update_task(actor=actor, task=task, project=stale_target)
    task.refresh_from_db()
    assert task.project_id == source.pk and task.parent_id is None


@pytest.mark.parametrize("approach,mode", [("SCRUM", ""), ("TRADITIONAL", "MANUAL")])
def test_project_creation_form_keeps_explicit_scheduling_choice(project_setup, approach, mode):
    from work.forms import ProjectForm

    actor, project = project_setup
    form = ProjectForm(
        {
            "code": "FORM-DEFAULTS",
            "title": "Form defaults",
            "description": "Project",
            "manager": actor.pk,
            "approach": approach,
            "priority": "NORMAL",
            "manager_role": "TECHNICAL_LEAD" if approach == "SCRUM" else "PROJECT_MANAGER",
            "planned_start": project.planned_start.isoformat(),
            "planned_end": project.planned_end.isoformat(),
            "default_scheduling_mode": mode,
        },
        actor=actor,
    )
    assert form.is_valid(), form.errors
    created = create_project(actor=actor, **form.cleaned_data)
    assert created.default_scheduling_mode == "MANUAL"
    assert created.kanban_enabled == (approach == "SCRUM")
    assert "gantt_enabled" not in form.fields
