"""Retention: what the daily purge clears of finished instances, and what it keeps."""

import json
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db.models import F
from django.utils import timezone

from core.models import AuditEvent, BackgroundJob, JobStatus, Notification
from core.review import notify
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import adopt, new_task, record_event, run_jobs
from tests.support.bpms import clock as _fixture_clock
from work.models import Task

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db

DAYS = 30  # the retention these tests configure


def deploy(actors, process):
    """A task the owner performs, with an interrupting message boundary that ends the instance."""
    boundary = element(
        "boundaryEvent",
        "BE-0714",
        '<bpmn:messageEventDefinition id="MED_0714" messageRef="MSG-0001" />',
        attachedToRef="UT-0712",
    )
    body = chain(
        ("startEvent", "SE-0711"),
        ("userTask", "UT-0712", {"govtic__performer": "owner"}),
        ("endEvent", "EE-0713"),
    )
    adopt(
        actors,
        process,
        definitions(
            body + boundary + element("endEvent", "EE-0715") + flow("SF-0716", "BE-0714", "EE-0715"),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        ),
    )


def waiting(owner, process, key):
    instance = engine.start(
        owner, process, variables={"taxpayer": f"TAXPAYER-{key}"}, business_key=f"CASE-{key}"
    )
    run_jobs()
    return instance


def ended(owner, process, key):
    """Its task is cancelled (an incident) and a message ends it, merging the payload."""
    instance = waiting(owner, process, key)
    task = Task.objects.get(source_object_id=str(instance.tokens.get(element_id="UT-0712").pk))
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    message = {"name": "paid", "key": f"CASE-{key}", "payload": {"card": f"CARD-{key}"}}
    engine.correlate(None, process, idempotency_key=f"K-{key}", **message)
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    return instance


def engine_jobs():
    return set(
        BackgroundJob.objects.filter(unique_key__startswith="bpms-").values_list("unique_key", flat=True)
    )


def engine_notices():
    return set(Notification.objects.filter(dedup_key__startswith="bpms-").values_list("dedup_key", flat=True))


def age(days):
    """Everything written so far, the ends of instances included, happened ``days`` earlier."""
    back = timedelta(days=days)
    m.ProcessInstance.objects.filter(ended_at__isnull=False).update(ended_at=F("ended_at") - back)
    BackgroundJob.objects.filter(finished_at__isnull=False).update(finished_at=F("finished_at") - back)
    Notification.objects.update(created_at=F("created_at") - back)


def test_the_retention_is_a_year_unless_configured(settings):
    assert settings.BPMS_RETENTION_DAYS == 365


def test_the_purge_clears_the_data_of_instances_that_ended_a_retention_period_ago(actors, process, settings):
    settings.BPMS_RETENTION_DAYS = DAYS
    owner = actors[0]
    deploy(actors, process)
    old, running = ended(owner, process, "A"), waiting(owner, process, "C")
    incident = old.incidents.get()
    assert incident.details == {"closed": "token cancelled"}
    assert old.variables == {"taxpayer": "TAXPAYER-A", "card": "CARD-A"}
    assert old.subscriptions.get().correlation == "CASE-A"
    age(DAYS + 1)
    recent = ended(owner, process, "B")
    age(DAYS - 1)
    tokens, events = old.tokens.count(), AuditEvent.objects.filter(object_id=str(old.pk)).count()

    gone = {f"bpms-start:{old.pk}", f"bpms-start:{running.pk}", f"bpms-msg:{process.pk}::K-A"}
    kept = {f"bpms-start:{recent.pk}", f"bpms-msg:{process.pk}::K-B"}
    assert gone | kept <= engine_jobs()
    told = {
        instance: {
            key for key in engine_notices() if key.startswith(f"bpms-incident:{instance.incidents.get().pk}:")
        }
        for instance in (old, recent)
    }
    assert all(told.values())  # the operators were told of the incidents of A and B
    assert len(engine_notices()) == 3 + len(told[old]) + len(told[recent])  # and a task notice each

    result = engine.purge()

    assert (result["instances"], result["incidents"], result["waits"]) == (1, 1, 1)
    assert gone.isdisjoint(engine_jobs()) and kept <= engine_jobs()  # finished long ago, running or not
    assert engine_notices() == {
        f"bpms-task:{recent.tokens.get(element_id='UT-0712').pk}:{actors[0].pk}",
        *told[recent],
    }
    for instance in (old, running, recent, incident):
        instance.refresh_from_db()
    assert (old.variables, incident.details, old.subscriptions.get().correlation) == ({}, {}, "")
    assert recent.variables == {"taxpayer": "TAXPAYER-B", "card": "CARD-B"}  # ended inside the period
    assert recent.incidents.get().details == {"closed": "token cancelled"}
    assert recent.subscriptions.get().correlation == "CASE-B"
    assert running.variables == {"taxpayer": "TAXPAYER-C"}  # still running, however old
    assert running.subscriptions.get().correlation == "CASE-C"
    # State, history and the incident's kind and message stay.
    assert (old.state, old.business_key, old.tokens.count()) == ("COMPLETED", "CASE-A", tokens)
    assert (incident.kind, incident.state) == ("TASK_CANCELLED", "RESOLVED") and incident.message
    assert AuditEvent.objects.filter(object_id=str(old.pk)).count() > events  # the purge is audited too

    # The trail never held the data, and the purge adds its digests only.
    events = AuditEvent.objects.filter(object_id__in=[str(old.pk), str(incident.pk)])
    trail = json.dumps(list(events.values_list("before", "after", "metadata")))
    for value in ("TAXPAYER-A", "CARD-A", "CASE-A", "token cancelled"):
        assert value not in trail
    for record, field in ((old, "variables"), (incident, "details")):
        purged = events.filter(object_id=str(record.pk), action="UPDATE").latest("id")
        assert purged.after[field].startswith("hmac-sha256:") and purged.after[field] != purged.before[field]


def test_the_purge_deletes_old_finished_engine_jobs_and_notices_only(actors, settings):
    settings.BPMS_RETENTION_DAYS = DAYS
    owner = actors[0]
    old, recent = timezone.now() - timedelta(days=DAYS + 1), timezone.now() - timedelta(days=DAYS - 1)

    def job(key, job_type, status, finished_at):
        return BackgroundJob.objects.create(
            job_type=job_type, status=status, finished_at=finished_at, unique_key=key
        )

    def notice(key, created_at):
        created = notify(owner, key=key, title="Notice", message="Message", link="/")
        Notification.objects.filter(pk=created.pk).update(created_at=created_at)

    gone = [
        job("gone-1", "bpms.signal", JobStatus.SUCCEEDED, old),
        job("gone-2", "bpms.http", JobStatus.DEAD, old),
        job("gone-3", "bpms.start_timers", JobStatus.SUCCEEDED, old),
    ]
    kept = [
        job("kept-1", "bpms.signal", JobStatus.SUCCEEDED, recent),
        job("kept-2", "bpms.signal", JobStatus.PENDING, None),
        job("kept-3", "bpms.signal", JobStatus.RETRY, None),
        job("kept-4", "bpms.http", JobStatus.RUNNING, None),
        job("kept-5", "export.generate", JobStatus.SUCCEEDED, old),
    ]
    notice("bpms-task:old:1", old)
    notice("bpms-notify:old:1", old)
    notice("bpms-incident:old", old)
    notice("bpms-task:recent:1", recent)
    notice("work-task:old", old)

    result = engine.purge()

    assert (result["jobs"], result["notices"]) == (len(gone), 3)
    assert not BackgroundJob.objects.filter(pk__in=[item.pk for item in gone]).exists()
    assert BackgroundJob.objects.filter(pk__in=[item.pk for item in kept]).count() == len(kept)
    assert set(Notification.objects.values_list("dedup_key", flat=True)) == {
        "bpms-task:recent:1",
        "work-task:old",
    }


def test_at_the_shortest_retention_a_date_event_starts_once_across_the_daily_purges(
    actors, process, settings, clock
):
    """The daily scan asks for a record's date on the event day and the six after it, and only the jobs of
    its first start answer: they finished just after midnight of the event day, and on the last day the
    purge runs late, before the scan. At the least retention the settings accept, they are still there."""
    settings.BPMS_RETENTION_DAYS = 8
    adopt(actors, process, record_event("work.task", "date:due_date:0"))
    first = timezone.localtime().replace(hour=0, minute=1, second=0, microsecond=0)
    new_task(actors[0], title="Renewal", due_date=first.date())
    for day in range(7):
        clock.now = first + timedelta(days=day, hours=23 if day else 0, minutes=58 if day else 0)
        engine.purge()
        engine.start_dates()
        run_jobs()
    assert process.instances.count() == 1


def test_a_client_idempotency_key_is_remembered_for_the_retention_period(actors, process, settings):
    settings.BPMS_RETENTION_DAYS = DAYS
    owner = actors[0]
    deploy(actors, process)
    waiting(owner, process, "A")
    message = {"name": "paid", "key": "CASE-A", "payload": {"card": "CARD-A"}, "idempotency_key": "K-A"}
    first = engine.correlate(None, process, **message)
    run_jobs()
    sent = BackgroundJob.objects.filter(unique_key=f"bpms-msg:{process.pk}::K-A")

    sent.update(finished_at=timezone.now() - timedelta(days=DAYS - 1))
    engine.purge()
    assert engine.correlate(None, process, **message) == first  # still the first result

    sent.update(finished_at=timezone.now() - timedelta(days=DAYS + 1))
    engine.purge()
    assert not sent.exists()
    with pytest.raises(ValidationError) as forgotten:
        engine.correlate(None, process, **message)  # a new message: the instance ended, nothing waits
    assert forgotten.value.code == "missing"


def test_the_purge_job_runs_while_the_processes_module_is_disabled(actors, process, settings):
    """Retention applies to the data already held, so unlike its bpms.* neighbours the job is not gated."""
    from core.jobs import handlers, load_handlers
    from core.models import ModuleConfiguration

    settings.BPMS_RETENTION_DAYS = DAYS
    deploy(actors, process)
    old = ended(actors[0], process, "A")
    age(DAYS + 1)
    load_handlers()
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})

    with pytest.raises(RuntimeError, match="processes module is disabled"):
        handlers["bpms.signal"]({"kind": "start", "instance": str(old.pk)})  # the module is off
    assert handlers["bpms.purge"]({})["instances"] == 1

    old.refresh_from_db()
    assert old.variables == {}


@pytest.mark.postgres
def test_the_purge_locks_the_graph_before_the_instance_rows(actors, process, settings):
    from tests.support.lock_order import GRAPH_LOCK, advisory, requested_in_order, row_lock

    settings.BPMS_RETENTION_DAYS = DAYS
    deploy(actors, process)
    ended(actors[0], process, "A")
    age(DAYS + 1)
    with requested_in_order(
        advisory(GRAPH_LOCK), row_lock("governance_processinstance"), "instance row locked before the graph"
    ):
        assert engine.purge()["instances"] == 1
