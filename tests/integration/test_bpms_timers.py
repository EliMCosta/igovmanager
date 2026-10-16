from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from core.jobs import handlers, load_handlers
from core.models import BackgroundJob
from governance import models as m
from governance.services import bpm
from governance.services import bpms_engine as engine
from governance.services.bpms_expr import add_months
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, boundary, run_jobs, timer
from tests.support.bpms import clock as _fixture_clock
from work import services as work
from work.models import Task

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db


def user_task(ident):
    return element("userTask", ident, govtic__performer="owner")


def begin(actor, process, **options):
    instance = engine.start(actor, process, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def task_at(instance, element_id):
    return Task.objects.get(
        source_key__startswith=f"governance.processtoken:{instance.tokens.get(element_id=element_id).pk}:"
    )


def states(instance):
    instance.refresh_from_db()
    return {token.element_id: token.state for token in instance.tokens.all()}


@pytest.mark.parametrize(
    ("kind", "value", "variables", "delay"),
    [
        ("duration", "PT2H", {}, timedelta(hours=2)),
        ("duration", "=wait", {"wait": "PT3H"}, timedelta(hours=3)),
        ("duration", "{wait}", {"wait": "PT3H"}, timedelta(hours=3)),
        ("duration", "PT{hours}H", {"hours": 2}, timedelta(hours=2)),
        ("date", "2999-01-01T09:00:00Z", {}, None),
        ("date", "2020-01-01T09:00:00Z", {}, timedelta(0)),  # already passed: due at once
    ],
)
def test_an_intermediate_timer_waits_until_it_is_due(actors, process, clock, kind, value, variables, delay):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(
                ("startEvent", "SE-0501"),
                element("intermediateCatchEvent", "IC-0502", timer("IC-0502", kind, value)),
                ("endEvent", "EE-0503"),
            )
        ),
    )
    started = clock.now = timezone.now()
    instance = engine.start(owner, process, variables=variables)
    run_jobs()
    waiting = instance.tokens.get(element_id="IC-0502")
    subscription = instance.subscriptions.get()
    due = started + delay if delay is not None else datetime.fromisoformat(value)
    assert (subscription.kind, subscription.element_id, subscription.token, subscription.due_at) == (
        "TIMER",
        "IC-0502",
        waiting,
        due,
    )
    job = BackgroundJob.objects.get(unique_key=f"bpms-timer:{subscription.pk}:0")
    assert job.run_at == due and job.payload["n"] == 0
    if delay:
        waiting.refresh_from_db()
        assert (waiting.state, waiting.wait, subscription.active) == ("WAITING", "EVENT", True)
    clock.now = max(clock.now, due)
    clock.tick()
    instance.refresh_from_db()
    subscription.refresh_from_db()
    assert (instance.state, instance.end_element, subscription.active) == ("COMPLETED", "EE-0503", False)


def test_a_timer_of_months_waits_a_calendar_month_of_local_time(actors, process, clock):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(
                ("startEvent", "SE-0501"),
                element("intermediateCatchEvent", "IC-0502", timer("IC-0502", "duration", "P1M")),
                ("endEvent", "EE-0503"),
            )
        ),
    )
    with timezone.override(UTC):
        clock.now = datetime(2999, 1, 31, 12, tzinfo=UTC)
        instance = engine.start(owner, process)
        run_jobs()
        due = instance.subscriptions.get().due_at
        assert due == datetime(2999, 2, 28, 12, tzinfo=UTC)  # the month has no 31st
        clock.tick(days=27, hours=23)
        assert states(instance)["IC-0502"] == "WAITING"
        clock.tick(hours=1)
        instance.refresh_from_db()
        assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0503")


def test_an_interrupting_boundary_cancels_its_task_and_takes_its_path(actors, process, clock):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), user_task("UT-0502"), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "UT-0502", "duration", "PT1H")
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    instance = begin(owner, process)
    task = task_at(instance, "UT-0502")
    clock.tick(minutes=59)
    assert states(instance)["UT-0502"] == "WAITING"
    clock.tick(minutes=1)
    task.refresh_from_db()
    assert task.status == "CANCELLED"
    assert states(instance) == {
        "SE-0501": "DONE",
        "UT-0502": "CANCELLED",
        "BE-0504": "DONE",
        "EE-0505": "DONE",
    }
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0505")
    assert not instance.incidents.exists()
    assert not instance.subscriptions.filter(active=True).exists()


def test_an_interrupting_boundary_cancels_its_subprocess_scope(actors, process, clock):
    owner = actors[0]
    inner = (
        chain(("startEvent", "SE-0511"), user_task("UT-0512"), ("endEvent", "EE-0513"))
        + boundary("BE-0514", "UT-0512", "duration", "PT5H", cancel=False)
        + element("endEvent", "EE-0515")
        + flow("SF-0516", "BE-0514", "EE-0515")
    )
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), element("subProcess", "SP-0502", inner), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "SP-0502", "duration", "PT1H")
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    instance = begin(owner, process)
    task = task_at(instance, "UT-0512")
    assert instance.subscriptions.filter(active=True).count() == 2
    clock.tick(hours=1)
    task.refresh_from_db()
    assert task.status == "CANCELLED"
    tokens = states(instance)
    assert (tokens["SP-0502"], tokens["UT-0512"], tokens["EE-0505"]) == ("CANCELLED", "CANCELLED", "DONE")
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0505")
    assert not instance.subscriptions.filter(active=True).exists()
    clock.tick(hours=5)
    assert "BE-0514" not in states(instance) and not instance.incidents.exists()


def test_a_non_interrupting_cycle_runs_a_parallel_path_three_times_while_the_host_continues(
    actors, process, clock
):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), user_task("UT-0502"), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "UT-0502", "cycle", "R3/PT1H", cancel=False)
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    instance = begin(owner, process)
    subscription = instance.subscriptions.get()
    assert subscription.repeats_left == 3
    clock.tick(hours=1)
    first = BackgroundJob.objects.get(unique_key=f"bpms-timer:{subscription.pk}:0")
    handlers["bpms.signal"](first.payload)  # delivered again: the worker crashed before recording it
    subscription.refresh_from_db()
    assert (instance.tokens.filter(element_id="BE-0504").count(), subscription.repeats_left) == (1, 2)
    for _hour in range(3):
        clock.tick(hours=1)
    paths = instance.tokens.filter(element_id="BE-0504")
    assert list(paths.values_list("state", "scope")) == [("DONE", None)] * 3
    assert instance.tokens.filter(element_id="EE-0505", state="DONE").count() == 3
    subscription.refresh_from_db()
    assert (subscription.active, subscription.repeats_left) == (False, 0)
    keys = BackgroundJob.objects.filter(unique_key__startswith="bpms-timer:").values_list(
        "unique_key", flat=True
    )
    assert sorted(keys) == [f"bpms-timer:{subscription.pk}:{n}" for n in range(3)]
    instance.refresh_from_db()
    assert instance.state == "RUNNING" and states(instance)["UT-0502"] == "WAITING"
    work.transition_task(actor=owner, task=task_at(instance, "UT-0502"), action="done")
    run_jobs()
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0503")


def test_a_task_done_before_its_interrupting_timer_is_due_completes_even_if_its_job_lags(
    actors, process, clock
):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), user_task("UT-0502"), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "UT-0502", "duration", "PT1H")
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    instance = begin(owner, process)
    clock.now = timezone.now() + timedelta(minutes=30)
    work.transition_task(actor=owner, task=task_at(instance, "UT-0502"), action="done")
    lagging = BackgroundJob.objects.filter(unique_key__startswith="bpms-task:")
    assert lagging.update(status="RETRY") == 1  # the module was disabled when it ran
    clock.tick(hours=1)
    assert states(instance) == {"SE-0501": "DONE", "UT-0502": "DONE", "EE-0503": "DONE"}
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0503")
    lagging.update(status="PENDING")
    run_jobs()
    assert states(instance)["UT-0502"] == "DONE" and not instance.incidents.exists()


def test_a_host_that_completes_first_or_a_cancelled_instance_leaves_its_timer_without_effect(
    actors, process, clock
):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), user_task("UT-0502"), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "UT-0502", "duration", "PT1H")
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    done = begin(owner, process)
    work.transition_task(actor=owner, task=task_at(done, "UT-0502"), action="done")
    run_jobs()
    assert not done.subscriptions.get().active
    cancelled = begin(owner, process)
    engine.cancel(owner, cancelled, reason="Withdrawn")
    assert not cancelled.subscriptions.get().active
    clock.tick(hours=2)
    assert states(done) == {"SE-0501": "DONE", "UT-0502": "DONE", "EE-0503": "DONE"}
    assert states(cancelled) == {"SE-0501": "DONE", "UT-0502": "CANCELLED"}
    assert (done.state, cancelled.state) == ("COMPLETED", "TERMINATED")
    assert not BackgroundJob.objects.filter(job_type="bpms.signal", status="PENDING").exists()


def timer_start(actors, process, kind, value):
    """A version of ``process`` starting at a timer; the version in force is verified first."""
    if cycle := process.bpm_cycles.order_by("-created_at").first():
        bpm.transition(
            actors[1], cycle, "verify", evidence="Cases", version=cycle.version, outcome="EFFECTIVE"
        )
    xml = chain(element("startEvent", "SE-0501", timer("SE-0501", kind, value)), ("endEvent", "EE-0502"))
    return adopt(actors, process, definitions(xml))


def start_timers():
    load_handlers()
    result = handlers["bpms.start_timers"]({})
    run_jobs()
    return result


def test_a_timer_start_fires_on_each_due_slot_until_its_cycle_ends(actors, process, clock):
    deployment = timer_start(actors, process, "cycle", "R2/PT1H")
    trigger = deployment.triggers.get()
    first = trigger.next_due
    assert first - timezone.now() < timedelta(hours=1, seconds=1)
    clock.now = first - timedelta(seconds=1)
    assert start_timers() == {"started": []} and not process.instances.exists()
    clock.now = first
    start_timers()
    instance = process.instances.get()
    assert (instance.state, instance.end_element, instance.started_by, instance.is_test) == (
        "COMPLETED",
        "EE-0502",
        None,
        False,
    )
    trigger.refresh_from_db()
    assert first < trigger.next_due <= first + timedelta(hours=1)
    assert start_timers() == {"started": []}
    clock.now = trigger.next_due
    start_timers()
    trigger.refresh_from_db()
    assert process.instances.count() == 2 and trigger.next_due is None


def test_a_timer_start_of_months_fires_a_month_after_the_deployment_and_a_month_on(actors, process, clock):
    deployment = timer_start(actors, process, "cycle", "R3/P1M")
    trigger = deployment.triggers.get()
    first = add_months(deployment.created_at, 1)
    assert trigger.next_due == first
    clock.now = first
    start_timers()
    trigger.refresh_from_db()
    assert process.instances.count() == 1 and trigger.next_due == add_months(first, 1)


def test_a_dated_timer_start_fires_once_and_a_long_gap_fires_once(actors, process, clock):
    trigger = timer_start(actors, process, "date", "2999-01-01T09:00:00Z").triggers.get()
    clock.now = trigger.next_due + timedelta(days=1)
    start_timers()
    trigger.refresh_from_db()
    assert process.instances.count() == 1 and trigger.next_due is None

    clock.now = None
    trigger = timer_start(actors, process, "cycle", "R5/PT1H").triggers.get()
    clock.now = trigger.next_due + timedelta(hours=2, minutes=30)  # three slots passed
    start_timers()
    trigger.refresh_from_db()
    assert process.instances.count() == 2
    assert clock.now < trigger.next_due <= clock.now + timedelta(hours=1)


def test_a_timer_start_is_skipped_while_suspended_or_no_longer_live(actors, process, clock):
    trigger = timer_start(actors, process, "cycle", "R5/PT1H").triggers.get()
    due = clock.now = trigger.next_due
    process.refresh_from_db()
    lifecycle = process.lifecycle
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    start_timers()
    assert not process.instances.exists()
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=lifecycle)
    clock.now = None
    timer_start(actors, process, "date", "2999-01-01T09:00:00Z")  # a new version in force
    clock.now = due
    with patch.object(engine, "lock_graph") as locked:  # nothing live is due: no lock taken
        start_timers()
    trigger.refresh_from_db()
    assert not process.instances.exists() and trigger.next_due == due
    assert not locked.called
