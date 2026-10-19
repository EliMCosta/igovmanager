"""Instances in projects: suspended with their paused project (and by their operators), calls, created tasks."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from core.models import AuditEvent
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import adopt, run_jobs, timer
from tests.support.bpms import clock as _fixture_clock
from tests.support.project_processes import available, begin, pool, step_task
from tests.support.project_processes import world as _fixture_world
from work import services as work
from work.models import Task

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process
world = _fixture_world

pytestmark = pytest.mark.django_db

EXECUTOR = '<bpmn:extensionElements><govtic:responsibility key="executor" name="Executor" /></bpmn:extensionElements>'


def pause(w):
    return work.transition_project(
        actor=w.manager, project=w.project, target_status="PAUSED", justification="Budget review"
    )


def reactivate(w):
    project = work.transition_project(actor=w.manager, project=w.project, target_status="ACTIVE")
    run_jobs()
    return project


def state(instance):
    instance.refresh_from_db()
    return instance.state


def step(ident="UT-0003", **attributes):
    return element("userTask", ident, name="Prepare", govtic__performer=pool(), **attributes)


def project_process(w, actors, code, *middle, root="", body=""):
    other = another(w.process, code)
    xml = definitions(body + chain(("startEvent", "SE-0001"), *middle, ("endEvent", "EE-0099")), root=root)
    available(actors, other, xml)
    return other


def test_a_timer_due_while_the_project_is_paused_fires_once_it_resumes(world, actors, clock):
    w = world
    other = project_process(
        w,
        actors,
        "TMR",
        element("intermediateCatchEvent", "IC-0002", timer("IC-0002", "duration", "PT1H")),
        step(),
    )
    instance = begin(w, process=other, responsibilities={})
    pause(w)
    assert state(instance) == "SUSPENDED"
    clock.tick(minutes=90)  # due during the pause: kept for the resume, not applied now
    assert not Task.objects.filter(project=w.project, title__startswith="Prepare").exists()
    assert instance.tokens.get(state="WAITING").wait == "EVENT"
    reactivate(w)
    assert state(instance) == "RUNNING"
    assert step_task(instance, "Prepare").status == "TODO"


def test_a_timer_not_due_at_the_resume_waits_its_time(world, actors, clock):
    w = world
    other = project_process(
        w,
        actors,
        "TMR",
        element("intermediateCatchEvent", "IC-0002", timer("IC-0002", "duration", "PT1H")),
        step(),
    )
    instance = begin(w, process=other, responsibilities={})
    pause(w)
    clock.tick(minutes=10)
    reactivate(w)
    assert instance.tokens.get(state="WAITING").wait == "EVENT"  # not early
    clock.tick(minutes=60)
    assert step_task(instance, "Prepare").status == "TODO"


def test_a_task_closed_and_a_message_sent_during_the_pause_apply_after_it(world, actors):
    w = world
    instance = begin(w)
    prepare = step_task(instance, "Prepare")
    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    work.transition_task(actor=w.member, task=prepare, target_status="DONE")  # its signal not run yet
    pause(w)
    run_jobs()
    assert instance.tokens.get(element_id=prepare.source_key.rsplit(":", 1)[-1]).state == "WAITING"
    waiting = project_process(
        w,
        actors,
        "MSG",
        element(
            "intermediateCatchEvent",
            "IC-0002",
            '<bpmn:messageEventDefinition id="MED_1" messageRef="MSG-0001" />',
        ),
        root='<bpmn:message id="MSG-0001" name="approved" />',
    )
    work.transition_project(actor=w.manager, project=w.project, target_status="ACTIVE")
    other = begin(w, process=waiting, responsibilities={}, business_key="Order 7")
    pause(w)
    result = engine.correlate(None, waiting, name="approved", key="Order 7", payload={"approved": True})
    assert result == {"instance": str(other.pk), "started": False}  # accepted as the subscription would
    run_jobs()
    assert state(other) == "SUSPENDED" and "approved" not in other.variables
    reactivate(w)
    assert state(other) == "COMPLETED" and other.variables["approved"] is True
    assert step_task(instance, "Review").status == "TODO"  # the closed Prepare moved its token on


def test_a_paused_project_refuses_to_complete_a_process_step(world):
    w = world
    instance = begin(w)
    prepare = step_task(instance, "Prepare")
    work.transition_task(actor=w.member, task=prepare, target_status="IN_PROGRESS")
    pause(w)
    with pytest.raises(ValidationError, match="The project is paused."):
        work.transition_task(actor=w.member, task=prepare, target_status="DONE")
    reactivate(w)
    work.transition_task(actor=w.member, task=prepare, target_status="DONE")


def test_cancelling_a_paused_project_ends_its_suspended_processes(world):
    w = world
    instance = begin(w)
    pause(w)
    with pytest.raises(ValidationError, match="still running"):
        work.transition_project(
            actor=w.manager, project=w.project, target_status="CANCELLED", justification="Dropped"
        )
    work.transition_project(
        actor=w.manager,
        project=w.project,
        target_status="CANCELLED",
        justification="Dropped",
        cancel_open_tasks=True,
    )
    assert state(instance) == "TERMINATED"
    assert not instance.deferred
    assert step_task(instance, "Prepare").status == "CANCELLED"


def test_operators_suspend_and_resume_an_instance_with_a_reason(world, client):
    w = world
    instance = begin(w)
    with pytest.raises(PermissionDenied):
        engine.suspend(w.manager, instance, reason="Wait")  # the manager pauses the project instead
    with pytest.raises(ValidationError, match="justification"):
        engine.suspend(w.operator, instance, reason=" ")
    client.force_login(w.operator)
    page = reverse("management:process-instance-detail", args=[instance.pk])
    assert "Suspend instance" in client.get(page).content.decode()
    client.post(
        reverse("management:process-instance-suspend", args=[instance.pk]), {"reason": "Supplier strike"}
    )
    assert state(instance) == "SUSPENDED"
    assert "Resume instance" in client.get(page).content.decode()
    suspended = AuditEvent.objects.get(object_id=str(instance.pk), action="WORKFLOW_BPMS_INSTANCE_SUSPENDED")
    assert suspended.metadata["reason"] == "Supplier strike"
    # Suspended by its operator, it stays suspended when the project pauses and resumes.
    pause(w)
    with pytest.raises(ValidationError, match="resume the project"):
        engine.resume(w.operator, instance, reason="Strike over")
    reactivate(w)
    assert state(instance) == "SUSPENDED"
    client.post(reverse("management:process-instance-resume", args=[instance.pk]), {"reason": "Strike over"})
    assert state(instance) == "RUNNING"
    assert AuditEvent.objects.filter(
        object_id=str(instance.pk), action="WORKFLOW_BPMS_INSTANCE_RESUMED"
    ).exists()
    with pytest.raises(ValidationError, match="Only a suspended instance"):
        engine.resume(w.operator, instance, reason="Again")


def caller(w, actors, called_xml, *, use=True):
    """A process of the project calling CHD (``called_xml``), which declares the executor too when it uses it."""
    called = another(w.process, "CHD")
    (available if use else adopt)(actors, called, called_xml)
    return project_process(
        w, actors, "CLR", element("callActivity", "CA-0002", calledElement="CHD"), body=EXECUTOR
    )


def test_a_called_process_runs_in_the_project_with_the_callers_holders(world, actors):
    w = world
    called = definitions(
        EXECUTOR
        + chain(
            ("startEvent", "SE-0001"),
            element("userTask", "UT-0002", name="Draft", govtic__performer="binding:executor"),
            ("endEvent", "EE-0099"),
        )
    )
    parent = begin(w, process=caller(w, actors, called), responsibilities={"executor": f"user:{w.member.pk}"})
    child = m.ITProcess.objects.get(code="CHD").instances.get()
    assert (child.parent, child.project, child.project_parent) == (parent, w.project, w.delivery)
    assert child.responsibilities == {"executor": f"user:{w.member.pk}"}
    draft = step_task(child, "Draft")
    assert (draft.project, draft.parent, draft.assignee) == (w.project, w.delivery, w.member)
    work.transition_task(actor=w.member, task=draft, target_status="IN_PROGRESS")
    work.transition_task(actor=w.member, task=draft, target_status="DONE")
    run_jobs()
    assert state(parent) == "COMPLETED"


def test_a_called_process_not_available_for_projects_stops_the_call(world, actors):
    w = world
    called = definitions(chain(("startEvent", "SE-0001"), step("UT-0002"), ("endEvent", "EE-0099")))
    parent = begin(
        w, process=caller(w, actors, called, use=False), responsibilities={"executor": f"user:{w.member.pk}"}
    )
    incident = parent.incidents.get()
    assert (incident.kind, incident.token.wait) == ("CALL", "INCIDENT")
    assert "isn't available for projects" in incident.message
    assert not m.ITProcess.objects.get(code="CHD").instances.exists()


def create_task(to):
    params = f'<govtic:param name="title" value="Follow-up" /><govtic:param name="to" value="{to}" />'
    return element(
        "serviceTask",
        "ST-0002",
        f"<bpmn:extensionElements>{params}</bpmn:extensionElements>",
        govtic__action="createTask",
        govtic__result="created",
    )


def test_a_created_task_lands_in_the_project_under_the_delivery(world, actors):
    w = world
    other = project_process(w, actors, "CRT", create_task(f"user:{w.member.pk}"))
    instance = begin(w, process=other, responsibilities={})
    assert state(instance) == "COMPLETED"
    task = Task.objects.get(pk=instance.variables["created"])
    assert (task.project, task.parent, task.assignee, task.unit_id) == (
        w.project,
        w.delivery,
        w.member,
        w.unit.pk,
    )
    created = AuditEvent.objects.get(object_id=str(task.pk), action="WORKFLOW_BPMS_TASK_CREATED")
    assert created.metadata == {"by_process": True, "instance": str(instance.pk)}


def test_a_created_task_for_someone_off_the_team_stops_the_process(world, actors):
    w = world
    other = project_process(w, actors, "CRT", create_task("owner"))
    instance = begin(w, process=other, responsibilities={})
    incident = instance.incidents.get()
    assert (instance.state, incident.kind) == ("RUNNING", "SERVICE")
    assert "isn't on the project team" in incident.message
    assert not Task.objects.filter(project=w.project, title="Follow-up").exists()
