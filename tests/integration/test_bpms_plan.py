"""Planned steps: a list-of-steps instance makes every step's task at its start, dated by the plan, which its
tokens take on as they arrive, and projects its end against its target."""

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.services import bpms_engine as engine
from governance.services import bpms_plan
from governance.services.bpm_steps import xml_from_steps
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions
from tests.support.bpms import adopt, run_jobs
from tests.support.bpms import clock as _fixture_clock
from tests.support.project_processes import begin
from tests.support.project_processes import world as _fixture_world
from work import services as work
from work.models import Task
from work.project_services import WorkCalendar

actors = _fixture_actors
process = _fixture_process
world = _fixture_world
clock = _fixture_clock

pytestmark = pytest.mark.django_db


def step(name, predecessors=(), duration=None):
    return {
        "code": name,
        "name": name,
        "performer": "starter",
        "unit": "",
        "duration": duration,
        "due_in": "",
        "template": "",
        "presets": {},
        "predecessors": list(predecessors),
        "description": "",
        "decision": "",
        "separate_from": [],
        "evidence_required": False,
        "manual": False,
    }


# A, then B and C side by side, then D once both are done.
FORK_JOIN = [
    step("Step_1", duration=2),
    step("Step_2", ["Step_1"], duration=3),
    step("Step_3", ["Step_1"], duration=1),
    step("Step_4", ["Step_2", "Step_3"], duration=2),
]
NAMES = {"Step_1": "Draft", "Step_2": "Price", "Step_3": "Check", "Step_4": "Sign"}


@pytest.fixture
def planned(actors, process):
    steps = [step | {"name": NAMES[step["code"]]} for step in FORK_JOIN]
    adopt(actors, process, xml_from_steps(steps, [], process_code="P-0001", name="Purchase"))
    return process


def started(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def tasks(instance):
    """{step name: its task}."""
    return {instance.element_name(ident): task for ident, task in bpms_plan.tasks(instance).items()}


def expected(today):
    calendar = WorkCalendar.institutional()
    draft = (calendar.next_working(today), calendar.add(calendar.next_working(today), 1))
    price = (calendar.add(draft[1], 1), calendar.add(draft[1], 3))
    check = (calendar.add(draft[1], 1), calendar.add(draft[1], 1))
    sign = (calendar.add(price[1], 1), calendar.add(price[1], 2))
    return {"Draft": draft, "Price": price, "Check": check, "Sign": sign}


def test_the_start_plans_every_step_and_the_first_one_takes_its_task_on(actors, planned):
    owner = actors[0]
    target = timezone.localdate() + timedelta(days=60)
    instance = started(owner, planned, target_date=target)
    assert instance.planned
    found = tasks(instance)
    dates = expected(timezone.localdate())
    assert {name: (task.start_date, task.due_date) for name, task in found.items()} == dates
    assert {name: task.status for name, task in found.items()} == dict.fromkeys(dates, "TODO")
    assert Task.objects.filter(source_type=engine.SOURCE).count() == 4
    draft = instance.tokens.get(element_id=found["Draft"].source_key.rsplit(":", 1)[-1])
    assert found["Draft"].source_key == engine._task_key(draft)  # taken on by its token
    assert found["Draft"].assignee == owner and "planned" not in found["Draft"].source_snapshot
    for name in ("Price", "Check", "Sign"):  # planned: not reached yet
        assert found[name].source_object_id == str(instance.pk) and found[name].source_snapshot["planned"]
    assert (instance.baseline_end, instance.projected_end) == (dates["Sign"][1], dates["Sign"][1])
    assert (instance.target_date, instance.schedule_status) == (target, "ON_TRACK")


def test_a_step_is_refused_until_its_token_arrives_then_takes_on_the_same_task(actors, planned):
    owner = actors[0]
    instance = started(owner, planned)
    before = tasks(instance)
    with pytest.raises(ValidationError, match="This step starts after Draft."):
        work.transition_task(actor=owner, task=before["Price"], target_status="IN_PROGRESS")
    with pytest.raises(ValidationError, match="This step starts after Price, Check."):
        work.transition_task(actor=owner, task=before["Sign"], target_status="DONE")
    with pytest.raises(ValidationError, match="This step starts after Draft."):  # nor waits or is blocked
        work.transition_task(
            actor=owner, task=before["Check"], target_status="BLOCKED", justification="Input"
        )

    work.transition_task(actor=owner, task=before["Draft"], target_status="DONE")
    run_jobs()
    after = tasks(instance)
    assert {name: task.pk for name, task in after.items()} == {name: task.pk for name, task in before.items()}
    assert Task.objects.filter(source_type=engine.SOURCE).count() == 4
    for name in ("Price", "Check"):
        assert not after[name].source_snapshot.get("planned")
        assert after[name].source_object_id != str(instance.pk)
    work.transition_task(actor=owner, task=after["Price"], target_status="IN_PROGRESS")  # its gate is open
    assert after["Sign"].source_snapshot["planned"]


def test_a_completion_reprojects_the_steps_after_it_and_the_end_against_the_target(
    actors, planned, django_capture_on_commit_callbacks
):
    owner = actors[0]
    today = timezone.localdate()
    dates = expected(today)
    instance = started(owner, planned, target_date=dates["Sign"][1])
    draft = tasks(instance)["Draft"]
    with django_capture_on_commit_callbacks(execute=True):  # done a day early: the rest moves earlier
        work.transition_task(actor=owner, task=draft, target_status="DONE")
    calendar = WorkCalendar.institutional()
    price = tasks(instance)["Price"]
    assert price.start_date == calendar.add(timezone.localdate(draft.closed_at or timezone.now()), 1)
    assert price.start_date < dates["Price"][0]
    instance.refresh_from_db()
    assert instance.projected_end < dates["Sign"][1] and instance.schedule_status == "ON_TRACK"
    assert instance.baseline_end == dates["Sign"][1]  # the baseline stays

    later = today + timedelta(days=30)  # nobody started the next steps for a month
    bpms_plan.reproject(instance.pk, today=later)
    instance.refresh_from_db()
    moved = tasks(instance)
    assert moved["Price"].start_date == calendar.next_working(later)
    assert moved["Sign"].due_date == instance.projected_end > instance.target_date
    assert instance.schedule_status == "LATE"


def test_the_daily_job_reprojects_running_planned_instances_only(actors, planned):
    instance = started(actors[0], planned)
    assert bpms_plan.reproject_all() == {"projected": 1, "failures": 0}
    engine.cancel(actors[0], instance, reason="Not needed")
    run_jobs()
    assert bpms_plan.reproject_all() == {"projected": 0, "failures": 0}


def test_cancelling_closes_the_planned_tasks_too(actors, planned):
    owner = actors[0]
    instance = started(owner, planned)
    engine.cancel(owner, instance, reason="Not needed")
    run_jobs()
    assert {task.status for task in tasks(instance).values()} == {"CANCELLED"}
    instance.refresh_from_db()
    assert instance.state == "TERMINATED"


@pytest.mark.parametrize("weekday", [0, 5], ids=["working-day", "weekend"])
def test_a_project_instance_plans_its_steps_in_the_project(world, clock, weekday):
    w = world
    now = timezone.now()
    clock.now = now + timedelta(days=(weekday - timezone.localdate().weekday()) % 7)
    instance = begin(w)
    assert instance.planned
    found = tasks(instance)
    calendar = WorkCalendar(w.project)
    today = timezone.localdate()
    planned_start = calendar.next_working(today)
    prepare, review = found["Prepare"], found["Review"]
    for task in (prepare, review):
        assert (task.project, task.parent) == (w.project, w.delivery)
    # Prepare is reached now, even on a weekend: actual arrival starts its Due in.
    # Review has not been reached; it keeps the future dates of the working-day plan.
    deadline = calendar.add(today, 2)
    assert (prepare.start_date, prepare.due_date, prepare.deadline) == (today, deadline, deadline)
    assert (review.start_date, review.due_date) == (
        calendar.add(planned_start, 1),
        calendar.add(planned_start, 1),
    )
    assert review.source_snapshot["planned"] and review.assignee is None  # its pool, set on arrival
    assert review.required_role_id == "BPM_TEST"


def test_a_model_that_is_not_a_list_of_steps_makes_each_task_on_arrival(actors, process):
    xml = definitions(
        chain(
            ("startEvent", "SE-0001"),
            ("userTask", "UT-0002", {"govtic__performer": "starter", "name": "Draft"}),
            ("task", "TK-0003", {"name": "Wait"}),
            ("userTask", "UT-0004", {"govtic__performer": "starter", "name": "Sign"}),
            ("endEvent", "EE-0099"),
        )
    )
    other = another(process, "BPN")
    adopt(actors, other, xml)
    instance = started(actors[0], other)
    assert not instance.planned and instance.projected_end is None
    task = Task.objects.get(source_type=engine.SOURCE)
    assert "instance" not in task.source_snapshot and task.start_date is None


def test_a_step_whose_performer_is_not_known_at_the_start_gets_its_task_when_reached(actors, process):
    steps = [
        step("Step_1") | {"name": "Draft"},
        step("Step_2", ["Step_1"]) | {"name": "Sign", "performer": "=signer"},
    ]
    adopt(actors, process, xml_from_steps(steps, [], process_code="P-0001", name="Purchase"))
    owner = actors[0]
    instance = started(owner, process)
    assert list(tasks(instance)) == ["Draft"]  # no one to give Sign to yet
    # Reached, without a Due in or a planned duration: no due date outside projects, as any process task.
    assert tasks(instance)["Draft"].due_date is None
    work.transition_task(actor=owner, task=tasks(instance)["Draft"], target_status="DONE")
    run_jobs()
    incident = instance.incidents.get()
    assert (instance.element_name(incident.element_id), incident.kind) == ("Sign", "EXPRESSION")
    assert list(tasks(instance)) == ["Draft"]


def test_a_planned_task_whose_step_waits_in_an_incident_is_not_waited_for(actors, process):
    steps = [
        step("Step_1") | {"name": "Draft", "due_in": "{wait}"},
        step("Step_2", ["Step_1"]) | {"name": "Sign"},
    ]
    adopt(actors, process, xml_from_steps(steps, [], process_code="P-0001", name="Purchase"))
    owner = actors[0]
    instance = started(owner, process, variables={"wait": "next week"})
    assert instance.incidents.get().kind == "EXPRESSION"  # its Due in is no duration: read on arrival only
    draft = tasks(instance)["Draft"]
    assert draft.source_snapshot["planned"]  # never taken on
    with pytest.raises(ValidationError, match="This process step is not waiting for this task any more."):
        work.transition_task(actor=owner, task=draft, target_status="IN_PROGRESS")
