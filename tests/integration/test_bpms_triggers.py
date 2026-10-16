from contextlib import contextmanager

import pytest

from core.audit import audit_actor_id
from core.jobs import handlers
from core.models import AuditEvent, BackgroundJob
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import adopt, implement, run_jobs
from work.models import Task, TaskTemplate

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

ROOT = '<bpmn:message id="MSG-0001" name="new task" />'
CONDITION = (
    '<bpmn:conditionalEventDefinition id="CED_1"><bpmn:condition xsi:type="bpmn:tFormalExpression">'
    "record.priority == 'HIGH'</bpmn:condition></bpmn:conditionalEventDefinition>"
)


def started_by(start):
    return definitions(chain(start, ("endEvent", "EE-0809")), root=ROOT)


def task_created(template):
    return started_by(
        element(
            "startEvent",
            "SE-0801",
            '<bpmn:messageEventDefinition id="MED_1" messageRef="MSG-0001" />',
            govtic__trigger="task.created",
            govtic__filter=str(template.pk),
        )
    )


PRIORITY_RAISED = started_by(
    element(
        "startEvent", "SE-0802", CONDITION, govtic__trigger="record.updated", govtic__objectType="work.task"
    )
)


def new_task(owner, **fields):
    return Task.objects.create(unit=owner.role_assignments.get().unit, assignee=owner, **fields)


@contextmanager
def acting(user):
    token = audit_actor_id.set(user.pk)
    try:
        yield
    finally:
        audit_actor_id.reset(token)


def test_a_task_of_the_filtered_template_starts_an_instance(actors, process):
    owner = actors[0]
    template, other = TaskTemplate.objects.create(name="Intake"), TaskTemplate.objects.create(name="Other")
    adopt(actors, process, task_created(template))
    with acting(owner):
        task = new_task(owner, title="Request", template=template, priority="HIGH")
        new_task(owner, title="Unrelated", template=other)
        new_task(  # the engine's own task: never a trigger (no loops)
            owner,
            title="Engine task",
            template=template,
            source_type="governance.processtoken",
            source_object_id="x",
            source_key="governance.processtoken:x:UT-0001",
        )
    run_jobs()
    instance = process.instances.get()
    assert (instance.subject_type, instance.subject_id, instance.business_key) == (
        "work.task",
        str(task.pk),
        str(task.pk),
    )
    assert instance.started_by == owner and instance.state == "COMPLETED"
    record = instance.variables["record"]
    assert set(record) == set(engine.TRIGGER_FIELDS["work.task"])
    assert (record["title"], record["priority"], record["template"]) == ("Request", "HIGH", str(template.pk))


def test_a_conditional_start_fires_on_the_false_to_true_edge_only(actors, process):
    adopt(actors, process, PRIORITY_RAISED)
    task = new_task(actors[0], title="Request")
    task.priority = "HIGH"
    task.save()
    run_jobs()
    assert process.instances.count() == 1
    task.title = "Request, renamed"
    task.save()  # still HIGH: true → true
    run_jobs()
    assert process.instances.count() == 1
    instance = process.instances.get()
    assert instance.started_by is None and instance.variables["record"]["priority"] == "HIGH"


@pytest.mark.parametrize("why", ["pilot only", "suspended"])
def test_a_trigger_is_skipped_when_its_deployment_is_not_live_or_the_process_is_suspended(
    actors, process, why
):
    if why == "pilot only":
        implement(actors, process, PRIORITY_RAISED)
    else:
        adopt(actors, process, PRIORITY_RAISED)
        m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    task = new_task(actors[0], title="Request")
    task.priority = "HIGH"
    task.save()
    assert run_jobs() == [{"skipped": True}]
    assert not process.instances.exists()


def test_the_observer_reads_nothing_for_unrelated_events(actors, process, django_assert_num_queries):
    adopt(actors, process, PRIORITY_RAISED)
    with django_assert_num_queries(0):
        engine.observe(AuditEvent(object_type="core.organizationunit", action="UPDATE", after={}, before={}))
        engine.observe(AuditEvent(object_type="work.task", action="DELETE", after={}, before={}))
    with django_assert_num_queries(1):  # one indexed read of the triggers
        engine.observe(AuditEvent(object_type="work.project", action="UPDATE", after={}, before={}))
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:").exists()


def test_a_trigger_job_run_again_starts_no_second_instance(actors, process):
    adopt(actors, process, PRIORITY_RAISED)
    task = new_task(actors[0], title="Request")
    task.priority = "HIGH"
    task.save()
    run_jobs()
    instance = process.instances.get()
    job = BackgroundJob.objects.get(unique_key__startswith="bpms-trigger:")
    assert handlers["bpms.signal"](job.payload) == {"instance": str(instance.pk)}
    assert process.instances.count() == 1


def test_a_monitoring_failure_does_not_drop_a_trigger(actors, process, monkeypatch):
    from governance.services import process_execution

    def broken(event):
        raise RuntimeError("monitoring down")

    template = TaskTemplate.objects.create(name="Intake")
    adopt(actors, process, task_created(template))
    monkeypatch.setattr(process_execution, "OBSERVED", process_execution.OBSERVED | {("work.task", "CREATE")})
    monkeypatch.setattr(process_execution, "observe", broken)
    new_task(actors[0], title="Request", template=template)
    assert BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:").count() == 1
