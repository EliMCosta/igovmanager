from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from core.jobs import handlers, load_handlers
from core.models import AuditEvent, BackgroundJob, GovernanceSettings, Notification, OrganizationUnit
from governance import models as m
from governance.services import bpms_engine as engine
from governance.services.bpms_events import CATALOG
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow
from tests.support.bpms import acting, adopt, conditional, implement, new_task, record_event, run_jobs
from tests.support.bpms import clock as _fixture_clock
from work import services as work
from work.models import Task, TaskFieldDefinition, TaskTemplate

actors = _fixture_actors
clock = _fixture_clock
process = _fixture_process

pytestmark = pytest.mark.django_db

HIGH = record_event("work.task", "state:priority:HIGH")
NOT_HELD = {"skipped": "The condition does not hold."}
OUTSIDE = {"skipped": "The record is outside the process unit and the units below it."}


def test_a_task_of_the_template_starts_an_instance_with_its_label_and_fields(actors, process, client):
    owner = actors[0]
    template, other = TaskTemplate.objects.create(name="Intake"), TaskTemplate.objects.create(name="Other")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    adopt(actors, process, record_event("work.task", "created", template=template))
    with acting(owner):
        task = new_task(
            owner,
            title="Request",
            template=template,
            priority="HIGH",
            custom_values={"approved": "yes", "budget": 900},  # ``budget``: not a field of the template
        )
        new_task(owner, title="Unrelated", template=other)
        new_task(  # the engine's own task: never a trigger (no loops)
            owner,
            title="Engine task",
            template=template,
            source_type=engine.SOURCE,
            source_object_id="x",
            source_key=f"{engine.SOURCE}:x:UT-0001",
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
    assert set(record) == {*CATALOG["work.task"].fields, "label", "fields"}
    assert (record["label"], record["priority"], record["template"]) == ("Request", "HIGH", str(template.pk))
    assert record["fields"] == {"approved": "yes"}
    assert instance.title == "Request"
    client.force_login(owner)
    page = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert "Record event: Task · created · Intake" in page


def test_a_request_gives_its_answers_as_variables_as_a_start_form_does(actors, process):
    """A task of the trigger's template, started by its event or by hand: its fields' values become variables
    of their keys too, except a reserved name, and stay in ``record.fields``."""
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Access request")
    for key in ("system", "business_key"):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title())
    adopt(actors, process, record_event("work.task", "created", template=template))
    answers = {"system": "ERP", "business_key": "ERP-7"}
    with acting(owner):
        request = new_task(
            owner, title="ERP access", template=template, custom_values={**answers, "other": 1}
        )
    run_jobs()
    by_hand = engine.start(owner, process, element_id="SE-0801", subject=request, is_test=True)
    for instance in (process.instances.get(is_test=False), by_hand):
        assert {key: value for key, value in instance.variables.items() if key != "record"} == {
            "system": "ERP"
        }
        assert instance.variables["record"]["fields"] == answers


def test_a_task_received_by_a_person_starts_once_per_assignment(actors, process):
    """Its claim and its reassignment each start an instance; its return to the pool does not."""
    owner, other = actors
    adopt(actors, process, record_event("work.task", "received"))
    with acting(owner):
        task = Task.objects.create(
            title="Pool request", unit=process.unit, required_role=owner.role_assignments.get().role
        )
        task.assignee, task.claimed_at = owner, timezone.now()  # claimed, as ``claim_task`` saves it
        task.save()
        run_jobs()  # each job reads the task as saved when it runs
        task = work.assign_task(actor=owner, task=task, assignee=other)
        run_jobs()
        task = work.return_task_to_pool(actor=owner, task=task, justification="Back to the desk")
        task.title = "Pool request, renamed"
        task.save()
        assert run_jobs() == []
    instances = process.instances.order_by("started_at", "pk")
    assert [instance.variables["record"]["assignee"] for instance in instances] == [owner.pk, other.pk]
    assert {instance.started_by for instance in instances} == {owner}


def test_a_state_event_reads_the_saved_record_in_its_condition(actors, process, unit):
    """The condition sees the contract as saved when the job runs, its amount as a number."""
    adopt(
        actors,
        process,
        record_event(
            "governance.contract", "state:renewal_decision:RENEW", condition="record.current_value > 1000"
        ),
    )
    supplier = m.Supplier.objects.create(legal_name="Hosting Ltd")
    contracts = [
        m.Contract.objects.create(
            number=number,
            year=2026,
            object="Hosting",
            supplier=supplier,
            unit=unit,
            current_value=Decimal(500),
        )
        for number in ("7", "8")
    ]
    for contract in contracts:
        contract.renewal_decision = "RENEW"
        contract.save()
    m.Contract.objects.filter(pk=contracts[1].pk).update(current_value=Decimal("1500.0000"))  # no event
    assert run_jobs().count(NOT_HELD) == 1
    instance = process.instances.get()
    assert instance.subject_id == str(contracts[1].pk)
    assert instance.variables["record"]["current_value"] == 1500
    assert instance.title == "8/2026 — Hosting Ltd"


def test_a_condition_reads_the_fields_of_the_template(actors, process):
    """A start for the tasks of a template reads their fields (and label) in its condition."""
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Approval")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    condition = "record.fields.approved == 'yes' and record.label != 'Draft'"
    adopt(actors, process, record_event("work.task", "created", template=template, condition=condition))
    for title, approved in (("Refused", "no"), ("Draft", "yes"), ("Accepted", "yes")):
        new_task(owner, title=title, template=template, custom_values={"approved": approved})
    assert run_jobs().count(NOT_HELD) == 2
    assert process.instances.get().title == "Accepted"


def test_a_failing_condition_tells_the_owner_once_a_day_and_starts_nothing(actors, process):
    owner = actors[0]
    adopt(actors, process, record_event("work.task", "created", condition="record.title + 1 > 2"))
    for title in ("Call Ana Souza", "Another request"):
        new_task(owner, title=title)
    error = "Arithmetic applies to numbers only (texts and lists can be added)."
    assert run_jobs() == [{"skipped": f"The condition cannot be evaluated: {error}"}] * 2
    assert not process.instances.exists()
    notice = Notification.objects.get(dedup_key__startswith="bpms-condition:")
    assert (notice.recipient, notice.title, notice.severity) == (
        owner,
        "Start condition failed: BPM.SE-0801",
        "WARNING",
    )
    assert notice.message == error
    assert notice.link == reverse("management:process-detail", args=[process.pk]) + "#execution"


def test_the_observer_reads_the_triggers_only_when_a_write_raises_an_event(
    actors, process, django_assert_num_queries
):
    template = TaskTemplate.objects.create(name="Intake")
    adopt(actors, process, record_event("work.task", "created", template=template))
    task = {"title": "Request", "status": "TODO", "priority": "NORMAL", "assignee": None, "template": None}
    with django_assert_num_queries(0):
        engine.observe(AuditEvent(object_type="core.organizationunit", action="CREATE", after={"code": "IT"}))
        engine.observe(
            AuditEvent(object_type="work.task", action="UPDATE", before=task, after=task | {"title": "B"})
        )
        engine.observe(AuditEvent(object_type="work.task", action="DELETE", before=task, after={}))
    with django_assert_num_queries(
        1
    ):  # one indexed read of the live triggers: none for a task without template
        engine.observe(AuditEvent(object_type="work.task", action="CREATE", before={}, after=task))
    assert not BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:").exists()


@pytest.mark.parametrize("why", ["pilot only", "suspended", "suspended after the event"])
def test_a_trigger_is_skipped_when_its_deployment_is_not_live_or_the_process_is_suspended(
    actors, process, why
):
    """Not live or suspended: no job; suspended between the event and its job: the job skips."""
    if why == "pilot only":
        implement(actors, process, HIGH)
    else:
        adopt(actors, process, HIGH)
    if why == "suspended":
        m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    new_task(actors[0], title="Request", priority="HIGH")
    if why == "suspended after the event":
        m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.SUSPENDED)
    skipped = {"skipped": "A suspended or retiring process starts no new instances."}
    assert run_jobs() == ([skipped] if why == "suspended after the event" else [])
    assert not process.instances.exists()


def test_a_state_event_starts_when_its_field_takes_the_value_only(actors, process):
    adopt(actors, process, HIGH)
    task = new_task(actors[0], title="Request")
    task.priority = "HIGH"
    task.save()
    task.title = "Request, renamed"
    task.save()  # still HIGH: no event
    run_jobs()
    instance = process.instances.get()
    assert instance.started_by is None and instance.variables["record"]["priority"] == "HIGH"


def test_a_trigger_job_run_again_starts_no_second_instance(actors, process, other_unit):
    """Run again after its start committed, the job names that start, even if the record changed since."""
    adopt(actors, process, HIGH)
    task = new_task(actors[0], title="Request", priority="HIGH")
    run_jobs()
    instance = process.instances.get()
    Task.objects.filter(pk=task.pk).update(unit=other_unit)  # now outside the process unit
    job = BackgroundJob.objects.get(unique_key__startswith="bpms-trigger:")
    assert handlers["bpms.signal"](job.payload) == {"instance": str(instance.pk)}
    assert process.instances.count() == 1


def test_a_monitoring_failure_does_not_drop_a_trigger(actors, process, monkeypatch):
    from governance.services import process_execution

    def broken(event):
        raise RuntimeError("monitoring down")

    template = TaskTemplate.objects.create(name="Intake")
    adopt(actors, process, record_event("work.task", "created", template=template))
    monkeypatch.setattr(process_execution, "OBSERVED", process_execution.OBSERVED | {("work.task", "CREATE")})
    monkeypatch.setattr(process_execution, "observe", broken)
    new_task(actors[0], title="Request", template=template)
    assert BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:").count() == 1


FOLLOW_UP = record_event(
    "work.task",
    "created",
    then=(
        element(
            "serviceTask",
            "ST-0803",
            '<bpmn:extensionElements><govtic:param name="title" value="Follow-up" />'
            '<govtic:param name="to" value="owner" /></bpmn:extensionElements>',
            govtic__action="createTask",
            govtic__result="task",
        ),
    ),
)


def test_records_the_engine_writes_start_no_processes(actors, process):
    """A process started by a created task whose service task creates a task: one instance, not a loop."""
    owner = actors[0]
    adopt(actors, process, FOLLOW_UP)
    with acting(owner):
        new_task(owner, title="Request")
    run_jobs()
    instance = process.instances.get()
    assert (instance.state, instance.is_test) == ("COMPLETED", False)
    assert Task.objects.get(pk=instance.variables["task"]).title == "Follow-up"
    assert BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:").count() == 1


def test_the_trigger_of_an_older_version_enqueues_nothing(actors, process):
    from governance.services import bpm

    old = adopt(actors, process, HIGH)
    cycle = process.bpm_cycles.get()
    bpm.transition(actors[1], cycle, "verify", evidence="Cases", version=cycle.version, outcome="EFFECTIVE")
    new = adopt(actors, process, HIGH)
    task = new_task(actors[0], title="Request", priority="HIGH")
    jobs = BackgroundJob.objects.filter(unique_key__startswith="bpms-trigger:", payload__record=str(task.pk))
    assert [job.payload["trigger"] for job in jobs] == [str(new.triggers.get().pk)]
    assert old.triggers.exists()


def test_a_task_reopened_before_its_job_and_completed_again_moves_its_token(actors, process):
    owner = actors[0]
    adopt(
        actors,
        process,
        definitions(
            chain(
                ("startEvent", "SE-0811"),
                ("userTask", "UT-0812", {"govtic__performer": "owner", "name": "Review"}),
                ("endEvent", "EE-0813"),
            )
        ),
    )
    instance = engine.start(owner, process)
    run_jobs()
    task = Task.objects.get(source_type=engine.SOURCE)
    task.status, task.closed_at = "DONE", timezone.now()
    task.save()
    task.status, task.closed_at = "TODO", None  # reopened before the job ran
    task.save()
    assert run_jobs() == [{"state": "RUNNING"}]
    task.status, task.closed_at = "DONE", timezone.now()
    task.save()
    assert run_jobs() == [{"state": "COMPLETED"}]
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"


def test_a_trigger_starts_only_for_records_of_its_unit_or_below(actors, process, unit):
    """A process of a unit below the root sees its unit and the units below it; a sibling's record
    or a record without a unit starts nothing."""
    from core.models import OrganizationUnit

    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    below = OrganizationUnit.objects.create(code="LOW", name="Below", parent=unit)
    sibling = OrganizationUnit.objects.create(code="SIB", name="Sibling", parent=root)
    adopt(actors, process, HIGH)
    for where in (sibling, None, root, below):
        Task.objects.create(title=f"Request {where}", unit=where, assignee=actors[0], priority="HIGH")
    assert run_jobs().count(OUTSIDE) == 3
    assert process.instances.get().subject_id == str(Task.objects.get(unit=below).pk)


def test_a_root_unit_process_sees_no_record_of_another_root(actors, process, other_unit):
    """Several roots: a process of one root sees its tree and records without a unit, not another
    root's records."""
    adopt(actors, process, HIGH)
    for where in (other_unit, None):
        Task.objects.create(title=f"Request {where}", unit=where, assignee=actors[0], priority="HIGH")
    assert run_jobs().count(OUTSIDE) == 1
    assert process.instances.get().subject_id == str(
        Task.objects.get(unit=None, title__startswith="Request").pk
    )


# Date events ----------------------------------------------------------------------------------

END = record_event("governance.contract", "date:current_end_date:-90")


def contract(unit, number, end, **fields):
    supplier = m.Supplier.objects.get_or_create(legal_name="Hosting Ltd")[0]
    return m.Contract.objects.create(
        number=number,
        year=2026,
        object="Hosting",
        supplier=supplier,
        unit=unit,
        current_end_date=end,
        **fields,
    )


def start_dates():
    load_handlers()
    result = handlers["bpms.date_starts"]({})
    run_jobs()
    return result


def started(process):
    return {instance.subject_id for instance in process.instances.all()}


def test_a_date_event_starts_once_per_record_date_up_to_six_days_late(actors, process, unit, clock):
    """90 days before the end: a contract whose day is today, or came up to six days ago (the worker was
    down, the contract was registered late), starts once; a seventh day late, a later day or a closed
    contract do not."""
    adopt(actors, process, END)
    clock.now = timezone.now()
    today = timezone.localdate()
    late = {days: contract(unit, str(days), today + timedelta(days=90 - days)) for days in (0, 6, 7, -1)}
    contract(unit, "closed", today + timedelta(days=90), status="CLOSED")
    assert start_dates() == {"enqueued": 2}
    assert started(process) == {str(late[0].pk), str(late[6].pk)}
    instance = process.instances.get(subject_id=str(late[0].pk))
    assert (instance.state, instance.started_by, instance.business_key) == (
        "COMPLETED",
        None,
        str(late[0].pk),
    )
    assert start_dates() == {"enqueued": 0}  # run again the same day
    clock.now += timedelta(days=1)
    assert start_dates() == {"enqueued": 1}
    assert started(process) == {str(late[0].pk), str(late[6].pk), str(late[-1].pk)}
    assert process.instances.count() == 3


def test_a_date_event_starts_again_for_a_new_date_but_not_for_a_new_version(actors, process, unit, clock):
    from governance.services import bpm

    adopt(actors, process, END)
    clock.now = timezone.now()
    today = timezone.localdate()
    renewed = contract(unit, "1", today + timedelta(days=90))
    start_dates()
    cycle = process.bpm_cycles.get()
    bpm.transition(actors[1], cycle, "verify", evidence="Cases", version=cycle.version, outcome="EFFECTIVE")
    adopt(actors, process, END)  # a new version in force, with the same start event
    assert start_dates() == {"enqueued": 0}
    renewed.current_end_date = today + timedelta(days=92)  # extended by two days
    renewed.save()
    clock.now += timedelta(days=2)
    assert start_dates() == {"enqueued": 1}
    assert process.instances.filter(subject_id=str(renewed.pk)).count() == 2


def test_a_task_date_event_skips_engine_tasks_other_templates_and_finished_tasks(actors, process, clock):
    owner = actors[0]
    template = TaskTemplate.objects.create(name="Renewal")
    adopt(actors, process, record_event("work.task", "date:due_date:0", template=template))
    clock.now = timezone.now()
    today = timezone.localdate()
    due = new_task(owner, title="Due today", template=template, due_date=today)
    new_task(owner, title="Another template", due_date=today)
    new_task(owner, title="Done", template=template, due_date=today, status="DONE")
    new_task(
        owner,
        title="Engine task",
        template=template,
        due_date=today,
        source_type=engine.SOURCE,
        source_object_id="x",
        source_key=f"{engine.SOURCE}:x:UT-0001",
    )
    assert start_dates() == {"enqueued": 1}
    assert started(process) == {str(due.pk)}


def test_a_date_time_event_counts_its_date_in_the_organization_time_zone(actors, process, unit, clock):
    """A change's planned start is a date-time: its day is its date where the organization is (here UTC-3),
    for an evening change the day before its date in UTC."""
    owner = actors[0]
    adopt(actors, process, record_event("governance.changeassessment", "date:planned_start:-1"))
    zone = ZoneInfo("America/Sao_Paulo")
    GovernanceSettings.load()
    GovernanceSettings.objects.update(time_zone=zone.key)
    clock.now = timezone.now()
    tomorrow = timezone.localdate(timezone=zone) + timedelta(days=1)
    change_type = m.ReferenceValue.objects.get(kind="CHANGE_TYPE", code="NORMAL")
    changes = {}
    for title, day, hour in (("Evening", tomorrow, 22), ("Next night", tomorrow + timedelta(days=1), 1)):
        begins = datetime.combine(day, time(hour), tzinfo=zone)  # both on the same UTC date
        changes[title] = m.ChangeAssessment.objects.create(
            title=title,
            description="Maintenance window",
            unit=unit,
            owner=owner,
            change_type=change_type,
            planned_start=begins,
            planned_end=begins + timedelta(hours=2),
            likelihood=1,
        )
    assert start_dates() == {"enqueued": 1}
    evening = changes["Evening"]
    assert started(process) == {str(evening.pk)}
    key = f"bpms-date:{process.pk}:SE-0801:{evening.pk}:{tomorrow.isoformat()}"
    assert BackgroundJob.objects.filter(unique_key=key).exists()


@pytest.mark.parametrize("root", [True, False], ids=["root unit", "unit below a root"])
def test_a_date_event_starts_for_the_records_of_the_process_unit_and_the_units_below(
    actors, process, unit, other_unit, clock, root
):
    """As an event that happens to a record: never for another root's record or the unit above, and for a
    record without a unit only in a root unit's process."""
    places = {
        "unit": unit,
        "below": OrganizationUnit.objects.create(code="BELOW", name="Below", parent=unit),
        "another root": other_unit,
        "no unit": None,
    }
    if not root:
        unit.parent = places["above"] = OrganizationUnit.objects.create(code="ROOT", name="Root")
        unit.save()
    adopt(actors, process, record_event("work.task", "date:due_date:0"))
    clock.now = timezone.now()
    tasks = {
        name: Task.objects.create(title=name, unit=where, assignee=actors[0], due_date=timezone.localdate())
        for name, where in places.items()
    }
    expected = {"unit", "below", *(["no unit"] if root else [])}
    assert start_dates() == {"enqueued": len(expected)}
    assert started(process) == {str(tasks[name].pk) for name in expected}


def test_date_starts_wait_while_the_processes_module_is_disabled(actors, process, unit, clock):
    from core.models import ModuleConfiguration

    adopt(actors, process, END)
    clock.now = timezone.now()
    contract(unit, "1", timezone.localdate() + timedelta(days=90))
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    assert start_dates() == {"skipped": "processes module disabled"}
    assert not process.instances.exists()
    ModuleConfiguration.objects.filter(pk=1).update(disabled_keys=[])
    clock.now += timedelta(days=1)
    assert start_dates() == {"enqueued": 1}  # the window catches up


def test_a_broken_date_event_does_not_hold_the_others_back(actors, process, unit, clock, caplog):
    later = element(
        "startEvent",
        "SE-0802",
        conditional("SE-0802"),
        govtic__objectType="governance.contract",
        govtic__trigger="date:current_end_date:-30",
    )
    deployment = adopt(
        actors,
        process,
        record_event(
            "governance.contract",
            "date:current_end_date:-90",
            extra=later + flow("SF-0803", "SE-0802", "EE-0809"),
        ),
    )
    broken = deployment.triggers.filter(element_id="SE-0802")
    assert broken.update(message_name="date:gone:-30") == 1  # a field its record type no longer has
    clock.now = timezone.now()
    contract(unit, "1", timezone.localdate() + timedelta(days=90))
    assert start_dates() == {"enqueued": 1}
    assert "Date start SE-0802" in caplog.text and process.instances.count() == 1
