"""Waiting for record events: catch and boundary events of the instance's own record, or of a record whose
id a variable holds, woken by the audit observer and checked on the record as saved when the job runs."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.jobs import handlers
from core.models import AuditEvent, BackgroundJob, Notification, OrganizationUnit
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, conditional, new_task, record_event, run_jobs, timer, wait
from tests.support.bpms import clock as _fixture_clock
from work import services as work
from work.models import Task, TaskFieldDefinition, TaskTemplate

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db

DONE = "state:status:DONE"
UNTIL_DONE = record_event("work.task", "created", then=(wait("IC-0802", "work.task", DONE),))
CREATE_TASK = (
    '<bpmn:extensionElements><govtic:param name="title" value="Follow-up" />'
    '<govtic:param name="to" value="owner" /></bpmn:extensionElements>'
)


def states(instance):
    instance.refresh_from_db()
    return {token.element_id: token.state for token in instance.tokens.all()}


def done(task):
    task.status, task.closed_at = "DONE", timezone.now()
    task.save()


def test_a_wait_for_its_own_task_passes_once_the_task_is_done_and_refreshes_its_record(actors, process):
    owner = actors[0]
    adopt(actors, process, UNTIL_DONE)
    request = new_task(owner, title="Request")
    run_jobs()
    instance = process.instances.get()
    subscription = instance.subscriptions.get()
    assert (subscription.kind, subscription.message_name, subscription.correlation) == (
        "EVENT",
        DONE,
        f"work.task:{request.pk}",
    )
    assert states(instance)["IC-0802"] == "WAITING"
    request.priority = "HIGH"
    request.save()  # another event of the task: nothing waits for it
    assert run_jobs() == []
    # As if the task had lost a template since the start: its fields are not kept.
    record = {**instance.variables["record"], "fields": {"approved": "yes"}}
    m.ProcessInstance.objects.filter(pk=instance.pk).update(variables={"record": record})
    work.transition_task(actor=owner, task=request, action="done")
    assert run_jobs() == [{"state": "COMPLETED"}]
    instance.refresh_from_db()
    assert instance.end_element == "EE-0809" and not instance.subscriptions.get().active
    record = instance.variables["record"]  # the record as saved now
    assert (record["status"], record["priority"], record["label"]) == ("DONE", "HIGH", "Request")
    assert "fields" not in record
    job = BackgroundJob.objects.get(unique_key__startswith=f"bpms-event:{subscription.pk}:")
    assert handlers["bpms.signal"](job.payload) == {"state": "COMPLETED", "dropped": str(subscription.pk)}


def test_a_record_already_in_the_awaited_state_passes_at_once(actors, process):
    """As a conditional event does: a task assigned at its creation has been received."""
    adopt(
        actors,
        process,
        record_event("work.task", "created", then=(wait("IC-0802", "work.task", "received"),)),
    )
    new_task(actors[0], title="Assigned at creation")
    run_jobs()
    instance = process.instances.get()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0809")
    held = f"bpms-event:{instance.subscriptions.get().pk}:held"
    assert BackgroundJob.objects.filter(unique_key=held).exists()


def test_a_wait_for_the_task_a_variable_names_wakes_when_that_task_is_done(actors, process):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(
                ("startEvent", "SE-0811"),
                element(
                    "serviceTask",
                    "ST-0812",
                    CREATE_TASK,
                    govtic__action="createTask",
                    govtic__result="created_task",
                ),
                wait("IC-0813", "work.task", DONE, govtic__correlation="created_task"),
                ("endEvent", "EE-0814"),
            )
        ),
    )
    instance = engine.start(owner, process)
    run_jobs()
    instance.refresh_from_db()
    created = Task.objects.get(pk=instance.variables["created_task"])
    assert instance.subscriptions.get().correlation == f"work.task:{created.pk}"
    work.transition_task(actor=owner, task=created, action="done")
    run_jobs()
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0814")
    assert "record" not in instance.variables  # it waited for another record than its own: none is kept


OUTSIDE_LINE = "The record is outside the process unit, the units above it and the units below it."


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no record", "This instance isn't about a record of the type Task: choose the record under Record."),
        (
            "a task",
            "This instance isn't about a record of the type Contract: choose the record under Record.",
        ),
        ("above", None),  # a createTask may put its task in a unit above the process unit
        ("no unit", None),  # the process unit is a root
        ("no unit, below a root", OUTSIDE_LINE),
        ("another root", OUTSIDE_LINE),
        ("malformed", "The record to wait for doesn't exist."),
        ("test run", "The record to wait for doesn't exist. A test run creates no records."),
    ],
)
def test_a_wait_takes_a_record_of_the_unit_line_and_else_opens_an_expression_incident(
    actors, process, unit, other_unit, case, message
):
    owner = actors[0]
    waited = wait("IC-0812", "work.task", DONE, govtic__correlation="t")
    start, steps, options = ("startEvent", "SE-0810"), [waited], {}
    if case in {"above", "no unit, below a root"}:
        unit.parent = OrganizationUnit.objects.create(code="ROOT", name="Root")
        unit.save()
    if case == "no record":
        steps = [wait("IC-0812", "work.task", DONE)]
    elif case == "a task":  # started for a task, created before the process is in force, by hand at its event
        start = element(
            "startEvent",
            "SE-0810",
            conditional("SE-0810"),
            govtic__objectType="work.task",
            govtic__trigger="created",
        )
        steps = [wait("IC-0812", "governance.contract", "state:renewal_decision:RENEW")]
        options = {"element_id": "SE-0810", "subject": new_task(owner, title="Request")}
    elif case == "malformed":
        options = {"variables": {"t": "not-an-id"}}
    elif case == "test run":  # its createTask creates nothing, so the variable holds no task id
        create = element(
            "serviceTask", "ST-0811", CREATE_TASK, govtic__action="createTask", govtic__result="t"
        )
        steps, options = [create, waited], {"is_test": True}
    else:
        where = {"above": unit.parent, "another root": other_unit}.get(case)
        elsewhere = Task.objects.create(title="Elsewhere", unit=where, assignee=owner)
        options = {"variables": {"t": str(elsewhere.pk)}}
    adopt(actors, process, definitions(chain(start, *steps, ("endEvent", "EE-0819"))))
    instance = engine.start(owner, process, **options)
    run_jobs()
    if message is None:
        assert not instance.incidents.exists() and instance.subscriptions.get().active
        return
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id, incident.message) == ("EXPRESSION", "IC-0812", message)
    assert not instance.subscriptions.exists()


BOUNDARIES = record_event(
    "work.task",
    "created",
    then=(element("userTask", "UT-0802", govtic__performer="owner"),),
    extra=wait(
        "BE-0803", "work.task", "state:status:CANCELLED", kind="boundaryEvent", attachedToRef="UT-0802"
    )
    + wait(
        "BE-0804",
        "work.task",
        "state:priority:HIGH",
        kind="boundaryEvent",
        attachedToRef="UT-0802",
        cancelActivity="false",
    )
    + element("endEvent", "EE-0805")
    + element("task", "T-0806")
    + element("endEvent", "EE-0807")
    + flow("SF-0808", "BE-0803", "EE-0805")
    + flow("SF-0810", "BE-0804", "T-0806")
    + flow("SF-0811", "T-0806", "EE-0807"),
)


def test_record_event_boundaries_interrupt_their_task_or_run_beside_it_each_time(actors, process):
    owner = actors[0]
    adopt(actors, process, BOUNDARIES)
    request = new_task(owner, title="Request")
    run_jobs()
    instance = process.instances.get()
    for priority in ("HIGH", "NORMAL", "HIGH"):  # becomes high twice
        request.priority = priority
        request.save()
    run_jobs()
    assert instance.tokens.filter(element_id="EE-0807", state="DONE").count() == 2
    assert states(instance)["UT-0802"] == "WAITING"
    step = Task.objects.get(source_type=engine.SOURCE)
    request.status, request.closed_at = "CANCELLED", timezone.now()
    request.save()
    run_jobs()
    step.refresh_from_db()
    instance.refresh_from_db()
    assert step.status == "CANCELLED" and states(instance)["UT-0802"] == "CANCELLED"
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0805")
    assert not instance.subscriptions.filter(active=True).exists()


GATEWAY = record_event(
    "work.task",
    "created",
    then=(element("eventBasedGateway", "GE-0802"), wait("IC-0803", "work.task", DONE)),
    extra=element("intermediateCatchEvent", "IC-0804", timer("IC-0804", "duration", "PT1H"))
    + element("endEvent", "EE-0805")
    + flow("SF-0806", "GE-0802", "IC-0804")
    + flow("SF-0807", "IC-0804", "EE-0805"),
)


@pytest.mark.parametrize("first", ["record", "timer"])
def test_an_event_based_gateway_takes_the_record_event_or_the_timer_that_comes_first(
    actors, process, clock, first
):
    owner = actors[0]
    adopt(actors, process, GATEWAY)
    request = new_task(owner, title="Request")
    run_jobs()
    instance = process.instances.get()
    if first == "record":
        work.transition_task(actor=owner, task=request, action="done")
        run_jobs()
        clock.tick(hours=2)  # the losing timer's job is a no-op
    else:
        clock.tick(hours=1)
        work.transition_task(actor=owner, task=request, action="done")
        assert run_jobs() == []  # nothing waits for it any more
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == (
        "COMPLETED",
        {"record": "EE-0809"}.get(first, "EE-0805"),
    )
    assert not instance.subscriptions.filter(active=True).exists()


def test_a_record_event_wait_takes_no_message(actors, process):
    """The message API delivers only to message waits, whatever name and key it is given."""
    adopt(actors, process, UNTIL_DONE)
    request = new_task(actors[0], title="Request")
    run_jobs()
    for key in (f"work.task:{request.pk}", str(request.pk)):
        with pytest.raises(ValidationError) as caught:
            engine.correlate(None, process, name=DONE, key=key, payload={})
        assert caught.value.code == "missing"
    assert process.instances.get().subscriptions.get().active


def test_a_record_the_engine_moves_wakes_no_wait(actors, process):
    """The instance's updateRecord moves its task to done while another path waits for that: no event."""
    owner = actors[0]
    split = record_event(
        "work.task",
        "created",
        then=(element("parallelGateway", "GP-0802"), wait("IC-0803", "work.task", DONE)),
        extra=element("userTask", "UT-0804", govtic__performer="owner")
        + element(
            "serviceTask",
            "ST-0805",
            '<bpmn:extensionElements><govtic:param name="action" value="done" /></bpmn:extensionElements>',
            govtic__action="updateRecord",
        )
        + element("endEvent", "EE-0806")
        + flow("SF-0807", "GP-0802", "UT-0804")
        + flow("SF-0808", "UT-0804", "ST-0805")
        + flow("SF-0810", "ST-0805", "EE-0806"),
    )
    adopt(actors, process, split)
    request = new_task(owner, title="Request")
    run_jobs()
    instance = process.instances.get()
    work.transition_task(actor=owner, task=Task.objects.get(source_type=engine.SOURCE), action="done")
    run_jobs()
    assert Task.objects.get(pk=request.pk).status == "DONE"
    assert (
        states(instance)["IC-0803"] == "WAITING" and instance.subscriptions.get(element_id="IC-0803").active
    )
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-event:").exists()


def test_a_wait_whose_event_no_longer_holds_when_its_job_runs_keeps_waiting(actors, process):
    """The job reads the record as saved when it runs: a task reopened since is not done."""
    adopt(actors, process, UNTIL_DONE)
    request = new_task(actors[0], title="Request")
    run_jobs()
    instance = process.instances.get()
    done(request)
    request.status, request.closed_at = "TODO", None
    request.save()
    assert run_jobs() == [
        {"state": "RUNNING", "waiting": "The record changed again; the event no longer holds."}
    ]
    assert instance.subscriptions.get().active
    done(request)
    assert run_jobs() == [{"state": "COMPLETED"}]


def test_a_wait_for_a_record_that_left_the_unit_line_keeps_waiting(actors, process, other_unit):
    """Units move: as every unit rule, the wait checks again when it fires that its record is in the line."""
    adopt(actors, process, UNTIL_DONE)
    request = new_task(actors[0], title="Request")
    run_jobs()
    instance = process.instances.get()
    request.unit = other_unit  # another root: outside the process unit line
    request.save()
    done(request)
    outside = "The record is outside the process unit, the units above it and the units below it."
    assert run_jobs() == [{"state": "RUNNING", "waiting": outside}]
    assert instance.subscriptions.get().active and "record" in instance.variables


def test_a_wait_condition_reads_the_waited_record_and_the_instance(actors, process):
    condition = "record.priority == 'HIGH' and business_key != ''"
    adopt(
        actors,
        process,
        record_event("work.task", "created", then=(wait("IC-0802", "work.task", DONE, condition=condition),)),
    )
    request = new_task(actors[0], title="Request")
    run_jobs()
    done(request)
    assert run_jobs() == [{"state": "RUNNING", "waiting": "The condition does not hold."}]
    request.status, request.closed_at, request.priority = "TODO", None, "HIGH"
    request.save()
    done(request)
    assert run_jobs() == [{"state": "COMPLETED"}]


def test_a_wait_for_its_own_templated_task_reads_the_fields_the_performer_filled_in(actors, process):
    """Its condition and, through the record variable, the steps after it see the template's fields as saved
    when the event comes, not as they were when the instance started."""
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Purchase")
    TaskFieldDefinition.objects.create(template=template, key="amount", label="Amount", field_type="NUMBER")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    adopt(
        actors,
        process,
        record_event(
            "work.task",
            "created",
            template=template,
            then=(
                wait("IC-0802", "work.task", DONE, condition="record.fields.amount > 1000"),
                element("exclusiveGateway", "GX-0803", default="SF-08030809"),
            ),
            extra=element("endEvent", "EE-0804")
            + flow("SF-0805", "GX-0803", "EE-0804", "record.fields.approved == 'yes'"),
        ),
    )
    request = new_task(owner, title="Purchase", template=template, custom_values={"approved": "no"})
    run_jobs()
    work.update_task(actor=owner, task=request, custom_values={"amount": 500, "approved": "yes"})
    work.transition_task(actor=owner, task=request, action="done")
    assert run_jobs() == [{"state": "RUNNING", "waiting": "The condition does not hold."}]
    request.refresh_from_db()
    request.status, request.closed_at = "TODO", None  # reopened
    request.save()
    work.update_task(actor=owner, task=request, custom_values={"amount": 1500, "approved": "yes"})
    work.transition_task(actor=owner, task=request, action="done")
    assert run_jobs() == [{"state": "COMPLETED"}]
    instance = process.instances.get()
    assert instance.end_element == "EE-0804"
    assert instance.variables["record"]["fields"] == {"amount": 1500, "approved": "yes"}


def test_a_wait_condition_that_cannot_be_evaluated_tells_the_owner_and_keeps_waiting(actors, process):
    owner = actors[0]
    adopt(
        actors,
        process,
        record_event(
            "work.task", "created", then=(wait("IC-0802", "work.task", DONE, condition="record.title + 1"),)
        ),
    )
    done(new_task(owner, title="Request"))
    error = "Arithmetic applies to numbers only (texts and lists can be added)."
    results = run_jobs()
    assert results[-1] == {"state": "RUNNING", "waiting": f"The condition cannot be evaluated: {error}"}
    notice = Notification.objects.get(dedup_key__startswith="bpms-condition:")
    assert (notice.recipient, notice.title, notice.message, notice.severity) == (
        owner,
        "Wait condition failed: BPM.IC-0802",
        error,
        "WARNING",
    )
    assert notice.link == reverse("management:process-detail", args=[process.pk]) + "#execution"


def test_the_observer_reads_the_waits_only_for_an_update_that_raises_an_event(
    actors, process, django_assert_num_queries
):
    adopt(
        actors,
        process,
        record_event("work.task", "state:priority:HIGH", then=(wait("IC-0802", "work.task", DONE),)),
    )
    new_task(actors[0], title="Urgent", priority="HIGH")
    run_jobs()
    assert process.instances.get().subscriptions.get().active  # a real wait, of another task
    task = {"title": "Request", "status": "TODO", "priority": "NORMAL", "assignee": None, "template": None}

    def event(action, before, after):
        return AuditEvent(
            object_type="work.task",
            object_id="x",
            action=action,
            before=before,
            after=after,
            occurred_at=timezone.now(),
        )

    with django_assert_num_queries(0):  # no event: nothing is read
        engine.observe(event("UPDATE", task, task | {"title": "Renamed"}))
    with django_assert_num_queries(1):  # the live triggers only: nothing waits for a record being created
        engine.observe(event("CREATE", {}, task))
    with django_assert_num_queries(2):  # the live triggers and the waits, each through its index
        engine.observe(event("UPDATE", task, task | {"status": "DONE"}))
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-event:").exists()
