"""A list of steps run "for" a record (a contract renewal): the flow type's rules and effects on the process
engine."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from core.localization import localized_date
from core.models import Notification, OrganizationUnit, Role
from core.permissions import CapabilityGrants
from governance.bpms_models import ProcessInstance
from governance.models import Contract
from governance.services import bpms_engine as engine
from governance.services import bpms_plan
from governance.services.bpm_steps import xml_from_steps
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import adopt, run_jobs
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import services as work
from work.adapters import get_adapter
from work.flows import latest_start
from work.models import Task
from work.permissions import can_reassign_task, can_view_task, task_queryset_for_user
from work.project_services import WorkCalendar

actors = _fixture_actors
process = _fixture_process
contract = _fixture_contract
pytestmark = pytest.mark.django_db
RENEWAL = "contract-renewal"


def step(code, name, predecessors, duration):
    return {
        "code": code,
        "name": name,
        "performer": "starter",
        "duration": duration,
        "predecessors": predecessors,
    }


# Consult (2 days), then Report (3 days), then Authorization (1 day): 6 working days, 2 of margin.
STEPS = [
    step("Step_1", "Consult the contractor", [], 2),
    step("Step_2", "Report", ["Step_1"], 3),
    step("Step_3", "Authorization", ["Step_1", "Step_2"], 1),
]


@pytest.fixture
def area(unit):
    """The contract's unit, below the process unit."""
    return OrganizationUnit.objects.create(code="TIC-APP", name="Applications", parent=unit)


@pytest.fixture
def manager(user_factory, area):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=area)


@pytest.fixture
def renewal(contract, area):
    Contract.objects.filter(pk=contract.pk).update(
        unit=area, current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    return contract


@pytest.fixture
def serving(actors, process):
    """The process that runs contract renewals: a list of steps, the default for them."""
    adopt(actors, process, xml_from_steps(STEPS, [], process_code="BPM", name="Renewal", frame={"margin": 2}))
    process.flow_type, process.default_for_flow_type = RENEWAL, True
    process.save(update_fields=["flow_type", "default_for_flow_type"])
    return process


def started(actor, process, subject, **options):
    instance = engine.start_in_context(actor, process, RENEWAL, subject, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def tasks(instance):
    return {instance.element_name(ident): task for ident, task in bpms_plan.tasks(instance).items()}


def finish(instance, actor):
    for name in ("Consult the contractor", "Report", "Authorization"):
        work.transition_task(actor=actor, task=tasks(instance)[name], target_status="DONE")
        run_jobs()
    instance.refresh_from_db()


def test_a_renewal_starts_for_its_contract_once_with_the_flow_types_rules(
    serving, manager, renewal, user_factory, area
):
    instance = started(manager, serving, renewal)
    assert (instance.context, instance.subject_id) == (RENEWAL, str(renewal.pk))
    assert instance.target_date == renewal.current_end_date  # the record's target
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == timezone.localdate()  # on_start, in the same transaction
    found = tasks(instance)
    assert {task.unit_id for task in found.values()} == {area.pk}  # the record's unit, not the process's
    assert {task.assignee for task in found.values()} == {manager}
    assert all(
        task.source_url == reverse("management:contract-detail", args=[renewal.pk]) for task in found.values()
    )

    with pytest.raises(ValidationError, match="A flow is already running for this record."):
        engine.start_in_context(manager, serving, RENEWAL, renewal)
    with pytest.raises(IntegrityError), transaction.atomic():  # one open instance per record, in the database
        ProcessInstance.objects.create(
            deployment=instance.deployment,
            process=serving,
            unit=serving.unit,
            context=RENEWAL,
            subject_id=str(renewal.pk),
            state="SUSPENDED",
        )


def test_the_flow_types_refusals_come_first(serving, manager, renewal, user_factory, area):
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="UNDECIDED")
    with pytest.raises(ValidationError, match="Record the renewal decision before starting the flow."):
        engine.start_in_context(manager, serving, RENEWAL, renewal)
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="RENEW")
    outsider = user_factory(
        role=Role.CONTRACT_MANAGER, unit=OrganizationUnit.objects.create(code="X", name="X")
    )
    with pytest.raises(PermissionDenied):  # the flow's operators start it, not the process's
        engine.start_in_context(outsider, serving, RENEWAL, renewal)
    with pytest.raises(ValidationError, match="This process does not run for this kind of record."):
        engine.start_in_context(manager, serving, "procurement", renewal)
    assert not ProcessInstance.objects.exists()
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None


def test_completion_keeps_the_renewal_mark_and_cancelling_clears_it(serving, manager, renewal, actors):
    instance = started(manager, serving, renewal)
    finish(instance, manager)
    assert instance.state == "COMPLETED"
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == timezone.localdate()  # renewing until an addendum (on_complete)

    Contract.objects.filter(pk=renewal.pk).update(
        renewal_started_at=None, current_end_date=renewal.current_end_date + timedelta(days=1)
    )
    renewal.refresh_from_db()
    again = started(manager, serving, renewal)  # a new term may start its own renewal
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == timezone.localdate()
    engine.cancel(manager, again, reason="Started by mistake")  # the flow's operators cancel it too
    run_jobs()
    again.refresh_from_db()
    renewal.refresh_from_db()
    assert again.state == "TERMINATED" and renewal.renewal_started_at is None  # on_cancel


def test_the_daily_job_terminates_the_instance_of_a_closed_record(serving, manager, renewal):
    from core.models import AuditEvent

    instance = started(manager, serving, renewal)
    assert engine.reconcile_contexts() == {"terminated": 0, "failures": 0}
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="WILL_NOT_RENEW")
    assert engine.reconcile_contexts() == {"terminated": 1, "failures": 0}
    run_jobs()
    instance.refresh_from_db()
    renewal.refresh_from_db()
    assert instance.state == "TERMINATED" and renewal.renewal_started_at is None
    assert {task.status for task in tasks(instance).values()} == {"CANCELLED"}
    event = AuditEvent.objects.filter(
        object_id=str(instance.pk), action="WORKFLOW_BPMS_INSTANCE_CANCELLED"
    ).get()
    assert event.metadata["reason"] == "The record was closed."


def test_the_records_readers_see_its_steps_and_the_starter_reassigns_them(
    serving, manager, renewal, user_factory, area, other_unit
):
    instance = started(manager, serving, renewal)
    reader = user_factory(role=Role.VIEWER, unit=area)  # reads the contract, operates no process
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    adapter = get_adapter("governance.processtoken")
    rows = Task.objects.filter(pk__in=[task.pk for task in tasks(instance).values()])
    for cleared in (False, True):  # the record keeps its readers once the process runs for nothing any more
        if cleared:
            serving.flow_type, serving.default_for_flow_type = "", False
            serving.save(update_fields=["flow_type", "default_for_flow_type"])
        for user, sees in ((reader, True), (outsider, False), (manager, True)):
            visible, _undecided = adapter.visibility_q(user=user, grants=CapabilityGrants(user))
            assert {adapter.can_view(user=user, task=task) for task in rows} == {sees}, user
            assert set(rows.filter(visible)) == (set(rows) if sees else set()), user

    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=area)
    task = tasks(instance)["Report"]
    assert can_view_task(manager, task) and can_reassign_task(manager, task)
    assert task_queryset_for_user(manager).filter(pk=task.pk).exists()
    assert not can_reassign_task(colleague, task)  # a contract manager, not who runs the flow
    work.assign_task(actor=manager, task=task, assignee=colleague, reason="Away")
    task.refresh_from_db()
    assert task.assignee == colleague


def test_start_alerts_warn_through_every_milestone(serving, manager, renewal, monkeypatch):
    from governance.flow_types import ContractRenewalFlow

    monkeypatch.setattr(ContractRenewalFlow, "recipients", lambda self, subject: {manager})
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="UNDECIDED")
    calendar = WorkCalendar.institutional()
    deadline = latest_start(renewal.current_end_date, 6, 2, calendar)  # 6 days of steps, 2 of margin
    for days in (31, 30, 7, 0):
        bpms_plan.context_start_alerts(today=deadline - timedelta(days=days))
    bpms_plan.context_start_alerts(today=deadline)  # once per milestone
    keys = Notification.objects.filter(recipient=manager).values_list("dedup_key", flat=True)
    assert sorted(key.split(":")[-2] for key in keys) == ["0", "30", "7"]
    notice = Notification.objects.filter(recipient=manager, dedup_key__endswith=f":0:{manager.pk}").get()
    assert notice.link == reverse("management:contract-detail", args=[renewal.pk])
    assert str(notice.message) == (
        f"6 working days of steps and 2 of margin before {localized_date(renewal.current_end_date)}."
    )

    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="RENEW")
    started(manager, serving, renewal)
    Contract.objects.filter(pk=renewal.pk).update(renewal_started_at=None)  # a running flow silences them
    assert bpms_plan.context_start_alerts(today=deadline + timedelta(days=1)) == {"created": 0}


def test_a_worse_schedule_warns_the_starter_and_the_records_people(serving, manager, renewal, monkeypatch):
    from governance.flow_types import ContractRenewalFlow

    keeper = manager.__class__.objects.create_user(username="keeper")
    monkeypatch.setattr(ContractRenewalFlow, "recipients", lambda self, subject: {keeper})
    instance = started(manager, serving, renewal, target_date=timezone.localdate() + timedelta(days=60))
    assert instance.schedule_status == "ON_TRACK"
    calendar = WorkCalendar.institutional()
    # The steps end the working day before the target, inside the 2-day margin: at risk.
    risky = calendar.add(instance.target_date, -6)
    bpms_plan.reproject(instance.pk, today=risky)
    instance.refresh_from_db()
    assert instance.schedule_status == "AT_RISK"
    bpms_plan.reproject(instance.pk, today=instance.target_date + timedelta(days=1))
    bpms_plan.reproject(instance.pk, today=instance.target_date + timedelta(days=1))
    instance.refresh_from_db()
    assert instance.schedule_status == "LATE"
    for person in (manager, keeper):
        found = Notification.objects.filter(recipient=person, dedup_key__startswith="bpms:context:")
        titles = sorted(str(n.title) for n in found)
        assert titles == [f"Flow at risk: {instance.title}", f"Flow late: {instance.title}"], person


def test_the_steps_editor_and_the_compiler_keep_the_safety_margin(actors, process, client):
    from governance.services import bpm, bpm_steps, bpms_compile

    owner = actors[0]
    revision = bpm.steps_draft(owner, process)
    code = bpm_steps.steps_from_xml(revision.xml)[0][0]["code"]
    client.force_login(owner)
    url = reverse("management:process-steps", args=[process.pk])
    assert 'name="process-margin"' in client.get(url).content.decode()
    data = {
        "operation": "save",
        "version": revision.version,
        "process-margin": "3",
        **{f"steps-{key}": value for key, value in (("TOTAL_FORMS", 1), ("INITIAL_FORMS", 1))},
        **{f"responsibilities-{key}": 0 for key in ("TOTAL_FORMS", "INITIAL_FORMS")},
        "steps-0-code": code,
        "steps-0-name": "Check",
        "steps-0-performer": "owner",
        "steps-0-predecessors": "-",
    }
    assert client.post(url, data).status_code == 302
    revision.refresh_from_db()
    assert 'govtic:safetyMargin="3"' in revision.xml
    assert bpms_compile.compiled(revision.xml, unit=None)[0]["margin"] == 3
    assert bpm_steps.steps_from_xml(revision.xml)[3]["margin"] == 3
    graph, found = bpms_compile.compiled(
        revision.xml.replace('safetyMargin="3"', 'safetyMargin="soon"'), unit=None
    )
    assert "Enter the safety margin as a whole number of working days." in found[0]["text"]


def test_runs_for_is_offered_for_a_list_of_steps_and_one_process_is_the_default(
    actors, process, serving, client
):
    from governance.forms import ITProcessForm
    from tests.support.bpm import another

    assert dict(ITProcessForm(instance=serving).fields["flow_type"].choices)[RENEWAL] == "Contract renewal"
    other = another(serving, "BPM-2")
    assert "flow_type" not in ITProcessForm(instance=other).fields  # no list of steps in force
    other.flow_type, other.default_for_flow_type = RENEWAL, True
    with pytest.raises(
        ValidationError, match="Another process is already the default for this kind of record."
    ):
        other.validate_constraints()
    client.force_login(actors[0])
    body = client.get(reverse("management:process-detail", args=[serving.pk])).content.decode()
    assert "Runs for" in body and "Default process for this kind of record" in body
    assert engine.default_process(RENEWAL) == serving
    edit = client.get(reverse("management:process-edit", args=[serving.pk])).content.decode()
    assert 'name="flow_type"' in edit and 'name="default_for_flow_type"' in edit


def test_only_who_manages_configurable_flows_sets_a_default_process(actors, serving):
    from governance.forms import ITProcessForm
    from tests.support.bpm import another

    def edited(process, **changes):
        form = ITProcessForm(instance=process, user=None)  # without the right to manage record flows
        data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
        return ITProcessForm({**data, **changes}, instance=process, user=None)

    other = another(serving, "BPM-2")
    adopt(actors, other, xml_from_steps(STEPS, [], process_code="BPM-2", name="Buying"))
    other.flow_type = "procurement"
    other.save(update_fields=["flow_type"])
    form = edited(other, default_for_flow_type="on")
    assert form.fields["default_for_flow_type"].disabled
    assert form.is_valid(), form.errors
    assert not form.save().default_for_flow_type  # a disabled field keeps its value
    for kind in ("procurement", ""):  # a default can't move to another kind, nor be cleared
        form = edited(serving, flow_type=kind)
        assert not form.is_valid()
        assert form.errors["flow_type"] == [
            "Whoever manages record flows changes what a default process runs for."
        ]


def test_the_api_sets_a_default_process_only_for_who_manages_record_flows(
    actors, serving, client, user_factory
):
    from tests.support.bpm import another
    from tests.support.bpms import process_editor

    editor = process_editor(user_factory, serving.unit)
    client.force_login(editor)
    url = f"/api/v1/portfolio/processes/{serving.pk}/"
    for body in ({"default_for_flow_type": False}, {"flow_type": "procurement"}):
        response = client.patch(url, body, content_type="application/json")
        assert response.status_code == 400, response.content
        assert "Whoever manages record flows" in response.content.decode()
    other = another(serving, "BPM-2")
    response = client.patch(
        f"/api/v1/portfolio/processes/{other.pk}/",
        {"flow_type": "procurement", "default_for_flow_type": True},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert (
        client.patch(  # what it runs for stays the author's
            f"/api/v1/portfolio/processes/{other.pk}/",
            {"flow_type": "procurement"},
            content_type="application/json",
        ).status_code
        == 200
    )
    serving.refresh_from_db()
    assert (serving.flow_type, serving.default_for_flow_type) == (RENEWAL, True)

    from core.models import CapabilityCode
    from tests.support.project_processes import role

    flows = role("FLOWS", CapabilityCode.PROCESSES_MANAGE, CapabilityCode.SETTINGS_FLOWS_MANAGE)
    client.force_login(user_factory(role=flows))
    response = client.patch(url, {"default_for_flow_type": False}, content_type="application/json")
    assert response.status_code == 200, response.content


def test_a_process_serves_only_records_of_its_unit_line(serving, manager, renewal, actors, monkeypatch):
    from governance.flow_types import ContractRenewalFlow
    from work.flows import has_default

    monkeypatch.setattr(ContractRenewalFlow, "recipients", lambda self, subject: {manager})
    assert has_default(RENEWAL, renewal)
    sibling = OrganizationUnit.objects.create(code="TIC-SIB", name="Sibling")
    type(serving).objects.filter(pk=serving.pk).update(unit=sibling)
    serving.refresh_from_db()
    with pytest.raises(ValidationError, match="serve records of TIC-APP — Applications"):
        engine.start_in_context(manager, serving, RENEWAL, renewal)
    assert not ProcessInstance.objects.exists()
    # Nor is it offered on the record, nor are its people told to start it.
    assert not has_default(RENEWAL, renewal) and has_default(RENEWAL)
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="UNDECIDED")
    late = latest_start(renewal.current_end_date, 6, 2, WorkCalendar.institutional()) + timedelta(days=1)
    assert bpms_plan.context_start_alerts(today=late) == {"created": 0}


def test_nothing_asks_for_a_start_while_the_processes_module_is_off(serving, manager, renewal):
    from core.models import ModuleConfiguration
    from work.flow_types import get_flow_type
    from work.flows import has_default, overdue_starts, start_deadline

    calendar = WorkCalendar.institutional()
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="UNDECIDED")
    late = latest_start(renewal.current_end_date, 6, 2, calendar) + timedelta(days=1)
    assert overdue_starts(manager, today=late)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["processes"]})
    assert not has_default(RENEWAL, renewal)
    assert start_deadline(get_flow_type(RENEWAL), renewal, calendar) is None
    assert overdue_starts(manager, today=late) == []


def test_one_failing_record_neither_stops_the_others_nor_the_daily_job(
    serving, manager, renewal, area, monkeypatch
):
    from governance.flow_types import ContractRenewalFlow
    from governance.jobs import bpms_reproject

    other = Contract.objects.create(
        number="11",
        year=2026,
        object="Hosting",
        supplier=renewal.supplier,
        unit=area,
        current_end_date=renewal.current_end_date,
        renewal_decision="RENEW",
    )
    first, second = started(manager, serving, renewal), started(manager, serving, other)
    Contract.objects.filter(pk=other.pk).update(renewal_decision="WILL_NOT_RENEW")
    real = ContractRenewalFlow.is_open

    def is_open(self, subject):
        if subject.pk == renewal.pk:
            raise RuntimeError("Broken record")
        return real(self, subject)

    monkeypatch.setattr(ContractRenewalFlow, "is_open", is_open)
    assert engine.reconcile_contexts() == {"terminated": 1, "failures": 1}
    second.refresh_from_db()
    first.refresh_from_db()
    assert (first.state, second.state) == ("RUNNING", "TERMINATED")

    monkeypatch.setattr(engine, "reconcile_contexts", lambda: 1 / 0)
    with pytest.raises(RuntimeError, match="parts failed: reconcile;") as failure:  # retried, once all ran
        bpms_reproject({})
    assert "'reproject': {'projected': 1, 'failures': 0}, 'start_alerts': {'created'" in str(failure.value)


def test_the_records_flow_operators_are_offered_cancel_on_the_instance_page(
    serving, manager, renewal, unit, client
):
    from core.models import RoleAssignment

    instance = started(manager, serving, renewal)
    RoleAssignment.objects.create(user=manager, role_id=Role.VIEWER, unit=unit)  # reads the process
    client.force_login(manager)
    body = client.get(reverse("management:process-instance-detail", args=[instance.pk])).content.decode()
    assert "Cancel instance" in body


def test_a_closed_step_names_the_steps_it_made_ready_then_what_the_record_needs(serving, manager, renewal):
    from work.flows import completed_flow_next, next_flow_steps

    instance = started(manager, serving, renewal)
    work.transition_task(actor=manager, task=tasks(instance)["Consult the contractor"], target_status="DONE")
    run_jobs()
    found = tasks(instance)
    # Authorization also waits for Report: only Report is ready.
    assert [step.title for step in next_flow_steps(found["Consult the contractor"])] == ["Report"]
    assert completed_flow_next(found["Consult the contractor"], manager) is None  # the flow still runs
    for name in ("Report", "Authorization"):
        work.transition_task(actor=manager, task=tasks(instance)[name], target_status="DONE")
        run_jobs()
    last = tasks(instance)["Authorization"]
    assert next_flow_steps(last) == []
    assert completed_flow_next(last, manager)["subject"] == str(renewal)
