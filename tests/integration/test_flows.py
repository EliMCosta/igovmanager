"""Flows of records (contract renewals, procurements) on the process engine: each runs its kind's default process
for the record, and the record's pages, next actions and services follow it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone, translation

from core.models import GovernanceSettings, Notification, OrganizationUnit, Role
from governance.bpms_models import ProcessInstance
from governance.models import Contract
from governance.services import bpms_plan
from governance.services.bpm_steps import xml_from_steps
from governance.services.contracts import close_contract
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import adopt, run_jobs
from tests.support.builtin import builtin
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows
from work.flow_models import FlowRunState, ScheduleStatus
from work.flow_types import get_flow_type
from work.models import TaskChecklistItem, TaskStatus
from work.project_services import WorkCalendar
from work.services import transition_task

actors, process, contract = _fixture_actors, _fixture_process, _fixture_contract
pytestmark = pytest.mark.django_db
RENEWAL = "contract-renewal"


def step(code, name, predecessors, duration, performer="starter", **extra):
    return {
        "code": code,
        "name": name,
        "performer": performer,
        "duration": duration,
        "predecessors": predecessors,
        **extra,
    }


# Consult (2 days), then Report (3 days), then Authorization after both (1 day): 6 working days, 2 of margin.
STEPS = [
    step("Step_1", "Consult the contractor", [], 2),
    step("Step_2", "Report", ["Step_1"], 3),
    step("Step_3", "Authorization", ["Step_1", "Step_2"], 1),
]


def install(actors, process, kind, steps, margin=2):
    """``steps`` published on ``process``, the default process of ``kind``."""
    xml = xml_from_steps(steps, [], process_code=process.code, name=process.name, frame={"margin": margin})
    adopt(actors, process, xml)
    process.flow_type, process.default_for_flow_type = kind, True
    process.save(update_fields=["flow_type", "default_for_flow_type"])
    return process


@pytest.fixture
def manager(user_factory, unit):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=unit)


@pytest.fixture
def serving(actors, process):
    """The process contract renewals run by default: its steps are performed by who starts the flow."""
    return install(actors, process, RENEWAL, STEPS)


@pytest.fixture
def renewal(contract):
    # Inside the renewal window, after a "Renew" decision: the flow may start.
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    return contract


def start(actor, subject, kind=RENEWAL, **options):
    instance = flows.start_run(actor=actor, flow_type_code=kind, subject=subject, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def tasks(instance):
    """{step name: its task}."""
    return {instance.element_name(ident): task for ident, task in bpms_plan.tasks(instance).items()}


def done(actor, instance, name):
    transition_task(actor=actor, task=tasks(instance)[name], target_status=TaskStatus.DONE)
    run_jobs()


def finish(instance, actor):
    """Every step closed, in order, by ``actor``: the flow completes."""
    for name in ("Consult the contractor", "Report", "Authorization"):
        done(actor, instance, name)
    instance.refresh_from_db()
    return flows.RunView(instance)


def test_start_creates_every_task_with_planned_dates(manager, serving, renewal):
    instance = start(manager, renewal)
    run = flows.running_run(RENEWAL, renewal.pk)
    assert run.pk == instance.pk and run.state == FlowRunState.RUNNING
    calendar, today = WorkCalendar.institutional(), timezone.localdate()
    consult = calendar.next_working(today)
    report = calendar.add(calendar.add(consult, 1), 1)
    authorization = calendar.add(calendar.add(report, 2), 1)
    assert [(step.title, step.projected_start, step.projected_end) for step in run.steps] == [
        ("Consult the contractor", consult, calendar.add(consult, 1)),
        ("Report", report, calendar.add(report, 2)),
        ("Authorization", authorization, authorization),
    ]
    assert {step.task.assignee for step in run.steps} == {manager}
    assert run.projected_end == authorization
    assert run.schedule_status == ScheduleStatus.ON_TRACK
    assert run.target_date == renewal.current_end_date and run.safety_margin_days == 2
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == today
    with pytest.raises(ValidationError, match="A flow is already running"):
        start(manager, renewal)


def test_flow_finishes_through_task_pages(
    client, manager, serving, renewal, django_capture_on_commit_callbacks
):
    instance = start(manager, renewal)
    client.force_login(manager)
    for name in ("Consult the contractor", "Report", "Authorization"):
        task = tasks(instance)[name]
        url = reverse("management:task-transition", args=[task.pk, "done"])
        page = client.get(reverse("management:task-detail", args=[task.pk]))
        assert page.status_code == 200
        assert url in page.content.decode()
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(url)
        assert response.status_code == 302
        task.refresh_from_db()
        assert task.status == TaskStatus.DONE and task.closed_at is not None
        run_jobs()
    run = flows.latest_run(RENEWAL, renewal.pk)
    renewal.refresh_from_db()
    assert run.state == FlowRunState.COMPLETED
    # The contract stays "renewing" until an addendum extends the term (FIN-02).
    assert renewal.renewal_started_at == run.started_on


def test_flow_completion_preserves_executor_and_checklist_guards(manager, serving, renewal, user_factory):
    instance = start(manager, renewal)
    task = tasks(instance)["Consult the contractor"]
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    with pytest.raises((PermissionDenied, ValidationError)):
        transition_task(actor=colleague, task=task, target_status=TaskStatus.DONE)
    TaskChecklistItem.objects.create(task=task, title="Required evidence")
    with pytest.raises(ValidationError, match="(?i)checklist"):
        transition_task(actor=manager, task=task, target_status=TaskStatus.DONE)
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO


def test_closing_the_contract_cancels_the_flow(manager, serving, renewal):
    instance = start(manager, renewal)
    close_contract(
        actor=manager, contract=renewal, reason="Closed", objectives="Delivered.", lessons_learned="None."
    )
    run_jobs()
    assert flows.latest_run(RENEWAL, renewal.pk).state == FlowRunState.CANCELLED
    assert {task.status for task in tasks(instance).values()} == {TaskStatus.CANCELLED}


def test_cancelling_from_the_contract_cancels_the_flow_and_its_renewal_mark(
    client, manager, serving, renewal, user_factory, other_unit
):
    instance = start(manager, renewal)
    url = reverse("management:flow-cancel", args=[RENEWAL, renewal.pk])
    page = reverse("management:contract-detail", args=[renewal.pk])
    # Who does not operate the record's flows is not offered the cancel, and is refused it.
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit))
    client.post(url, {"reason": "Not mine"})
    assert flows.running_run(RENEWAL, renewal.pk)
    client.force_login(manager)
    assert url in client.get(page).content.decode()
    client.post(url, {"reason": " "})  # a reason is required
    assert flows.running_run(RENEWAL, renewal.pk)
    assert client.post(url, {"reason": "Started by mistake"}).url.startswith(page)
    run_jobs()
    assert flows.latest_run(RENEWAL, renewal.pk).state == FlowRunState.CANCELLED
    assert {task.status for task in tasks(instance).values()} == {TaskStatus.CANCELLED}
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None
    assert url not in client.get(page).content.decode()


def test_flow_pages_are_guarded(client, actors, manager, serving, renewal, user_factory, other_unit):
    instance = start(manager, renewal)
    contract_url = reverse("management:contract-detail", args=[renewal.pk])
    instance_url = reverse("management:process-instance-detail", args=[instance.pk])
    listing = reverse("management:flow-run-list")
    client.force_login(manager)
    assert client.get(reverse("management:flow-calendar")).status_code == 403
    assert contract_url in client.get(listing, {"state": ""}).content.decode()
    assert contract_url not in client.get(listing, {"state": FlowRunState.CANCELLED}).content.decode()
    # Who reads the process opens the instance from the record's flow panel.
    client.force_login(actors[0])
    page = client.get(contract_url).content.decode()
    assert "Open flow" in page and instance_url in page
    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert contract_url not in client.get(listing, {"state": ""}).content.decode()
    assert client.get(instance_url).status_code in {403, 404}
    client.force_login(user_factory(role=Role.ADMIN))
    for name in ("flow-calendar", "flow-run-list"):
        response = client.get(reverse(f"management:{name}"))
        assert response.status_code == 200, name
        assert 'class="filter-toolbar' in response.content.decode(), name


@pytest.mark.parametrize("disabled", ["processes", "section-portfolio"])
def test_disabled_processes_refuse_record_flow_starts(client, manager, serving, renewal, disabled):
    from core.models import BackgroundJob, ModuleConfiguration
    from governance.services.bpms_engine import start_in_context
    from work.models import Task

    client.force_login(manager)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": [disabled]})
    jobs_before = BackgroundJob.objects.filter(job_type="bpms.signal").count()
    with pytest.raises(PermissionDenied):
        flows.start_run(actor=manager, flow_type_code=RENEWAL, subject=renewal)
    with pytest.raises(PermissionDenied):
        start_in_context(manager, serving, RENEWAL, renewal)
    response = client.post(
        reverse("management:flow-run-start", args=[RENEWAL, renewal.pk]),
        {"target_date": renewal.current_end_date.isoformat()},
    )
    assert response.status_code == 403
    assert not ProcessInstance.objects.filter(context=RENEWAL, subject_id=str(renewal.pk)).exists()
    assert not Task.objects.filter(source_type=flows.PROCESS_SOURCE).exists()
    assert BackgroundJob.objects.filter(job_type="bpms.signal").count() == jobs_before
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None

    ModuleConfiguration.objects.filter(pk=1).update(disabled_keys=[])
    assert start(manager, renewal).state == ProcessInstance.State.RUNNING


@pytest.mark.parametrize("year", ["²⁰²⁶", "99999", "2026x"])
def test_flow_calendar_ignores_a_year_that_is_not_four_ascii_digits(client, user_factory, year):
    client.force_login(user_factory(role=Role.ADMIN))
    assert client.get(reverse("management:flow-calendar"), {"year": year}).status_code == 200


@pytest.mark.parametrize(
    "kind,role", [(RENEWAL, Role.CONTRACT_MANAGER), ("procurement", Role.GOVERNANCE_MANAGER)]
)
def test_flow_overview_uses_the_records_unit(
    client, actors, process, renewal, unit, other_unit, user_factory, kind, role
):
    from governance.models import PlanningProcurement
    from tests.support.planning_value import demand

    child = OrganizationUnit.objects.create(code="TIC-APP", name="Applications", parent=unit)
    starter = user_factory(role=role, unit=child)
    colleague = user_factory(role=role, unit=child)
    outsider = user_factory(role=role, unit=other_unit)
    reader = user_factory(role=Role.VIEWER, unit=child)
    if kind == RENEWAL:
        Contract.objects.filter(pk=renewal.pk).update(unit=child)
        renewal.refresh_from_db()
        subject = renewal
    else:
        subject = PlanningProcurement.objects.create(
            demand=demand(starter, child),
            title="New service",
            fiscal_year=2026,
            pca_reference="PCA-1",
            dfd_url="https://example.org/dfd",
            external_url="https://example.org/procurement",
        )
    install(actors, process, kind, STEPS)
    instance = start(starter, subject, kind)
    assert instance.unit_id == unit.pk  # the process still belongs to its own unit
    flow_type = get_flow_type(kind)
    # The overview also retains readers of this kind of record; they cannot operate its flow.
    for person, sees in ((starter, True), (colleague, True), (outsider, False), (reader, True)):
        assert flows.visible_instances(person).filter(pk=instance.pk).exists() == sees
    client.force_login(colleague)
    listing = client.get(reverse("management:flow-run-list"))
    assert listing.status_code == 200 and flow_type.url(subject) in listing.content.decode()

    # Moving a record changes its overview audience even though the process unit is unchanged.
    record = subject if kind == RENEWAL else subject.demand
    type(record).objects.filter(pk=record.pk).update(unit=other_unit)
    assert not flows.visible_instances(colleague).filter(pk=instance.pk).exists()
    assert not flows.visible_instances(starter).filter(pk=instance.pk).exists()
    assert flows.visible_instances(outsider).filter(pk=instance.pk).exists()


def test_steps_wait_for_their_predecessors(manager, serving, renewal):
    instance = start(manager, renewal)
    report = tasks(instance)["Report"]
    with pytest.raises(ValidationError, match="This step starts after Consult the contractor"):
        transition_task(actor=manager, task=report, target_status=TaskStatus.IN_PROGRESS)
    done(manager, instance, "Consult the contractor")
    report = tasks(instance)["Report"]
    transition_task(actor=manager, task=report, target_status=TaskStatus.IN_PROGRESS)
    report.refresh_from_db()
    assert report.status == TaskStatus.IN_PROGRESS


def test_the_contract_explains_why_no_renewal_flow_can_start(client, manager, renewal, process, unit):
    client.force_login(manager)
    url = reverse("management:contract-detail", args=[renewal.pk])
    # No head of the root unit: the built-in process waits for one.
    assert f"start once {unit} has a head" in client.get(url).content.decode()
    # A process runs for renewals, but none by default.
    type(process).objects.filter(pk=process.pk).update(flow_type=RENEWAL)
    page = client.get(url).content.decode()
    assert "No process runs for this kind of record by default, so its flow cannot be started yet." in page
    assert "Start flow" not in page
    with pytest.raises(ValidationError, match="No process runs for this kind of record by default"):
        start(manager, renewal)


def test_the_contract_page_lists_the_steps_of_the_built_in_process(
    client, manager, renewal, unit, user_factory
):
    builtin(unit, user_factory(role=None))
    instance = start(manager, renewal)
    first = tasks(instance)["Assess contract performance"]
    assert first.assignee == manager  # who started it
    client.force_login(manager)
    page = client.get(reverse("management:contract-detail", args=[renewal.pk])).content.decode()
    assert "Assess contract performance" in page
    assert reverse("management:task-detail", args=[first.pk]) in page


def test_expired_contract_cannot_start_renewal(manager, serving, contract):
    today = timezone.localdate()
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today - timedelta(days=1))
    contract.refresh_from_db()
    with pytest.raises(ValidationError, match="expired contract cannot be renewed"):
        start(manager, contract)
    assert not contract.renewal_started_at
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today, renewal_decision="RENEW")
    contract.refresh_from_db()
    start(manager, contract)  # the last day still counts
    assert flows.running_run(RENEWAL, contract.pk)


def test_renewal_cannot_start_before_the_window_opens(manager, serving, contract):
    today = timezone.localdate()
    window = GovernanceSettings.load().start_renewal_days
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=window + 1))
    contract.refresh_from_db()
    with pytest.raises(ValidationError, match="renewal can only start"):
        start(manager, contract)
    assert not contract.renewal_started_at
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=today + timedelta(days=window), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    start(manager, contract)  # the window's first day counts
    assert flows.running_run(RENEWAL, contract.pk)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_flow_start_does_not_deadlock_with_a_graph_holder(manager, serving, renewal):
    # A responsibility-source save (e.g. a continuity plan edit) takes the graph lock in pre_save,
    # then the audit lock; starting a flow audits its instance before it creates the step tasks.
    from core.models import AuditEvent
    from tests.support.lock_order import race_with_lock_holder
    from work.project_services import lock_graph

    race_with_lock_holder(
        lock_graph,
        lambda: flows.start_run(actor=manager, flow_type_code=RENEWAL, subject=renewal),
        holder_then=lambda: AuditEvent.append(action="WORKFLOW", object_type="test.workflow"),
    )

    assert flows.running_run(RENEWAL, renewal.pk)


# --- renewal journey (FIN-02, PROC-05) ------------------------------------------------------------


def ready_contract(contract, manager, *, ends):
    from decimal import Decimal

    from governance.models import (
        ContractAssignment,
        ContractAssignmentRole,
        ContractInstrument,
        InstrumentType,
    )

    ContractAssignment.objects.create(
        contract=contract, role=ContractAssignmentRole.MANAGER, name="Manager", user=manager
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=ends - timedelta(days=365),
        end_date=ends,
        value=Decimal("100.00"),
    )
    contract.refresh_from_db()
    assert not contract.quality_issues()
    return contract


def test_completed_renewal_flow_keeps_the_contract_renewing_until_an_addendum(manager, serving, renewal):
    from governance.models import ContractInstrument, ContractRenewalDecision, InstrumentType

    run = finish(start(manager, renewal), manager)
    assert run.state == FlowRunState.COMPLETED
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == timezone.localdate()
    ends = renewal.current_end_date + timedelta(days=365)
    ContractInstrument.objects.create(
        contract=renewal,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=renewal.current_end_date + timedelta(days=1),
        end_date=ends,
        value=None,
    )
    renewal.refresh_from_db()
    assert renewal.current_end_date == ends
    assert renewal.renewal_started_at is None
    assert renewal.renewal_decision == ContractRenewalDecision.UNDECIDED


def approved_evaluation(contract, evaluator, today):
    from governance.models import EvaluationState, SupplierEvaluation

    return SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=contract.unit,
        contract=contract,
        period_start=today - timedelta(days=90),
        period_end=today,
        evaluator=evaluator,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=4,
        findings="On time.",
        state=EvaluationState.APPROVED,
    )


def test_renewal_next_action_asks_for_the_evaluation_then_the_flow_then_the_addendum(
    manager, serving, contract
):
    from governance.forms import ContractForm
    from governance.services.contracts import contract_next_action

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    decision = reverse("management:contract-edit", args=[contract.pk]) + "#id_renewal_decision_section"
    evaluation, record = contract_next_action(contract, manager)["pending"]
    assert str(evaluation) == "An approved performance evaluation from the last 12 months"
    assert evaluation.url.startswith(
        f"{reverse('management:supplier-evaluation-create')}?contract={contract.pk}"
    )
    assert (str(record), record.url) == ("Record renewal decision", decision)
    approved = approved_evaluation(contract, manager, today)
    action = contract_next_action(contract, manager)
    assert [(str(item), item.url) for item in action["pending"]] == [("Record renewal decision", decision)]
    picker = ContractForm(instance=contract, user=manager).fields["renewal_evaluation"]
    assert picker.label_from_instance(approved).endswith("average 3.25")
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW", renewal_evaluation=approved)
    contract.refresh_from_db()
    action = contract_next_action(contract)
    assert str(action["action"]) == "Start the renewal flow"
    start_url = reverse("management:flow-run-start", args=["contract-renewal", contract.pk])
    assert [item.url for item in action["pending"]] == [start_url]
    instance = start(manager, contract)
    action = contract_next_action(contract)
    assert str(action["action"]) == "Carry out the renewal flow"
    # The flow is followed on the contract page, its flow panel.
    assert [item.url for item in action["pending"]] == [
        reverse("management:contract-detail", args=[contract.pk])
    ]
    finish(instance, manager)
    addendum = reverse("management:instrument-create", args=[contract.pk]) + "?instrument_type=ADDENDUM"
    action = contract_next_action(contract)
    assert [(str(item), item.url) for item in action["pending"]] == [
        ("Add an addendum that extends the term", addendum)
    ]


def test_the_renewal_flow_starts_only_after_a_renew_decision(client, manager, serving, contract):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    flow_type = get_flow_type("contract-renewal")
    url = reverse("management:contract-detail", args=[contract.pk])
    client.force_login(manager)
    # Undecided: the flow cannot jump the decision (and its approved evaluation); the card says why.
    assert not flow_type.startable(contract)
    with pytest.raises(ValidationError, match="Record the renewal decision before starting the flow"):
        start(manager, contract)
    assert contract in flow_type.pending_start(contract.current_end_date)  # the start deadline still warns
    # A new procurement replaces the contract: no renewal flow is offered or accepted.
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="NEW_PROCUREMENT")
    contract.refresh_from_db()
    assert not flow_type.is_open(contract)
    assert "Start flow" not in client.get(url).content.decode()
    with pytest.raises(ValidationError, match="no longer accepts a flow"):
        start(manager, contract)
    assert contract not in flow_type.pending_start(contract.current_end_date)
    # "Renew" opens the start, and the alert keeps warning until the flow starts.
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    contract.refresh_from_db()
    assert flow_type.startable(contract) and contract in flow_type.pending_start(contract.current_end_date)
    assert "Start flow" in client.get(url).content.decode()
    start(manager, contract)


def test_an_evaluation_under_way_is_the_pending_item_instead_of_a_new_one(
    client, manager, serving, contract, user_factory, unit
):
    from core.forms import person_label
    from core.localization import format_date
    from core.models import RoleAssignment
    from governance.models import EvaluationState, SupplierEvaluation
    from governance.services.contracts import contract_next_action

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    # Reads the contract and reviews evaluations, without managing the contract.
    reviewer = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    RoleAssignment.objects.create(user=reviewer, role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = approved_evaluation(contract, manager, today)
    SupplierEvaluation.objects.filter(pk=evaluation.pk).update(
        state=EvaluationState.REVIEW, reviewer=reviewer
    )
    period = f"{format_date(evaluation.period_start)}–{format_date(evaluation.period_end)}"
    detail = reverse("management:supplier-evaluation-detail", args=[evaluation.pk])
    item = contract_next_action(contract, manager)["pending"][0]
    assert (str(item), item.url) == (
        f"Evaluation of {period} awaiting review by {person_label(reviewer)}",
        detail,
    )
    # The reviewer cannot record the decision, yet reaches the evaluation waiting for them.
    client.force_login(reviewer)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert detail in html and reverse("management:supplier-evaluation-create") not in html
    SupplierEvaluation.objects.filter(pk=evaluation.pk).update(state=EvaluationState.RETURNED)
    assert str(contract_next_action(contract, manager)["pending"][0]) == (
        f"Evaluation of {period} returned to {person_label(manager)} for correction"
    )


def test_renewal_actions_wait_for_the_decision_window_and_spare_who_cannot_open_them(
    client, manager, serving, contract, user_factory, unit
):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=400))
    url = reverse("management:contract-detail", args=[contract.pk])
    edit = reverse("management:contract-edit", args=[contract.pk])
    client.force_login(manager)
    html = client.get(url).content.decode()
    assert "Record renewal decision" not in html and "Start flow" not in html
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=30))
    html = client.get(url).content.decode()
    assert html.count("#id_renewal_decision_section") == 2  # header and next action
    # The flow follows the decision: its card only says when it must start, and why not yet.
    assert "Start flow" not in html and "Record the renewal decision before starting the flow." in html
    assert "Latest start to finish before the target date" in html
    # The reviewer cannot edit the contract: the decision waits for the manager, without a link to it.
    client.force_login(user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit))
    html = client.get(url).content.decode()
    assert "Waiting for Manager" in html and edit not in html
    client.force_login(manager)
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=today)
    # A typed start without the decision still asks for it (the next action only); once recorded, nothing does.
    assert client.get(url).content.decode().count("#id_renewal_decision_section") == 1
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    assert "#id_renewal_decision_section" not in client.get(url).content.decode()


def test_an_addendum_suggests_its_sequence_and_needs_an_end_date_while_renewing(client, manager, contract):
    from governance.models import ContractInstrument

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=today)
    client.force_login(manager)
    url = reverse("management:instrument-create", args=[contract.pk])
    form = client.get(url, {"instrument_type": "ADDENDUM"}).context["form"]
    assert form.initial["sequence"] == 1
    values = {"instrument_type": "ADDENDUM", "sequence": 1, "start_date": today.isoformat()}
    response = client.post(f"{url}?instrument_type=ADDENDUM", values)
    assert "end_date" in response.context["form"].errors
    ends = today + timedelta(days=395)
    response = client.post(f"{url}?instrument_type=ADDENDUM", {**values, "end_date": ends.isoformat()})
    assert response.status_code == 302
    assert ContractInstrument.objects.get(contract=contract, sequence=1).end_date == ends
    form = client.get(url, {"instrument_type": "ADDENDUM"}).context["form"]
    assert form.initial["sequence"] == 2


@pytest.mark.parametrize("custom_target", [False, True])
def test_contract_page_offers_the_addendum_instead_of_a_new_flow_once_the_run_completed(
    client, manager, serving, contract, custom_target
):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=20))
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    client.force_login(manager)
    url = reverse("management:contract-detail", args=[contract.pk])
    assert "Start flow" in client.get(url).content.decode()
    target = today + timedelta(days=10) if custom_target else contract.current_end_date
    run = finish(start(manager, contract, target_date=target), manager)
    assert run.source.subject_target_date == contract.current_end_date
    assert run.target_date == target
    if not custom_target:
        # Runs from before the snapshot field retain the previous target-date interpretation.
        ProcessInstance.objects.filter(pk=run.pk).update(subject_target_date=None)
        assert flows.completed_for(RENEWAL, contract.pk, contract.current_end_date)
        assert not flows.completed_for(RENEWAL, contract.pk, None)
    html = client.get(url).content.decode()
    assert run.state == FlowRunState.COMPLETED
    assert "Start flow" not in html and "Latest start to finish before the target date" not in html
    assert "?instrument_type=ADDENDUM" in html
    start_url = reverse("management:flow-run-start", args=[RENEWAL, contract.pk])
    for target in (contract.current_end_date, today + timedelta(days=30)):
        refused = client.post(start_url, {"target_date": target.isoformat()})
        assert refused.status_code == 200
        assert "already completed for this contract term" in str(refused.context["form"].errors)
    with pytest.raises(ValidationError, match="already completed for this contract term"):
        flows.start_run(actor=manager, flow_type_code=RENEWAL, subject=contract)
    assert ProcessInstance.objects.filter(context=RENEWAL, subject_id=str(contract.pk)).count() == 1
    # A new term date makes the previous run history, not the current renewal.
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=350))
    assert "Start flow" in client.get(url).content.decode()
    contract.refresh_from_db()
    next_cycle = start(manager, contract)
    assert next_cycle.pk != run.pk and next_cycle.target_date == contract.current_end_date
    flows.request_cancel_for_subject(manager, get_flow_type(RENEWAL), contract, "Retry this cycle")
    assert start(manager, contract).pk != next_cycle.pk


def test_instrument_form_honours_the_requested_type(client, manager, contract):
    client.force_login(manager)
    url = reverse("management:instrument-create", args=[contract.pk])
    form = client.get(url, {"instrument_type": "ADDENDUM"}).context["form"]
    assert form.initial["instrument_type"] == "ADDENDUM"
    assert client.get(url, {"instrument_type": "NOPE"}).context["form"].initial["instrument_type"] != "NOPE"


# --- step responsibility (PROC-02) -----------------------------------------------------------------


@pytest.mark.parametrize("step_name", ["Consult the contractor", "Report"])
def test_record_flow_steps_require_an_executor_when_reassigned(
    manager, serving, renewal, unit, user_factory, step_name
):
    from core.models import AccessRole, Capability, RoleAssignment
    from work.models import Task
    from work.permissions import can_be_assigned, can_execute_task, task_assignee_queryset
    from work.services import assign_task

    role = AccessRole.objects.create(code="FLOW_TASK_READER", name="Read tasks")
    role.capabilities.add(Capability.objects.get(code="management.tasks.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    instance = start(manager, renewal)
    task = tasks(instance)[step_name]
    with pytest.raises(ValidationError):
        assign_task(actor=manager, task=task, assignee=reader)
    task.refresh_from_db()
    assert task.assignee == manager
    assert reader not in task_assignee_queryset(task)

    executor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    assert executor in task_assignee_queryset(task)
    assigned = assign_task(actor=manager, task=task, assignee=executor)
    assert assigned.assignee == executor and can_execute_task(executor, assigned)
    # Ordinary work keeps its read-only assignment rule.
    assert can_be_assigned(reader, Task(title="Ordinary task", unit=unit))


def test_who_started_the_flow_sees_and_reassigns_a_step_handed_on(
    client, manager, renewal, unit, other_unit, user_factory
):
    from work.permissions import (
        can_reassign_task,
        can_view_task,
        task_assignee_queryset,
        task_queryset_for_user,
    )
    from work.services import assign_task

    head = user_factory(role=None)
    builtin(unit, head)
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    instance = start(owner, renewal)
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    task = tasks(instance)["Assess contract performance"]
    assert task.assignee == owner  # the starter carries out the built-in steps
    task = assign_task(actor=owner, task=task, assignee=colleague, reason="Assesses the supplier")
    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    assert not can_view_task(outsider, task) and not can_reassign_task(outsider, task)
    assert not can_reassign_task(manager, task)  # a contract manager, not who runs the flow
    # The colleague is away: who started the flow moves the step (a leaving person's open tasks are reassigned
    # before their role or account goes, so a step is not left stuck).
    assert can_view_task(owner, task) and can_reassign_task(owner, task)
    assert task_queryset_for_user(owner).filter(pk=task.pk).exists()
    assert not task_queryset_for_user(outsider).filter(pk=task.pk).exists()
    client.force_login(owner)
    assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
    assert manager in task_assignee_queryset(task)
    assign_task(actor=owner, task=task, assignee=manager, reason="Colleague away")
    task.refresh_from_db()
    assert task.assignee == manager


# --- step tasks (FIN-10) ---------------------------------------------------------------------------


def test_step_tasks_carry_instructions_open_at_the_record_and_point_to_the_next_step(
    client, actors, process, manager, renewal, django_capture_on_commit_callbacks
):
    instructions = "Ask the contractor for a written position."
    install(actors, process, RENEWAL, [{**STEPS[0], "description": instructions}, *STEPS[1:]])
    instance = start(manager, renewal)
    found = tasks(instance)
    assert found["Consult the contractor"].description == instructions
    assert found["Report"].source_url == reverse("management:contract-detail", args=[renewal.pk])
    client.force_login(manager)
    first = reverse("management:task-detail", args=[found["Consult the contractor"].pk])
    assert "Next step:" not in client.get(first).content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("management:task-transition", args=[found["Consult the contractor"].pk, "done"]))
    run_jobs()
    html = client.get(first).content.decode()
    # Report became ready; Authorization still waits for it and is not offered yet.
    note = html[html.index("Next step:") :][:600]
    found = tasks(instance)
    assert reverse("management:task-detail", args=[found["Report"].pk]) in note
    assert reverse("management:task-detail", args=[found["Authorization"].pk]) not in note


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_flow_start_locks_the_task_graph_before_the_contract(manager, serving, renewal):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # Editing the contract takes the graph lock in pre_save, then updates its row: starting its
    # renewal flow locks the contract in the same order.
    with advisory_lock_before_rows("governance_contract", GRAPH_LOCK):
        flows.start_run(actor=manager, flow_type_code=RENEWAL, subject=renewal)


@pytest.fixture
def planning_manager(user_factory, unit):
    from core.models import RoleAssignment

    user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER, unit=unit)
    return user


def test_a_new_procurement_is_requested_from_planning_then_followed_on_the_contract(
    client, manager, planning_manager, contract, user_factory, unit
):
    from core.forms import person_label
    from core.localization import format_date
    from core.models import AuditEvent, NotificationSeverity
    from core.review import request_subject
    from governance.models import PlanningProcurement
    from governance.services.contracts import contract_next_action
    from governance.services.planning_value import refer_source

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="NEW_PROCUREMENT")
    contract.refresh_from_db()
    url = reverse("management:contract-detail", args=[contract.pk])
    request = reverse("management:contract-renewal-request", args=[contract.pk])
    planner = person_label(planning_manager)
    # Without planning access the manager asks the planners, who are named; the wording is the new procurement's.
    action = contract_next_action(contract, manager)
    assert str(action["action"]) == "Register the new procurement demand" and action["can_act"]
    assert action["responsible"] == "Manager"
    assert [str(item) for item in action["pending"]] == [
        f"Use “Request new procurement planning” at the top of the page: it notifies {planner}."
    ]
    client.force_login(manager)
    html = client.get(url).content.decode()
    assert request in html and "Request new procurement planning" in html
    assert "Record renewal decision" not in html
    # With planning access the planner registers the demand directly, and is the one in charge of it.
    action = contract_next_action(contract, planning_manager)
    assert [str(item) for item in action["pending"]] == [
        "Use “Register new procurement demand” at the top of the page."
    ]
    assert action["responsible"] == planner
    # A reader who cannot take the step is told whom it waits for, with nothing to click.
    reader = contract_next_action(contract, user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit))
    assert reader["can_act"] is False and reader["pending"] == []

    # The request is an action required of the planners, kept on the contract's history.
    client.post(request)
    notice = Notification.objects.get(
        recipient=planning_manager, dedup_key__startswith="planning-renewal-request:"
    )
    assert notice.severity == NotificationSeverity.ACTION and notice.about == request_subject(contract)
    assert str(notice.title) == f"New procurement planning requested: {contract.display_number}"
    events = AuditEvent.objects.filter(
        object_id=str(contract.pk), action="WORKFLOW_RENEWAL_PLANNING_REQUESTED"
    )
    assert events.count() == 1
    # The next action now says when and from whom, and nobody asks twice.
    action = contract_next_action(contract, manager)
    assert action["can_act"] is False and action["responsible"] == planner
    assert [str(item) for item in action["pending"]] == [
        f"Planning requested on {format_date(today)} from {planner}."
    ]
    assert request not in client.get(url).content.decode()
    client.post(request)
    assert events.count() == 1

    # Registering the demand answers the request and tells the manager, who follows it as text.
    demand = refer_source(planning_manager, "contract", contract.pk)
    notice.refresh_from_db()
    assert notice.read_at is not None
    told = Notification.objects.get(recipient=manager, dedup_key__startswith="contract-renewal-demand:")
    assert told.severity == NotificationSeverity.INFO
    assert str(told.title) == f"New procurement demand registered: {contract.display_number}"
    ends = f"Deadline: the current term ends on {format_date(contract.current_end_date)}."
    action = contract_next_action(contract, manager)
    assert str(action["action"]) == "Follow the new procurement"
    assert action["can_act"] is False and action["responsible"] == planner
    assert [(str(item), item.url) for item in action["pending"]] == [
        ("New procurement demand: Open", None),
        (ends, None),
    ]
    with translation.override("pt-br"):  # agrees with "demand" (R5-FIN-04)
        assert demand.get_state_display() == "Aberta"
    page = client.get(url)
    assert page.context["renewal_demand"] is None and request not in page.content.decode()
    # The planner reaches the demand, then the procurement that carries it.
    demand_url = reverse("management:planning-value-detail", args=["needs", demand.pk])
    action = contract_next_action(contract, planning_manager)
    assert action["can_act"] is True
    assert [(str(item), item.url) for item in action["pending"]] == [
        (f"Demand “{demand.title}”: Open", demand_url),
        (ends, None),
    ]
    procurement = PlanningProcurement.objects.create(
        demand=demand,
        title="Replacement support",
        fiscal_year=today.year,
        pca_reference="PCA-1",
        dfd_url="https://example.org/dfd",
        external_url="https://example.org/procurement",
    )
    procurement_url = reverse("management:planning-value-detail", args=["procurements", procurement.pk])
    assert [(str(item), item.url) for item in contract_next_action(contract, planning_manager)["pending"]][
        1
    ] == (
        "Procurement “Replacement support”: Planned",
        procurement_url,
    )
    assert str(contract_next_action(contract, manager)["pending"][1]) == "Procurement: Planned"


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_the_planning_request_locks_the_graph_before_the_contract_and_the_audit_trail(
    manager, planning_manager, contract
):
    from governance.services.contracts import request_renewal_planning
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    ready_contract(contract, manager, ends=timezone.localdate() + timedelta(days=30))
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="NEW_PROCUREMENT")  # asked after deciding
    with advisory_lock_before_rows("governance_contract", GRAPH_LOCK), graph_before_audit():
        request_renewal_planning(contract, manager)


def test_the_demand_actions_survive_a_renew_decision_and_end_with_a_refusal(
    client, manager, planning_manager, serving, contract
):
    from core.forms import person_label
    from core.localization import format_date
    from governance.services.contracts import contract_next_action

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    url = reverse("management:contract-detail", args=[contract.pk])
    refer = reverse("management:planning-value-refer", args=["contract", contract.pk])
    request = reverse("management:contract-renewal-request", args=[contract.pk])
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    contract.refresh_from_db()
    # The renewal's own steps lead the next action; the demand buttons stay available.
    assert str(contract_next_action(contract, manager)["action"]) == "Start the renewal flow"
    client.force_login(manager)
    assert request in client.get(url).content.decode()
    # Once asked, the renewal's next action keeps the request's trail, as a new procurement's does (R5-FIN-02).
    client.post(request)
    action = contract_next_action(contract, manager)
    assert str(action["action"]) == "Start the renewal flow"
    # The process's operators plan too: the planners are named, the planning manager first.
    assert str(action["pending"][-1]).startswith(
        f"Planning requested on {format_date(today)} from {person_label(planning_manager)}"
    )
    client.force_login(planning_manager)
    assert refer in client.get(url).content.decode()
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="WILL_NOT_RENEW")
    html = client.get(url).content.decode()
    assert refer not in html and request not in html


def test_the_flow_panel_leads_the_page_only_while_the_renewal_is_live(client, manager, serving, contract):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=400))
    url = reverse("management:contract-detail", args=[contract.pk])
    client.force_login(manager)

    def panel_before_the_metrics():
        html = client.get(url).content.decode()
        return html.index('id="flow-panel-contract-renewal"') < html.index("Uncommitted balance")

    # Far from the window the card keeps its place after the record and says why it cannot start.
    assert not panel_before_the_metrics()
    html = client.get(url).content.decode()
    assert "can only start from" in html and "Start flow" not in html
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=30))
    assert panel_before_the_metrics()
    # Not renewing, and no flow ever run: the renewal flow does not apply (R5-FIN-04).
    for decision in ("NEW_PROCUREMENT", "WILL_NOT_RENEW"):
        Contract.objects.filter(pk=contract.pk).update(renewal_decision=decision)
        assert 'id="flow-panel-contract-renewal"' not in client.get(url).content.decode()
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    start(manager, contract)
    Contract.objects.filter(pk=contract.pk).update(
        renewal_started_at=None, current_end_date=today + timedelta(days=400)
    )
    assert panel_before_the_metrics()  # a flow run exists for it


def test_the_next_action_never_links_to_a_flow_start_the_window_refuses(client, manager, serving, contract):
    from governance.services.contracts import contract_next_action

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=400))
    # A hand-typed start of renewal makes the contract renewing outside the window.
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=today)
    contract.refresh_from_db()
    # Without the decision the first step is the decision, never the addendum beside a card that says so.
    assert str(contract_next_action(contract, manager)["action"]) == "Record the renewal decision"
    client.force_login(manager)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert (
        '<strong class="metric-state">Renewal decision pending</strong>' in html
    )  # not "Renewal" (R5-FIN-04)
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    contract.refresh_from_db()
    action = contract_next_action(contract, manager)
    addendum = reverse("management:instrument-create", args=[contract.pk]) + "?instrument_type=ADDENDUM"
    assert [item.url for item in action["pending"]] == [addendum]
    client.force_login(manager)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert reverse("management:flow-run-start", args=["contract-renewal", contract.pk]) not in html
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=30))
    contract.refresh_from_db()
    # Inside the window, with the "Renew" decision it prepares, the flow comes before the addendum.
    assert str(contract_next_action(contract, manager)["action"]) == "Start the renewal flow"


def test_a_hand_typed_renewal_start_records_the_decision_before_the_flow_and_the_addendum(
    manager, serving, contract
):
    from governance.services.contracts import contract_next_action

    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=today)
    contract.refresh_from_db()
    assert contract.renewal_state == "RENEWING"
    action = contract_next_action(contract, manager)
    # The same step as START/URGENT: the evaluation it rests on, then the decision.
    assert str(action["action"]) == "Record the renewal decision"
    assert [str(item) for item in action["pending"]] == [
        "An approved performance evaluation from the last 12 months",
        "Record renewal decision",
    ]
    approved = approved_evaluation(contract, manager, today)
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW", renewal_evaluation=approved)
    contract.refresh_from_db()
    assert str(contract_next_action(contract, manager)["action"]) == "Start the renewal flow"
    instance = start(manager, contract)
    assert str(contract_next_action(contract, manager)["action"]) == "Carry out the renewal flow"
    finish(instance, manager)
    contract.refresh_from_db()
    # The flow done, the contract stays renewing until the addendum extends the term.
    assert str(contract_next_action(contract, manager)["action"]) == "Formalize the renewal instrument"


def _restricted_procurement(owner, unit, number=1):
    from governance.models import PlanningProcurement
    from tests.support.planning_value import demand

    return PlanningProcurement.objects.create(
        demand=demand(owner, unit, visibility="RESTRICTED", title="Restricted demand"),
        title="SECRET-PROCUREMENT-TITLE",
        fiscal_year=2026,
        pca_reference=f"PCA-{number}",
        dfd_url="https://example.org/dfd",
        external_url="https://example.org/procurement",
    )


def test_a_restricted_procurement_flow_stays_with_who_sees_the_demand(
    client, actors, process, unit, user_factory
):
    from core.models import RoleAssignment

    def planner():
        user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
        RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER, unit=unit)
        return user

    owner, colleague = planner(), planner()
    procurement = _restricted_procurement(owner, unit)
    install(
        actors,
        process,
        "procurement",
        [step("Step_1", "Prepare", [], 2), step("Step_2", "Review", ["Step_1"], 1, f"user:{colleague.pk}")],
        margin=1,
    )
    instance = start(owner, procurement, "procurement")
    found = tasks(instance)
    prepare, review = found["Prepare"], found["Review"]
    run_url = flows.latest_run("procurement", procurement.pk).url
    listing = reverse("management:flow-run-list")
    client.force_login(owner)
    assert run_url in client.get(listing, {"state": ""}).content.decode()
    client.force_login(colleague)
    assert "SECRET-PROCUREMENT-TITLE" not in client.get(listing, {"state": ""}).content.decode()
    assert client.get(
        reverse("management:flow-run-start", args=["procurement", procurement.pk])
    ).status_code in {403, 404}
    client.post(
        reverse("management:flow-cancel", args=["procurement", procurement.pk]),
        {"reason": "Colleague cancels"},
    )
    assert flows.running_run("procurement", procurement.pk)
    # Nor does the colleague start a flow on another restricted procurement.
    other = _restricted_procurement(owner, unit, number=2)
    refused = client.post(
        reverse("management:flow-run-start", args=["procurement", other.pk]),
        {"target_date": timezone.localdate().isoformat()},
    )
    # A refused POST goes back to the submitting page with the reason (core.middleware), not to a run.
    assert refused.status_code == 403 or refused.url.startswith(reverse("management:index") + "?")
    with pytest.raises(PermissionDenied):
        flows.start_run(actor=colleague, flow_type_code="procurement", subject=other)
    assert not ProcessInstance.objects.filter(subject_id=str(other.pk)).exists()
    # A step's assignee keeps their own task, not the others.
    assert client.get(reverse("management:task-detail", args=[review.pk])).status_code == 200
    assert client.get(reverse("management:task-detail", args=[prepare.pk])).status_code in {403, 404}
    bystander = user_factory(role=Role.PROJECT_MANAGER, unit=unit)  # Manages the unit's tasks, no planning.
    client.force_login(bystander)
    assert client.get(reverse("management:task-detail", args=[prepare.pk])).status_code in {403, 404}
    assert "SECRET-PROCUREMENT-TITLE" not in client.get(reverse("management:task-list")).content.decode()


def test_a_restricted_procurement_pool_step_stays_with_its_pool(client, actors, process, unit, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment
    from work.models import TaskPoolPolicy

    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.GOVERNANCE_MANAGER, unit=unit)
    pool = AccessRole.objects.create(code="FLOW_POOL_TEST", name="Flow pool")
    pool.capabilities.add(*Capability.objects.filter(code__startswith="management.tasks."))
    # A process gives tasks only to an open pool.
    TaskPoolPolicy.objects.create(unit=unit, required_role=pool, self_claim_enabled=True, configured_by=owner)
    member = user_factory(role=None)
    RoleAssignment.objects.create(user=member, role=pool, unit=unit)
    procurement = _restricted_procurement(owner, unit)
    install(
        actors, process, "procurement", [step("Step_1", "Price research", [], 2, f"role:{pool.id}")], margin=1
    )
    task = tasks(start(owner, procurement, "procurement"))["Price research"]
    assert task.assignee is None and task.required_role_id == pool.pk
    client.force_login(member)  # In the pool, without access to the demand.
    assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
    client.force_login(user_factory(role=Role.PROJECT_MANAGER, unit=unit))  # Neither pool nor reader.
    assert client.get(reverse("management:task-detail", args=[task.pk])).status_code in {403, 404}
    assert "SECRET-PROCUREMENT-TITLE" not in client.get(reverse("management:task-list")).content.decode()


def test_renewal_flow_warns_the_renewal_recipients(renewal, user_factory, other_unit):
    """S01-10, S11-08: expired, future or out-of-scope designations get no flow notices."""
    from governance.models import ContractAssignment
    from governance.services.contracts import current_renewal_recipients

    today = timezone.localdate()

    def designate(role, user_role=Role.CONTRACT_INSPECTOR, unit=None, **fields):
        user = user_factory(role=user_role, unit=unit or renewal.unit)
        ContractAssignment.objects.create(
            contract=renewal, role=role, user=user, name=user.username, **fields
        )
        return user

    current = designate("MANAGER")
    administrative = designate("ADMINISTRATIVE_INSPECTOR")
    designate("INSPECTOR", ends_on=today - timedelta(days=5))
    designate("INSPECTOR", starts_on=today + timedelta(days=5))
    designate("SUBSTITUTE_INSPECTOR", unit=other_unit)
    flow_type = get_flow_type("contract-renewal")
    assert flow_type.recipients(renewal) == current_renewal_recipients(renewal) == {current, administrative}

    # Nobody designated can be reached: the unit's contract managers are warned instead.
    ContractAssignment.objects.filter(contract=renewal).delete()
    unit_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    assert unit_manager in flow_type.recipients(renewal)


def test_renewal_demand_notice_reaches_every_renewal_recipient(
    manager, planning_manager, contract, user_factory, unit
):
    from governance.models import ContractAssignment
    from governance.services.planning_value import refer_source

    administrative = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    ContractAssignment.objects.create(
        contract=contract, role="ADMINISTRATIVE_INSPECTOR", name="Administrative", user=administrative
    )
    refer_source(planning_manager, "contract", contract.pk)
    told = set(
        Notification.objects.filter(dedup_key__startswith="contract-renewal-demand:").values_list(
            "recipient", flat=True
        )
    )
    assert told == {administrative.pk}

    # Nobody designated: the unit's contract managers are told (the actor never notifies themself).
    unassigned = Contract.objects.create(
        number="11", year=2026, object="o", supplier=contract.supplier, unit=unit
    )
    refer_source(planning_manager, "contract", unassigned.pk)
    assert Notification.objects.filter(
        recipient=manager, dedup_key__startswith="contract-renewal-demand:"
    ).exists()
