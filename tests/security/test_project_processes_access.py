"""Who may start, read and operate the process runs of a project, through the pages."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, Notification
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import process_editor, run_jobs
from tests.support.planning_helpers import plan_execution
from tests.support.project_processes import begin, person, world
from tests.support.project_processes import step_task as task_at
from work import services as work
from work.models import Project, ProjectMember
from work.permissions import can_manage_project
from work.project_services import simulate_schedule

actors = _fixture_actors
process = _fixture_process
world = world

pytestmark = pytest.mark.django_db


def test_a_member_without_the_projects_execute_right_cannot_start(world, client):
    w = world
    client.force_login(w.member)
    url = reverse("management:project-process-start", args=[w.project.pk])
    assert client.get(url).status_code == 403
    response = client.post(url, {"business_key": "X", "parent": w.delivery.pk, "start_key": "k"})
    assert response.status_code == 302  # the refusal goes back to the page as a message
    assert not w.project.process_instances.exists()


def test_the_manager_of_another_project_reads_nothing_of_this_ones_runs(world, client, user_factory):
    w = world
    instance = begin(w)
    other_manager = person(user_factory, AccessRole.objects.get(code="PM"), w.unit)
    today = timezone.localdate()
    other = work.create_project(
        actor=other_manager,
        code="PRJ-2",
        title="Other",
        description="Another project",
        manager=other_manager,
        unit=w.unit,
        planned_start=today,
        planned_end=today + timedelta(days=90),
        approach="TRADITIONAL",
    )
    plan_execution(project=other)
    assert not engine.can_read_data(other_manager, instance)
    client.force_login(other_manager)
    assert client.get(reverse("management:process-instance-detail", args=[instance.pk])).status_code == 404
    assert client.get(reverse("management:project-processes", args=[w.project.pk])).status_code == 404
    response = client.post(
        reverse("management:project-process-cancel", args=[w.project.pk, instance.pk]), {"reason": "No"}
    )
    assert response.status_code == 404
    response = client.get(f"/api/v1/portfolio/processes/instances/{instance.pk}/")
    assert response.status_code == 404 or response.json().get("variables") is None


def test_a_process_reader_off_the_team_does_not_open_the_projects_steps(world, client, user_factory):
    w = world
    instance = begin(w)
    reader = process_editor(user_factory, w.unit)
    reader_role = AccessRole.objects.get(code="PROCESS_EDIT_ONLY")
    reader_role.capabilities.add(Capability.objects.get(code="portfolio.projects.read"))
    client.force_login(reader)
    step = task_at(instance, "Prepare")
    assert client.get(reverse("management:task-detail", args=[step.pk])).status_code == 403
    assert client.get(reverse("management:project-processes", args=[w.project.pk])).status_code == 404
    # The instance page is the process's: it shows the run, not its variables.
    page = client.get(reverse("management:process-instance-detail", args=[instance.pk])).content.decode()
    assert 'id="variables-heading"' not in page


def test_the_project_manager_neither_retries_nor_corrects_a_run(world, client):
    w = world
    same = f"user:{w.member.pk}"
    instance = begin(w, responsibilities={"executor": same, "reviewer": same})
    step = task_at(instance, "Prepare")
    work.transition_task(actor=w.member, task=step, target_status="IN_PROGRESS")
    work.transition_task(actor=w.member, task=step, target_status="DONE")
    run_jobs()
    incident = instance.incidents.get()
    client.force_login(w.manager)
    detail = reverse("management:process-instance-detail", args=[instance.pk])
    client.post(reverse("management:process-incident-retry", args=[incident.pk]), HTTP_REFERER=detail)
    client.post(
        reverse("management:process-instance-correct", args=[instance.pk]),
        {"name": "x", "value": "1", "reason": "Fix"},
        HTTP_REFERER=detail,
    )
    incident.refresh_from_db()
    instance.refresh_from_db()
    assert incident.state == "OPEN" and "x" not in instance.variables


def _refused_every_manager_action(w, user, instance):
    """``user`` neither starts, cancels, changes who performs, gives a step to someone, plans its dates nor
    reads the variables of the project's processes."""
    project = Project.objects.get(pk=w.project.pk)
    instance.refresh_from_db()
    assert engine.can_start_in_project(user, w.process, project)
    assert not engine.project_processes(user, project).exists()
    with pytest.raises(PermissionDenied):
        engine.start_in_project(user, w.process, project, business_key="Y", parent=w.delivery)
    with pytest.raises(PermissionDenied):
        engine.cancel(user, instance, reason="Not needed")
    with pytest.raises(PermissionDenied):
        engine.change_responsibility(user, instance, key="executor", value=f"user:{w.operator.pk}")
    prepare = task_at(instance, "Prepare")
    with pytest.raises(PermissionDenied):
        work.assign_task(actor=user, task=prepare, assignee=w.operator)
    with pytest.raises(PermissionDenied, match="Only the project manager plans"):
        work.update_task(actor=user, task=prepare, due_date=prepare.due_date + timedelta(days=1))
    if can_manage_project(user, project):  # may reschedule the project, not its process steps
        changes = {
            str(prepare.pk): {"start": prepare.start_date, "end": prepare.due_date + timedelta(days=1)}
        }
        with pytest.raises(PermissionDenied, match="Only the project manager plans"):
            simulate_schedule(actor=user, project=project, changes=changes)
    assert not engine.can_read_data(user, instance)


def test_the_projects_creator_who_is_not_its_manager_gets_no_manager_action(world, user_factory):
    w = world
    same = f"user:{w.member.pk}"
    instance = begin(w, responsibilities={"executor": same, "reviewer": same})
    successor = person(user_factory, AccessRole.objects.get(code="PM"), w.unit)
    ProjectMember.objects.create(project=w.project, user=successor, unit=w.unit, added_by=w.manager)
    Project.objects.filter(pk=w.project.pk).update(manager=successor)  # w.manager created it
    _refused_every_manager_action(w, w.manager, instance)
    assert engine.can_read_data(successor, instance)
    step = task_at(instance, "Prepare")
    work.transition_task(actor=w.member, task=step, target_status="IN_PROGRESS")
    work.transition_task(actor=w.member, task=step, target_status="DONE")
    run_jobs()
    assert instance.incidents.exists()  # the new manager is told, not the creator
    told = "A process in your project stopped and its operators were told."
    assert Notification.objects.filter(recipient=successor, message=told).exists()
    assert not Notification.objects.filter(recipient=w.manager, message=told).exists()


def test_a_manager_without_the_projects_execute_right_gets_no_manager_action(world):
    w = world
    instance = begin(w)
    Project.objects.filter(pk=w.project.pk).update(manager=w.member)  # reads projects, doesn't run them
    _refused_every_manager_action(w, w.member, instance)
