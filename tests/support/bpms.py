"""Executable process shortcuts for engine tests: a deployment in force, the engine job runner, an
engine clock, timer elements, record-event models and record-event waits, and the actor of a write."""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch
from xml.sax.saxutils import escape

import pytest
from django.test import TestCase
from django.utils import timezone

from core.audit import audit_actor_id
from core.jobs import handlers, load_handlers
from core.localization import organization_locale
from core.models import AccessRole, BackgroundJob, Capability, JobStatus, RoleAssignment
from governance import models as m
from governance.services import bpm
from tests.support.bpm import approve, start
from tests.support.bpmn import chain, definitions, element
from tests.support.planning_helpers import plan_execution
from work import services as work
from work.models import Task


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
    return go_live(actors, *implement(actors, process, xml))


def go_live(actors, cycle, delivery):
    """The process owner adopts the version ``cycle`` implements once ``delivery`` is done: it goes live."""
    author = actors[0]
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
    until none is left: each as if it committed alone, so what it leaves for after its commit (its
    notices) runs before the next one, in the locale its handler sets, as at the worker's commit."""
    load_handlers()
    results = []
    pending = BackgroundJob.objects.filter(
        job_type__in=["bpms.signal", "bpms.http"], status=JobStatus.PENDING
    )
    while job := pending.filter(run_at__lte=timezone.now()).order_by("run_at", "created_at", "pk").first():
        with organization_locale(), TestCase.captureOnCommitCallbacks(execute=True):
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


@contextmanager
def acting(user):
    """The audited writes inside are ``user``'s: the person whose write raises a record event starts it."""
    token = audit_actor_id.set(user.pk)
    try:
        yield
    finally:
        audit_actor_id.reset(token)


def new_task(owner, **fields):
    """A task of ``owner``'s unit assigned to them, saved as any record (its events reach the processes)."""
    return Task.objects.create(unit=owner.role_assignments.get().unit, assignee=owner, **fields)


def conditional(ident, condition=""):
    """The conditional event definition of a record event of element ``ident``, with its optional condition."""
    condition = (
        condition
        and f'<bpmn:condition xsi:type="bpmn:tFormalExpression">{escape(condition)}</bpmn:condition>'
    )
    return f'<bpmn:conditionalEventDefinition id="CED_{ident[-4:]}">{condition}</bpmn:conditionalEventDefinition>'


def record_event(object_type, trigger, *, condition="", template=None, then=(), extra=""):
    """A model started at SE-0801 by the record event ``trigger`` of ``object_type`` (a task of ``template``
    only, when given, while ``condition`` holds), then ``then`` and the end EE-0809; ``extra`` holds more
    elements and flows (boundaries)."""
    attributes = {"govtic__objectType": object_type, "govtic__trigger": trigger}
    if template is not None:
        attributes["govtic__filter"] = template.pk
    start = element("startEvent", "SE-0801", conditional("SE-0801", condition), **attributes)
    return definitions(chain(start, *then, ("endEvent", "EE-0809")) + extra)


def wait(ident, object_type, trigger, *, condition="", kind="intermediateCatchEvent", **attributes):
    """A catch event (or a boundary, by ``kind``) waiting for the record event ``trigger`` of ``object_type``
    while ``condition`` holds: of the record whose id ``govtic__correlation`` gives, else the instance's."""
    return element(
        kind,
        ident,
        conditional(ident, condition),
        govtic__objectType=object_type,
        govtic__trigger=trigger,
        **attributes,
    )
