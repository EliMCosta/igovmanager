"""Executable process shortcuts for engine tests: a deployment in force, the engine job runner, an
engine clock, timer elements and record-event models."""

from datetime import timedelta
from unittest.mock import patch
from xml.sax.saxutils import escape

import pytest
from django.utils import timezone

from core.jobs import handlers, load_handlers
from core.models import AccessRole, BackgroundJob, Capability, JobStatus, RoleAssignment
from governance import models as m
from governance.services import bpm
from tests.support.bpm import approve, start
from tests.support.bpmn import chain, definitions, element
from tests.support.planning_helpers import plan_execution
from work import services as work


def implement(actors, process, xml):
    """A new improvement cycle whose approved executable TO BE is ``xml``: (cycle, delivery), implementing."""
    author, reviewer = actors
    cycle = start(author, process)
    if as_is := cycle.revisions.filter(purpose="AS_IS").first():  # a process with a baseline has none
        approve(author, reviewer, as_is)
        cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    revision = cycle.revisions.get(purpose="TO_BE")
    revision = bpm.save_revision(author, revision, xml=xml, version=revision.version)
    approve(author, reviewer, revision)
    cycle.refresh_from_db()
    return cycle, delivery


def adopt(actors, process, xml):
    """``xml`` approved and adopted by the process owner (the non-critical path): its deployment is live."""
    author = actors[0]
    cycle, delivery = implement(actors, process, xml)
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "adopt", evidence="Procedure accepted", version=cycle.version)
    return m.ProcessDeployment.objects.get(revision=cycle.selected)


def process_editor(user_factory, *units):
    """A user who reads and updates processes in ``units`` but cannot execute them: not an operator."""
    role = AccessRole.objects.create(code="PROCESS_EDIT_ONLY", name="Edit processes")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.update"])
    )
    editor = user_factory(role=None)
    for unit in units:
        RoleAssignment.objects.create(user=editor, role=role, unit=unit)
    return editor


def run_jobs():
    """Runs the due engine jobs (steps and HTTPS calls) through their handler, as the worker would,
    until none is left."""
    load_handlers()
    results = []
    pending = BackgroundJob.objects.filter(
        job_type__in=["bpms.signal", "bpms.http"], status=JobStatus.PENDING
    )
    while job := pending.filter(run_at__lte=timezone.now()).order_by("run_at", "created_at", "pk").first():
        job.result = handlers[job.job_type](job.payload) or {}
        job.status, job.finished_at = JobStatus.SUCCEEDED, timezone.now()
        job.save(update_fields=["result", "status", "finished_at", "updated_at"])
        results.append(job.result)
    return results


@pytest.fixture
def clock():
    """Engine time once a test sets ``now`` (real time while None); jobs run once their run_at is reached."""
    real = timezone.now

    class Clock:
        now = None

        def tick(self, **delta):
            self.now = (self.now or real()) + timedelta(**delta)
            run_jobs()

    clock = Clock()
    with patch("django.utils.timezone.now", side_effect=lambda: clock.now or real()):
        yield clock


def timer(ident, kind, value):
    tag = {"date": "timeDate", "duration": "timeDuration", "cycle": "timeCycle"}[kind]
    return f'<bpmn:timerEventDefinition id="TED_{ident[-4:]}"><bpmn:{tag}>{value}</bpmn:{tag}></bpmn:timerEventDefinition>'


def boundary(ident, host, kind, value, *, cancel=True):
    options = {} if cancel else {"cancelActivity": "false"}
    return element("boundaryEvent", ident, timer(ident, kind, value), attachedToRef=host, **options)


def record_event(object_type, trigger, *, condition="", template=None, then=()):
    """A model started at SE-0801 by the record event ``trigger`` of ``object_type`` (a task of ``template``
    only, when given, while ``condition`` holds), then ``then`` and the end EE-0809."""
    condition = (
        condition
        and f'<bpmn:condition xsi:type="bpmn:tFormalExpression">{escape(condition)}</bpmn:condition>'
    )
    attributes = {"govtic__objectType": object_type, "govtic__trigger": trigger}
    if template is not None:
        attributes["govtic__filter"] = template.pk
    definition = f'<bpmn:conditionalEventDefinition id="CED_1">{condition}</bpmn:conditionalEventDefinition>'
    return definitions(
        chain(element("startEvent", "SE-0801", definition, **attributes), *then, ("endEvent", "EE-0809"))
    )
