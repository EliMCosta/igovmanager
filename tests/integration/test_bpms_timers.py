from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from core.jobs import handlers, load_handlers
from core.models import BackgroundJob, GovernanceSettings
from governance import models as m
from governance.services import bpm
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, boundary, go_live, implement, run_jobs, timer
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


def test_a_boundary_cycle_of_months_counts_every_repetition_from_when_its_task_began(actors, process, clock):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(("startEvent", "SE-0501"), user_task("UT-0502"), ("endEvent", "EE-0503"))
            + boundary("BE-0504", "UT-0502", "cycle", "R4/P1M", cancel=False)
            + element("endEvent", "EE-0505")
            + flow("SF-0506", "BE-0504", "EE-0505")
        ),
    )
    with timezone.override(UTC):
        clock.now = datetime(2999, 1, 31, 12, tzinfo=UTC)
        instance = begin(owner, process)
        subscription = instance.subscriptions.get()
        assert subscription.created_at == clock.now
        fired = []
        for _slot in range(5):  # the cycle has four
            if not subscription.active:
                break
            fired.append(subscription.due_at)
            clock.now = subscription.due_at
            run_jobs()
            subscription.refresh_from_db()
    assert fired == [
        datetime(2999, month, day, 12, tzinfo=UTC) for month, day in ((2, 28), (3, 31), (4, 30), (5, 31))
    ]
    assert instance.tokens.filter(element_id="EE-0505", state="DONE").count() == 4
    assert (subscription.repeats_left, instance.state) == (0, "RUNNING")


def test_every_slot_of_a_boundary_cycle_is_its_creation_plus_that_many_steps(actors, process, clock):
    """The first slot and the later ones come from the same anchor, to the microsecond, so no slot is found
    twice."""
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
    instance = begin(actors[0], process)
    subscription = instance.subscriptions.get()
    created = subscription.created_at
    assert subscription.due_at == created + timedelta(hours=1)
    clock.now = subscription.due_at
    run_jobs()
    subscription.refresh_from_db()
    assert subscription.due_at == created + timedelta(hours=2)
    clock.now = subscription.due_at
    run_jobs()
    subscription.refresh_from_db()
    assert (subscription.due_at, subscription.repeats_left) == (created + timedelta(hours=3), 1)


@pytest.mark.parametrize(
    ("kind", "value", "variables", "message"),
    [
        ("duration", "{wait}", {"wait": "next week"}, "Enter a duration such as P3D, PT4H or P2W."),
        (
            "date",
            "{when}",
            {"when": "soon"},
            "Enter a timer date such as 2026-11-01 or 2026-11-01T09:00:00Z.",
        ),
        ("cycle", "R{count}/PT1H", {}, "A cycle takes between 1 and 1,000 repetitions (R1 to R1000)."),
        (
            "cycle",
            "R{count}/PT1H",
            {"count": 1001},
            "A cycle takes between 1 and 1,000 repetitions (R1 to R1000).",
        ),
        ("duration", "P{n}M", {"n": 10**6}, "Durations are limited to 100 years."),
    ],
)
def test_a_timer_value_that_is_no_timer_opens_an_expression_incident_and_waits_for_nothing(
    actors, process, clock, kind, value, variables, message
):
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
    instance = begin(actors[0], process, variables=variables)
    incident = instance.incidents.get()
    assert (incident.kind, incident.element_id, incident.message) == ("EXPRESSION", "IC-0502", message)
    engine.retry(actors[0], incident)
    run_jobs()
    assert instance.incidents.filter(state="OPEN").get().message == message
    assert not instance.subscriptions.exists()  # neither failed attempt left a subscription behind
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-timer:").exists()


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


def rearm(deployment, live_at, next_due):
    """The deployment as if its version had gone live at ``live_at``, its trigger due at ``next_due``."""
    m.ProcessBaselineAdoption.objects.filter(revision_id=deployment.revision_id).update(created_at=live_at)
    m.ProcessStartTrigger.objects.filter(deployment=deployment).update(next_due=next_due)
    return deployment.triggers.get()


@pytest.mark.parametrize(
    ("kind", "value", "relative"),
    [
        ("duration", "PT1H", True),
        ("cycle", "R2/PT1H", True),
        ("date", "2999-01-01T09:00:00Z", False),
        ("cycle", "R2/2999-01-01T09:00:00Z/PT1H", False),
    ],
)
def test_a_timer_start_counts_from_going_live_unless_it_has_a_date(
    actors, process, clock, client, monkeypatch, kind, value, relative
):
    """Approved, then adopted three hours later: a duration or a cycle without a start date counts from the
    adoption; a date stays. The process page shows when it starts next once it is live."""
    clock.now = timezone.now()
    # Browser policy and Django's session store must observe the same simulated time.
    monkeypatch.setattr("core.sessions.time", lambda: timezone.now().timestamp())
    xml = definitions(
        chain(element("startEvent", "SE-0501", timer("SE-0501", kind, value)), ("endEvent", "EE-0502"))
    )
    cycle, delivery = implement(actors, process, xml)
    trigger = m.ProcessStartTrigger.objects.get(deployment__revision=cycle.selected)
    armed = trigger.next_due
    client.force_login(actors[0])
    url = reverse("management:process-detail", args=[process.pk])
    assert "next start" not in client.get(url).content.decode()  # a pilot's timer start never fires
    clock.now += timedelta(hours=3)
    deployment = go_live(actors, cycle, delivery)
    trigger.refresh_from_db()
    assert trigger.next_due == (deployment.adopted_at + timedelta(hours=1) if relative else armed)
    assert deployment.adopted_at == clock.now
    expired = client.get(url)
    assert expired.status_code == 302 and "/account/login/" in expired.url
    client.force_login(actors[0])
    response = client.get(url)
    assert response.status_code == 200
    page = response.content.decode()
    assert f"next start {date_format(timezone.localtime(trigger.next_due), 'SHORT_DATETIME_FORMAT')}" in page


def test_a_timer_start_cycle_counts_every_slot_from_going_live_and_does_not_drift(actors, process, clock):
    with timezone.override(UTC):
        deployment = timer_start(actors, process, "cycle", "R4/P1M")
        trigger = rearm(
            deployment, datetime(2999, 1, 31, 12, tzinfo=UTC), datetime(2999, 2, 28, 12, tzinfo=UTC)
        )
        fired = []
        for _slot in range(5):  # the cycle has four
            if not trigger.next_due:
                break
            fired.append(trigger.next_due)
            clock.now = trigger.next_due
            start_timers()
            trigger.refresh_from_db()
    assert fired == [
        datetime(2999, month, day, 12, tzinfo=UTC) for month, day in ((2, 28), (3, 31), (4, 30), (5, 31))
    ]
    assert process.instances.count() == 4


def test_a_timer_start_cycle_skips_the_slots_a_long_gap_passed_and_keeps_counting_from_going_live(
    actors, process, clock
):
    with timezone.override(UTC):
        deployment = timer_start(actors, process, "cycle", "R12/P1M")
        trigger = rearm(
            deployment, datetime(2999, 1, 31, 12, tzinfo=UTC), datetime(2999, 2, 28, 12, tzinfo=UTC)
        )
        clock.now = datetime(2999, 3, 15, tzinfo=UTC)  # the slot of 28 February is behind it
        start_timers()
        trigger.refresh_from_db()
    assert process.instances.count() == 1
    assert trigger.next_due == datetime(2999, 3, 31, 12, tzinfo=UTC)


def test_a_duration_timer_start_fires_once_a_duration_after_going_live(actors, process, clock):
    trigger = timer_start(actors, process, "duration", "PT2H").triggers.get()
    assert trigger.next_due == trigger.deployment.adopted_at + timedelta(hours=2)
    clock.now = trigger.next_due - timedelta(seconds=1)
    assert start_timers() == {"started": []}
    clock.now = trigger.next_due
    start_timers()
    trigger.refresh_from_db()
    assert process.instances.count() == 1 and trigger.next_due is None
    clock.now = clock.now + timedelta(days=1)
    assert start_timers() == {"started": []}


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


def _local_timer(actors, process, kind, value):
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


def _fires_when_due(actors, process, clock):
    clock.now = datetime(2999, 1, 31, 12, tzinfo=UTC)
    instance = engine.start(actors[0], process)
    run_jobs()
    clock.now = instance.subscriptions.get().due_at
    clock.tick(minutes=1)
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0503")


@pytest.mark.parametrize(("kind", "value"), [("duration", "P1M"), ("date", "2999-03-10")])
def test_a_timer_due_in_local_time_fires_when_due(actors, process, clock, kind, value):
    """Months and dates without a time are due in the organization's zone; the job's due compares as an
    instant with the stored UTC one (G05)."""
    _local_timer(actors, process, kind, value)
    local = "America/Sao_Paulo"
    profile = GovernanceSettings.load()
    profile.time_zone = local
    profile.save()
    with override_settings(TIME_ZONE=local), timezone.override(ZoneInfo(local)):
        _fires_when_due(actors, process, clock)


def test_a_date_timer_with_an_offset_fires_when_due(actors, process, clock):
    _local_timer(actors, process, "date", "2999-03-10T09:00:00-03:00")
    _fires_when_due(actors, process, clock)


def test_a_timer_job_queued_with_an_offset_due_still_fires(actors, process, clock):
    """A job queued before due was compared as an instant carries the typed offset in its payload."""
    _local_timer(actors, process, "duration", "PT2H")
    clock.now = datetime(2999, 1, 31, 12, tzinfo=UTC)
    instance = engine.start(actors[0], process)
    run_jobs()
    subscription = instance.subscriptions.get()
    job = BackgroundJob.objects.get(unique_key=f"bpms-timer:{subscription.pk}:0")
    job.payload["due"] = subscription.due_at.astimezone(ZoneInfo("America/Sao_Paulo")).isoformat()
    job.save(update_fields=["payload"])
    clock.now = subscription.due_at
    clock.tick(minutes=1)
    instance.refresh_from_db()
    assert (instance.state, instance.end_element) == ("COMPLETED", "EE-0503")
