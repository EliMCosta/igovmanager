import pytest

from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, boundary, implement, run_jobs
from tests.support.bpms import clock as _fixture_clock
from work import services as work
from work.models import Task, TaskTemplate

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db

ROOT = '<bpmn:message id="MSG-0001" name="approved" /><bpmn:error id="ERR-0901" errorCode="REFUSED" />'
CALL = element("callActivity", "CA-0902", calledElement="CAL")
ERROR_END = element("endEvent", "EE-0913", '<bpmn:errorEventDefinition id="ED_0913" errorRef="ERR-0901" />')


def xml(*parts):
    return definitions("".join(parts), root=ROOT)


def caller(*extra, call=CALL):
    return xml(chain(("startEvent", "SE-0901"), call, ("endEvent", "EE-0903")), *extra)


CAUGHT = (
    element(
        "boundaryEvent",
        "BE-0904",
        '<bpmn:errorEventDefinition id="ED_0904" errorRef="ERR-0901" />',
        attachedToRef="CA-0902",
    ),
    element("endEvent", "EE-0905"),
    flow("SF-0906", "BE-0904", "EE-0905"),
)
WAITS = xml(
    chain(
        ("startEvent", "SE-0911"),
        element(
            "intermediateCatchEvent",
            "IC-0912",
            '<bpmn:messageEventDefinition id="MED_1" messageRef="MSG-0001" />',
        ),
        ("endEvent", "EE-0914"),
    )
)


@pytest.fixture
def callee(process):
    return another(process, "CAL")


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def refreshed(*instances):
    for instance in instances:
        instance.refresh_from_db()


def test_a_called_process_gets_the_variables_and_hands_its_own_back(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    parent = begin(owner, process, business_key="P-1", variables={"amount": 5})
    child = callee.instances.get()
    token = parent.tokens.get(element_id="CA-0902")
    assert (token.state, token.wait, token.child) == ("WAITING", "CHILD", child)
    assert (child.parent, child.parent_token, child.variables, child.business_key, child.is_test) == (
        parent,
        token,
        {"amount": 5},
        "P-1",
        False,
    )
    engine.correlate(None, callee, name="approved", key="P-1", payload={"approved": True})
    run_jobs()
    refreshed(parent, child)
    assert child.state == "COMPLETED"
    assert (parent.state, parent.variables) == ("COMPLETED", {"amount": 5, "approved": True})


def test_an_error_of_the_called_process_is_caught_by_the_call_activity_boundary(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, xml(chain(("startEvent", "SE-0911"), ERROR_END)))
    adopt(actors, process, caller(*CAUGHT))
    parent = begin(owner, process)
    child = callee.instances.get()
    assert (child.state, child.error_code) == ("FAILED", "REFUSED")
    assert not child.incidents.exists()  # the caller handles it
    assert (parent.state, parent.end_element) == ("COMPLETED", "EE-0905")
    assert parent.tokens.get(element_id="CA-0902").state == "CANCELLED"


def test_an_uncaught_error_of_the_called_process_fails_its_caller(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, xml(chain(("startEvent", "SE-0911"), ERROR_END)))
    adopt(actors, process, caller())
    parent = begin(owner, process)
    assert (parent.state, parent.error_code) == ("FAILED", "REFUSED")
    incident = parent.incidents.get()
    assert (incident.kind, incident.element_id) == ("UNHANDLED_ERROR", "CA-0902")


def test_the_called_instance_is_cancelled_with_its_caller_or_by_a_timer_boundary(
    actors, process, callee, clock
):
    owner = actors[0]
    adopt(actors, callee, WAITS)
    adopt(
        actors,
        process,
        caller(
            boundary("BE-0904", "CA-0902", "duration", "PT1H"),
            element("endEvent", "EE-0905"),
            flow("SF-0906", "BE-0904", "EE-0905"),
        ),
    )
    cancelled = begin(owner, process)
    engine.cancel(owner, cancelled, reason="Withdrawn")
    child = callee.instances.get(parent=cancelled)
    refreshed(child)
    assert child.state == "RUNNING"  # its own job terminates it
    run_jobs()
    refreshed(child)
    assert child.state == "TERMINATED" and not cancelled.incidents.exists()

    timed = begin(owner, process)
    clock.tick(hours=1)
    child = callee.instances.get(parent=timed)
    refreshed(timed, child)
    assert child.state == "TERMINATED"
    assert (timed.state, timed.end_element) == ("COMPLETED", "EE-0905")


def test_a_called_instance_cancelled_by_a_person_opens_a_call_incident(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    parent = begin(owner, process)
    engine.cancel(owner, callee.instances.get(), reason="Wrong case")
    run_jobs()
    incident = parent.incidents.get()
    assert (incident.kind, incident.element_id, incident.token.wait) == ("CALL", "CA-0902", "INCIDENT")


def test_calls_stop_ten_levels_deep(actors, process):
    owner = actors[0]
    adopt(actors, process, caller(call=element("callActivity", "CA-0902", calledElement="BPM")))
    begin(owner, process)
    assert process.instances.count() == 11  # the caller and ten levels of called instances
    incident = process.instances.get(incidents__isnull=False).incidents.get()
    assert (incident.kind, incident.message) == (
        "CALL",
        "Processes call each other more than 10 levels deep.",
    )


def test_a_task_template_call_is_a_task_performed_as_its_lane_says(actors, process):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Checklist")
    call = element("callActivity", "CA-0902", calledElement=f"task-template:{template.pk}", name="Check")
    lanes = (
        '<bpmn:laneSet id="LS-0921"><bpmn:lane id="LN-0922" govtic:performer="owner">'
        "<bpmn:flowNodeRef>CA-0902</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    adopt(actors, process, caller(lanes, call=call))
    instance = begin(owner, process)
    task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="CA-0902").pk))
    assert (task.template, task.assignee, task.title) == (template, owner, "Check")
    work.transition_task(actor=owner, task=task, action="done")
    run_jobs()
    refreshed(instance)
    assert instance.state == "COMPLETED"


def test_a_task_template_call_without_a_lane_performer_opens_an_incident(actors, process):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Checklist")
    adopt(
        actors,
        process,
        caller(call=element("callActivity", "CA-0902", calledElement=f"task-template:{template.pk}")),
    )
    incident = begin(owner, process).incidents.get()
    assert (incident.kind, incident.message) == ("EXPRESSION", "Choose who performs this task in the lane.")


def test_a_test_caller_calls_the_pilot_version_and_a_real_one_cannot(actors, process, callee):
    owner = actors[0]
    cycle, _delivery = implement(actors, callee, WAITS)  # a pilot only
    adopt(actors, process, caller())
    begin(owner, process, is_test=True)
    child = callee.instances.get()
    assert (child.is_test, child.deployment.revision) == (True, cycle.selected)
    real = begin(owner, process)
    incident = real.incidents.get()
    assert (incident.kind, incident.message) == ("CALL", "This process has no executable version in force.")


@pytest.mark.postgres
def test_a_call_locks_the_called_process_row_before_any_audited_write(actors, process, callee):
    """graph → instance → called process row → audit: a call cannot race a retirement, and the row
    is never waited for while the audit trail is held."""
    from core.jobs import handlers, load_handlers
    from core.models import BackgroundJob
    from tests.support.lock_order import AUDIT_LOCK, advisory, requested_in_order, row_lock

    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    instance = engine.start(actors[0], process)
    load_handlers()
    job = BackgroundJob.objects.get(unique_key=f"bpms-start:{instance.pk}")
    with requested_in_order(row_lock("governance_itprocess"), advisory(AUDIT_LOCK), "audit before the row"):
        handlers["bpms.signal"](job.payload)
    assert callee.instances.count() == 1


def test_a_called_process_moved_out_of_the_unit_line_is_a_call_incident(actors, process, callee, other_unit):
    from governance import models as m

    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    m.ITProcess.objects.filter(pk=callee.pk).update(unit=other_unit)
    parent = begin(actors[0], process)
    incident = parent.incidents.get()
    assert (incident.kind, incident.element_id) == ("CALL", "CA-0902")
    assert "outside the process unit" in incident.message and not callee.instances.exists()


def test_a_call_keeps_the_hop_count_so_a_call_and_message_loop_stops(actors, process, callee):
    """P (message start) calls C, C messages P's start: the hops carry through the call, the 11th
    start in a row is refused on C's send."""
    from governance import models as m

    start = element(
        "startEvent", "SE-0921", '<bpmn:messageEventDefinition id="MED_2" messageRef="MSG-0001" />'
    )
    adopt(actors, process, xml(chain(start, CALL, ("endEvent", "EE-0923"))))
    back = element("sendTask", "SD-0932", messageRef="MSG-0001", govtic__targetProcess="BPM")
    adopt(actors, callee, xml(chain(("startEvent", "SE-0931"), back, ("endEvent", "EE-0933"))))
    engine.correlate(None, process, name="approved", key="K", payload={})
    run_jobs()
    assert sorted(process.instances.values_list("hops", flat=True)) == list(range(11))
    incident = m.ProcessIncident.objects.get()
    assert (incident.instance.process, incident.instance.hops, incident.element_id) == (callee, 10, "SD-0932")
