import pytest
from django.core.exceptions import ValidationError

from core.models import OrganizationUnit
from governance import models as m
from governance.services import bpm
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another, approve, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, boundary, implement, process_editor, run_jobs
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


def passing(*pairs, **attributes):
    """A call activity CA-0902 of CAL with the (name, value) parameters."""
    entries = "".join(f'<govtic:param name="{name}" value="{value}" />' for name, value in pairs)
    inner = f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>"
    return element("callActivity", "CA-0902", inner, calledElement="CAL", **attributes)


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


def test_a_called_process_gets_the_declared_parameters_and_hands_one_result_back(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, WAITS)
    call = passing(
        ("amount", "=total * 2"),
        ("label", "Case {business_key}"),
        ("copy", "{total}"),
        govtic__result="answer",
    )
    adopt(actors, process, caller(call=call))
    parent = begin(owner, process, business_key="P-1", variables={"total": 5, "secret": "kept"})
    child = callee.instances.get()
    token = parent.tokens.get(element_id="CA-0902")
    assert (token.state, token.wait, token.child) == ("WAITING", "CHILD", child)
    assert (child.parent, child.parent_token, child.variables, child.business_key, child.is_test) == (
        parent,
        token,
        {"amount": 10, "label": "Case P-1", "copy": 5},  # only what the call declares
        "P-1",
        False,
    )
    engine.correlate(None, callee, name="approved", key="P-1", payload={"approved": True})
    run_jobs()
    refreshed(parent, child)
    assert child.state == "COMPLETED"
    assert (parent.state, parent.variables) == (
        "COMPLETED",
        {
            "total": 5,
            "secret": "kept",
            "answer": {"amount": 10, "label": "Case P-1", "copy": 5, "approved": True},
        },
    )


def test_a_call_without_parameters_or_result_shares_no_variables(actors, process, callee):
    owner = actors[0]
    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    parent = begin(owner, process, business_key="P-2", variables={"amount": 5})
    child = callee.instances.get()
    assert child.variables == {}
    engine.correlate(None, callee, name="approved", key="P-2", payload={"approved": True})
    run_jobs()
    refreshed(parent)
    assert (parent.state, parent.variables) == ("COMPLETED", {"amount": 5})


def test_standalone_calls_inherit_shared_responsibility_holders(actors, process, callee):
    binding = '<bpmn:extensionElements><govtic:responsibility key="handler" name="Handler" /></bpmn:extensionElements>'
    adopt(
        actors,
        callee,
        xml(
            binding,
            chain(
                ("startEvent", "SE-0911"),
                ("userTask", "UT-0912", {"govtic__performer": "binding:handler"}),
                ("endEvent", "EE-0914"),
            ),
        ),
    )
    adopt(actors, process, xml(binding, chain(("startEvent", "SE-0901"), CALL, ("endEvent", "EE-0903"))))
    parent = begin(actors[0], process, responsibilities={"handler": f"user:{actors[1].pk}"})
    child = callee.instances.get()
    assert child.responsibilities == parent.responsibilities
    token = child.tokens.get(element_id="UT-0912")
    task = Task.objects.get(source_type="governance.processtoken", source_object_id=str(token.pk))
    assert task.assignee_id == actors[1].pk
    assert not parent.incidents.exists() and not child.incidents.exists()


@pytest.mark.parametrize(
    ("pairs", "kind", "message"),
    [
        ([("a", "=1 / 0")], "EXPRESSION", "This expression cannot be evaluated: division by zero"),
        ([("a", "{rec}"), ("b", "{rec}")], "VARIABLES", "Process variables are limited to 256 KB."),
        ([("a", "{big}{big}")], "EXPRESSION", "Texts and lists are limited to 10,000 items."),
    ],
    ids=["expression", "size", "filled text"],
)
def test_parameters_that_fail_or_are_too_big_open_an_incident_without_calling(
    actors, process, callee, pairs, kind, message
):
    adopt(actors, callee, WAITS)
    adopt(actors, process, caller(call=passing(*pairs)))
    big = {f"k{i}": "x" * 9000 for i in range(22)}  # 198 KB: fine alone, not twice
    parent = begin(actors[0], process, variables={"rec": big, "big": "x" * 6000})
    incident = parent.incidents.get()
    assert (incident.kind, incident.element_id, incident.message) == (kind, "CA-0902", message)
    assert not callee.instances.exists()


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


def test_a_process_cannot_be_approved_calling_one_its_owner_cannot_operate(
    actors, process, callee, unit, user_factory
):
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    m.ITProcess.objects.filter(pk=callee.pk).update(unit=root, owner=user_factory(role=None))
    with pytest.raises(
        ValidationError, match="CA-0902: The owner of this process can't operate the process “CAL”."
    ):
        adopt(actors, process, caller())
    assert not process.deployments.exists()


def test_rights_lost_between_submission_and_approval_refuse_the_approval(
    actors, process, callee, unit, user_factory
):
    """The model compiled when it was submitted; the approval compiles it again and decides."""
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    revision = cycle.revisions.get(purpose="TO_BE")
    revision = bpm.save_revision(author, revision, xml=caller(), version=revision.version)
    revision = bpm.model_decision(author, revision, "submit", "", revision.version)  # the owner operates CAL
    m.ITProcess.objects.filter(pk=callee.pk).update(unit=root, owner=user_factory(role=None))
    with pytest.raises(
        ValidationError, match="CA-0902: The owner of this process can't operate the process “CAL”."
    ):
        bpm.model_decision(reviewer, revision, "approve", "Reviewed with the participants", revision.version)
    revision.refresh_from_db()
    assert revision.state == "REVIEW" and not process.deployments.exists()


def test_a_call_whose_process_owner_can_no_longer_operate_the_callee_is_a_call_incident(
    actors, process, callee, user_factory
):
    adopt(actors, callee, WAITS)
    adopt(actors, process, caller())
    # The owner changes after the approval: the new one reads and updates processes, but cannot execute them.
    m.ITProcess.objects.filter(pk=process.pk).update(owner=process_editor(user_factory, process.unit))
    parent = begin(actors[0], process)
    incident = parent.incidents.get()
    assert (incident.kind, incident.element_id) == ("CALL", "CA-0902")
    assert incident.message == "The owner of this process can't operate the process “CAL”."
    assert not callee.instances.exists()
