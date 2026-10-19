"""The two engines of a flow run for a record (``settings.FLOW_ENGINE``): the same steps, as a configurable flow
template and as the process built from it (``bpm_steps``, published by its owner), give the same planned dates,
projected end and status, start alerts, record effects and flow panel on the same frozen clock and calendar."""

import re
from datetime import date, datetime, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.localization import localized_date
from core.models import Notification, OrganizationUnit, Role, RoleAssignment
from core.permissions import scope_queryset
from governance.bpms_models import ProcessInstance
from governance.models import Contract, ITProcess, PlanningDemand, PlanningProcurement
from governance.services import bpm, bpms_plan
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import clock as _fixture_clock
from tests.support.bpms import run_jobs
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from tests.support.planning_value import demand
from work import flows
from work import services as work
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.flow_types import get_flow_type
from work.models import TaskStatus
from work.project_services import WorkCalendar

actors, process, contract, clock = _fixture_actors, _fixture_process, _fixture_contract, _fixture_clock
pytestmark = pytest.mark.django_db
RENEWAL, PROCUREMENT = "contract-renewal", "procurement"
MONDAY, TARGET = date(2026, 10, 5), date(2026, 10, 23)  # a Friday, 14 working days later
# Consult (2 days), then Report (3 days), then Authorization after both (1 day): 6 working days, 2 of margin.
STEPS = [("1", "Consult the contractor", 2, ""), ("2", "Report", 3, ""), ("3", "Authorization", 1, "1, 2")]
PLANNED = {
    "Consult the contractor": (MONDAY, date(2026, 10, 6)),
    "Report": (date(2026, 10, 7), date(2026, 10, 9)),
    "Authorization": (date(2026, 10, 12), date(2026, 10, 12)),
}
ENGINES = pytest.mark.parametrize("engine", [flows.LEGACY, flows.BPMS])
KINDS = pytest.mark.parametrize("kind", [RENEWAL, PROCUREMENT])


@pytest.fixture(autouse=True)
def instance_start_clock(monkeypatch):
    """An instance's start reads the test clock too (its field default holds the real ``now``)."""
    monkeypatch.setattr(ProcessInstance._meta.get_field("started_at"), "_get_default", lambda: timezone.now())


def day(when):
    return timezone.make_aware(datetime(when.year, when.month, when.day, 12))


@pytest.fixture
def operator(user_factory, unit):
    """Operates the flows of both kinds in the unit: contracts and planning."""
    user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER, unit=unit)
    return user


@pytest.fixture
def keeper(operator, monkeypatch):
    """The record's people of both kinds."""
    keeper = operator.__class__.objects.create_user(username="keeper")
    for code in (RENEWAL, PROCUREMENT):
        monkeypatch.setattr(type(get_flow_type(code)), "recipients", lambda self, subject: {keeper})
    return keeper


@pytest.fixture
def renewal(contract):
    Contract.objects.filter(pk=contract.pk).update(current_end_date=TARGET, renewal_decision="RENEW")
    contract.refresh_from_db()
    return contract


@pytest.fixture
def procurement(operator, unit, renewal):
    """A procurement for the renewal's contract: its target is the contract's term."""
    need = demand(operator, unit)
    PlanningDemand.objects.filter(pk=need.pk).update(source_contract=renewal)
    return PlanningProcurement.objects.create(
        demand=need,
        title="Support services",
        fiscal_year=2026,
        pca_reference="PCA-1",
        dfd_url="https://example.org/dfd",
        external_url="https://example.org/procurement",
    )


def configure(kind, operator, actors, process):
    """The kind's default template and the default process built from it: whichever engine the kind starts on
    has what it needs, and the other one stays idle."""
    rows = [
        {
            "instance": FlowTemplateStep(
                position=n, code=code, title=title, duration_days=days, assignee=operator
            ),
            "predecessors": before,
        }
        for n, (code, title, days, before) in enumerate(STEPS, 1)
    ]
    template = flows.save_template(
        FlowTemplate(flow_type=kind, name="Steps", safety_margin_days=2, is_default=True), rows
    )
    codes = [step.code for step in template.steps.all()]
    steps = [
        {
            "code": "",
            "name": step.title,
            "performer": "starter",
            "duration": definition.duration_days,
            "predecessors": [f"Step_{codes.index(code) + 1}" for code in definition.predecessors],
        }
        for step, definition in zip(template.steps.all(), flows.template_definitions(template), strict=True)
    ]
    owner = actors[0]
    revision = bpm.steps_draft(owner, process)
    revision = bpm.save_steps(
        owner,
        revision,
        steps=steps,
        responsibilities=[],
        version=revision.version,
        margin=template.safety_margin_days,
    )
    with TestCase.captureOnCommitCallbacks(execute=True):
        bpm.publish(owner, revision, version=revision.version)
    ITProcess.objects.filter(pk=process.pk).update(flow_type=kind, default_for_flow_type=True)


@pytest.fixture
def setup(request, operator, keeper, actors, process, clock):
    """(kind, its record, the operator) with both engines configured, on Monday."""
    kind = request.node.callspec.params["kind"]
    configure(kind, operator, actors, process)
    clock.now = day(MONDAY)
    return kind, request.getfixturevalue("renewal" if kind == RENEWAL else "procurement"), operator


def start(setup, **options):
    kind, subject, operator = setup
    flows.start_run(actor=operator, flow_type_code=kind, subject=subject, **options)
    run_jobs()
    return flows.running_run(kind, subject.pk)


def close(setup, title, when, clock):
    """``title``'s task is done on ``when``, as its page does it; the engine then takes its step."""
    kind, subject, operator = setup
    clock.now = day(when)
    task = next(step.task for step in flows.latest_run(kind, subject.pk).steps if step.title == title)
    with TestCase.captureOnCommitCallbacks(execute=True):
        work.transition_task(actor=operator, task=task, target_status="DONE")
    run_jobs()


def daily(clock, when):
    """Both engines' daily projection, on ``when``."""
    clock.now = day(when)
    with TestCase.captureOnCommitCallbacks(execute=True):
        flows.project_all()
        bpms_plan.reproject_all()


def run(setup):
    kind, subject, _operator = setup
    view = flows.latest_run(kind, subject.pk)
    return view.state, view.schedule_status, view.projected_end


def status_notices(person):
    found = Notification.objects.filter(recipient=person, title__startswith="Flow ")
    return sorted((str(n.title), str(n.message), n.severity) for n in found)


@ENGINES
@KINDS
def test_the_start_plans_the_same_dates(engine, kind, setup):
    with override_settings(FLOW_ENGINE={kind: engine}):
        view = start(setup)
    assert view.engine == engine
    assert {step.title: (step.task.start_date, step.task.due_date) for step in view.steps} == PLANNED
    assert {step.task.assignee for step in view.steps} == {setup[2]}
    assert run(setup) == ("RUNNING", "ON_TRACK", date(2026, 10, 12))
    assert view.target_date == TARGET and view.safety_margin_days == 2


@ENGINES
@KINDS
def test_completions_on_time_complete_on_track(engine, kind, setup, clock):
    with override_settings(FLOW_ENGINE={kind: engine}):
        start(setup)
    close(setup, "Consult the contractor", MONDAY, clock)
    tasks = {step.title: step.task for step in flows.latest_run(kind, setup[1].pk).steps}
    # The task page names the step the closed one made ready (Authorization also waits for Report).
    assert [step.title for step in flows.next_flow_steps(tasks["Consult the contractor"])] == ["Report"]
    close(setup, "Report", date(2026, 10, 8), clock)  # a day early: the rest moves up
    assert run(setup) == ("RUNNING", "ON_TRACK", date(2026, 10, 9))
    close(setup, "Authorization", date(2026, 10, 9), clock)
    assert run(setup) == ("COMPLETED", "ON_TRACK", date(2026, 10, 9))
    tasks["Authorization"].refresh_from_db()
    assert flows.completed_flow_next(tasks["Authorization"], setup[2])["subject"] == str(setup[1])


@ENGINES
@KINDS
def test_a_late_step_turns_the_run_late_and_tells_its_people_once(engine, kind, setup, clock, keeper):
    with override_settings(FLOW_ENGINE={kind: engine}):
        view = start(setup)
    close(setup, "Consult the contractor", date(2026, 10, 6), clock)
    daily(clock, date(2026, 10, 21))
    daily(clock, date(2026, 10, 21))  # the same status tells nobody again
    assert run(setup) == ("RUNNING", "LATE", date(2026, 10, 26))
    last = next(step for step in flows.latest_run(kind, setup[1].pk).steps if step.title == "Authorization")
    assert (last.task.start_date, last.task.due_date) == (date(2026, 10, 26), date(2026, 10, 26))
    late = (
        f"Flow late: {view.subject_label}",
        f"Projected end {localized_date(date(2026, 10, 26))}; target {localized_date(TARGET)}.",
        "CRITICAL",
    )
    assert status_notices(keeper) == status_notices(setup[2]) == [late]
    close(setup, "Report", date(2026, 10, 22), clock)
    close(setup, "Authorization", date(2026, 10, 26), clock)
    assert run(setup) == ("COMPLETED", "LATE", date(2026, 10, 26))


@ENGINES
@KINDS
def test_a_run_at_risk_from_its_start_tells_nobody(engine, kind, setup, clock, keeper):
    """Its status at the start is its baseline: only a worse one later is news."""
    with override_settings(FLOW_ENGINE={kind: engine}):
        start(setup, target_date=date(2026, 10, 13))  # one working day of slack, two of margin
    assert run(setup) == ("RUNNING", "AT_RISK", date(2026, 10, 12))
    daily(clock, MONDAY)
    assert status_notices(keeper) == status_notices(setup[2]) == []


@ENGINES
def test_start_alerts_come_from_the_kinds_engine_only(
    engine, operator, keeper, actors, process, renewal, clock
):
    configure(RENEWAL, operator, actors, process)
    Contract.objects.filter(pk=renewal.pk).update(renewal_decision="UNDECIDED")
    deadline = flows.latest_start(TARGET, 6, 2, WorkCalendar.institutional())
    with override_settings(FLOW_ENGINE={RENEWAL: engine}):
        for days in (31, 30, 7, 0, 0):
            clock.now = day(deadline - timedelta(days=days))
            flows.start_alerts()  # both engines' daily jobs run
            bpms_plan.context_start_alerts()
    found = Notification.objects.filter(recipient=keeper).order_by("created_at")
    prefix = "work:flow-start" if engine == flows.LEGACY else "bpms:context-start"
    assert all(n.dedup_key.startswith(f"{prefix}:{RENEWAL}:") for n in found)
    title = f"Start the flow for {renewal} by {localized_date(deadline)}"
    message = f"6 working days of steps and 2 of margin before {localized_date(TARGET)}."
    link = reverse("management:contract-detail", args=[renewal.pk])
    assert [
        (n.dedup_key.split(":")[-2], str(n.title), str(n.message), n.link, n.severity) for n in found
    ] == [
        ("30", title, message, link, "WARNING"),
        ("7", title, message, link, "WARNING"),
        ("0", title, message, link, "CRITICAL"),
    ]


@ENGINES
def test_the_contract_is_marked_at_the_start_and_cleared_by_a_cancel(engine, setup_renewal, clock):
    setup = setup_renewal
    _kind, renewal, operator = setup
    with override_settings(FLOW_ENGINE={RENEWAL: engine}):
        start(setup)
        renewal.refresh_from_db()
        assert renewal.renewal_started_at == MONDAY
        # Either engine refuses a second flow for the record, whichever started the first.
        other = flows.BPMS if engine == flows.LEGACY else flows.LEGACY
        with (
            override_settings(FLOW_ENGINE={RENEWAL: other}),
            pytest.raises(ValidationError, match="already running"),
        ):
            flows.start_run(actor=operator, flow_type_code=RENEWAL, subject=renewal)
        assert flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Not needed")
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None
    view = flows.latest_run(RENEWAL, renewal.pk)
    assert view.state == "CANCELLED" and {step.task.status for step in view.steps} == {TaskStatus.CANCELLED}
    assert not flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Again")


@pytest.fixture
def setup_renewal(operator, keeper, actors, process, renewal, clock):
    configure(RENEWAL, operator, actors, process)
    clock.now = day(MONDAY)
    return RENEWAL, renewal, operator


def panel(client, renewal):
    """The renewal's flow panel as text, without its heading link and its forms."""
    html = client.get(reverse("management:contract-detail", args=[renewal.pk])).content.decode()
    section = re.search(
        r'<section class="panel mt-4" aria-labelledby="flow-panel-contract-renewal">.*?</section>', html, re.S
    )
    text = re.sub(r'<div class="panel-heading">.*?</div>|<form.*?</form>', "", section.group(0), flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", text).split())


def test_the_panel_shows_either_engines_run_alike_and_cancels_a_process_run(
    setup_renewal, client, clock, user_factory, unit
):
    _kind, renewal, operator = setup_renewal
    client.force_login(operator)
    shown = {}
    for engine in (flows.LEGACY, flows.BPMS):
        with override_settings(FLOW_ENGINE={RENEWAL: engine}):
            start_url = reverse("management:flow-run-start", args=[RENEWAL, renewal.pk])
            page = client.get(start_url).content.decode()
            assert ('name="template"' in page) == (engine == flows.LEGACY)
            data = {"template": flows.default_template(RENEWAL).pk, "target_date": TARGET.isoformat()}
            response = client.post(start_url, data)  # the process engine has no template to choose
            run_jobs()
            view = flows.running_run(RENEWAL, renewal.pk)
            assert view.engine == engine and response.url.split("?")[0] == view.url
            shown[engine] = panel(client, renewal)
            if engine == flows.LEGACY:
                flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Try the process")
    assert shown[flows.LEGACY] == shown[flows.BPMS]
    assert "0 of 3 steps closed" in shown[flows.BPMS] and "Consult the contractor" in shown[flows.BPMS]

    # Who operates the record's flows cancels a process run from the record, without reading the process.
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    assert not scope_queryset(ITProcess.objects.all(), colleague).exists()
    client.force_login(colleague)
    html = client.get(reverse("management:contract-detail", args=[renewal.pk])).content.decode()
    cancel = reverse("management:flow-cancel", args=[RENEWAL, renewal.pk])
    assert cancel in html
    instance = ProcessInstance.objects.get(context=RENEWAL, subject_id=str(renewal.pk))
    assert client.get(reverse("management:process-instance-detail", args=[instance.pk])).status_code == 404
    response = client.post(cancel, {"reason": "Not needed any more"})
    assert response.url.split("?")[0] == reverse("management:contract-detail", args=[renewal.pk])
    instance.refresh_from_db()
    renewal.refresh_from_db()
    assert instance.state == "TERMINATED" and renewal.renewal_started_at is None


def test_a_kind_not_configured_starts_on_the_legacy_engine():
    assert flows.engine("unknown-kind") == flows.LEGACY
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
        assert (flows.engine(RENEWAL), flows.engine(PROCUREMENT)) == (flows.BPMS, flows.LEGACY)


def test_the_process_engine_needs_a_default_process(operator, renewal, clock):
    clock.now = day(MONDAY)
    with (
        override_settings(FLOW_ENGINE={RENEWAL: "bpms"}),
        pytest.raises(ValidationError, match="No process runs for this kind of record by default"),
    ):
        flows.start_run(actor=operator, flow_type_code=RENEWAL, subject=renewal)


def test_the_flows_list_shows_process_runs_to_the_records_readers(setup_renewal, client, user_factory, unit):
    _kind, renewal, operator = setup_renewal
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
        view = start(setup_renewal)
    listing = reverse("management:flow-run-list")
    client.force_login(operator)

    def shown(**filters):
        return view.url in client.get(listing, filters).content.decode()

    assert shown() and shown(flow_type=RENEWAL, schedule="ON_TRACK", state="RUNNING") and shown(state="")
    assert not shown(state="COMPLETED") and not shown(schedule="LATE") and not shown(flow_type=PROCUREMENT)
    assert f"<td>{view.label}</td>" in client.get(listing).content.decode()  # the process, as a template
    client.force_login(
        user_factory(role=Role.CONTRACT_MANAGER, unit=OrganizationUnit.objects.create(code="X", name="X"))
    )
    assert not shown(state="")  # who can't read the record doesn't see its flow
    flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Not needed")
    client.force_login(operator)
    assert shown(state="CANCELLED") and not shown()


def test_on_the_switch_over_day_the_later_run_is_the_latest(setup_renewal, clock):
    _kind, renewal, operator = setup_renewal
    for engine in (flows.LEGACY, flows.BPMS, flows.LEGACY):
        clock.now += timedelta(minutes=5)  # the same day, later
        with override_settings(FLOW_ENGINE={RENEWAL: engine}):
            start(setup_renewal)
        flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Switching")
        assert flows.latest_run(RENEWAL, renewal.pk).engine == engine


def test_switching_engine_changes_nobody_s_flows_list(setup_renewal, client, user_factory, unit):
    """Who sees a record's flow in the Flows list: its starter, or who operates the kind in the run's unit, of
    the record's readers, on either engine."""
    _kind, renewal, operator = setup_renewal
    people = [operator] + [
        user_factory(role=role, unit=unit)
        for role in (Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR, Role.VIEWER)
    ]
    listing = reverse("management:flow-run-list")
    seen = {}
    for engine in (flows.LEGACY, flows.BPMS):
        with override_settings(FLOW_ENGINE={RENEWAL: engine}):
            view = start(setup_renewal)
        seen[engine] = []
        for person in people:
            client.force_login(person)
            seen[engine].append(view.subject_label in client.get(listing).content.decode())
        flows.cancel_for_subject(RENEWAL, renewal.pk, actor=operator, reason="Switching")
    assert seen[flows.LEGACY] == seen[flows.BPMS]
    assert seen[flows.BPMS][:2] == [True, True]


def test_the_flows_list_reads_process_runs_records_in_one_query_per_kind(setup_renewal, client, unit):
    _kind, renewal, operator = setup_renewal
    listing = reverse("management:flow-run-list")
    client.force_login(operator)
    counts = []
    for number in ("11", "12"):
        with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
            start(setup_renewal)
        with CaptureQueriesContext(connection) as queries:
            client.get(listing)
        counts.append(len(queries))
        other = Contract.objects.create(
            number=number,
            year=2026,
            object="Support",
            supplier=renewal.supplier,
            unit=unit,
            current_end_date=TARGET,
            renewal_decision="RENEW",
        )
        setup_renewal = (RENEWAL, other, operator)
    assert counts[0] == counts[1]  # a second listed process run costs no query of its own
