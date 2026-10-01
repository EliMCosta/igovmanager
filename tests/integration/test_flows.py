from __future__ import annotations

from datetime import date, datetime

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, Role
from governance.models import Contract
from governance.services.contracts import close_contract
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows
from work.flow_models import FlowRunState, FlowTemplate, FlowTemplateStep, ScheduleStatus
from work.flow_types import get_flow_type
from work.models import Task, TaskChecklistItem, TaskStatus
from work.services import transition_task

contract = _fixture_contract
pytestmark = pytest.mark.django_db
MONDAY = date(2026, 10, 5)


@pytest.fixture
def manager(user_factory, unit):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=unit)


@pytest.fixture
def template(manager):
    template = FlowTemplate(
        flow_type="contract-renewal", name="Renewal", safety_margin_days=2, is_default=True
    )
    rows = [
        {
            "instance": FlowTemplateStep(
                position=1, title="Consult the contractor", duration_days=2, assignee=manager
            )
        },
        {"instance": FlowTemplateStep(position=2, title="Report", duration_days=3, assignee=manager)},
        {
            "instance": FlowTemplateStep(
                position=3, title="Authorization", duration_days=1, assignee=manager
            ),
            "predecessors": "1, 2",
        },
    ]
    return flows.save_template(template, rows)


@pytest.fixture
def renewal(contract):
    # Friday, 10 working days after the flow's 6-day critical path.
    Contract.objects.filter(pk=contract.pk).update(current_end_date=date(2026, 10, 23))
    contract.refresh_from_db()
    return contract


def start(actor, subject):
    return flows.start_run(actor=actor, flow_type_code="contract-renewal", subject=subject, today=MONDAY)


def close(task, day):
    task.status = TaskStatus.DONE
    task.closed_at = timezone.make_aware(datetime(day.year, day.month, day.day, 12))
    task.save()


def test_start_creates_every_task_with_planned_dates(manager, template, renewal):
    run = start(manager, renewal)
    steps = {step.code: step for step in run.steps.select_related("task")}
    assert [(steps[c].task.start_date, steps[c].task.due_date) for c in "123"] == [
        (MONDAY, date(2026, 10, 6)),
        (date(2026, 10, 7), date(2026, 10, 9)),
        (date(2026, 10, 12), date(2026, 10, 12)),
    ]
    assert all(step.task.assignee == manager for step in steps.values())
    assert run.projected_end == date(2026, 10, 12)
    assert run.schedule_status == ScheduleStatus.ON_TRACK
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == MONDAY
    with pytest.raises(ValidationError, match="A flow is already running"):
        start(manager, renewal)
    # Runs are isolated from later template edits.
    template.steps.filter(code="2").update(duration_days=30)
    assert run.steps.get(code="2").duration_days == 3


def test_late_close_reprojects_and_notifies_once(manager, template, renewal, user_factory):
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    run = start(owner, renewal)
    steps = {step.code: step for step in run.steps.select_related("task")}
    close(steps["1"].task, date(2026, 10, 6))
    today = date(2026, 10, 21)
    run = flows.reproject(run, today=today)
    assert run.schedule_status == ScheduleStatus.LATE
    assert run.steps.get(code="3").task.due_date == date(2026, 10, 26)
    flows.reproject(run, today=today)
    assert Notification.objects.filter(recipient=owner, link__contains=str(run.pk)).count() == 1
    close(steps["2"].task, today)
    close(steps["3"].task, today)
    run = flows.reproject(run, today=today)
    assert run.state == FlowRunState.COMPLETED
    assert run.completed_on == today


def test_task_save_reprojects_after_commit(manager, template, renewal, django_capture_on_commit_callbacks):
    run = start(manager, renewal)
    with django_capture_on_commit_callbacks(execute=True):
        for step in run.steps.select_related("task"):
            close(step.task, MONDAY)
    run.refresh_from_db()
    assert run.state == FlowRunState.COMPLETED
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None


def test_flow_finishes_through_task_pages(
    client, manager, template, renewal, django_capture_on_commit_callbacks
):
    run = start(manager, renewal)
    client.force_login(manager)
    for step in run.steps.select_related("task"):
        url = reverse("management:task-transition", args=[step.task_id, "done"])
        page = client.get(reverse("management:task-detail", args=[step.task_id]))
        assert page.status_code == 200
        assert url in page.content.decode()
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(url)
        assert response.status_code == 302
        step.task.refresh_from_db()
        assert step.task.status == TaskStatus.DONE
        assert step.task.closed_at is not None
    run.refresh_from_db()
    renewal.refresh_from_db()
    assert run.state == FlowRunState.COMPLETED
    assert run.completed_on == timezone.localdate()
    assert renewal.renewal_started_at is None


def test_flow_completion_preserves_executor_and_checklist_guards(manager, template, renewal, user_factory):
    run = start(manager, renewal)
    task = run.steps.first().task
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    with pytest.raises(PermissionDenied):
        transition_task(actor=colleague, task=task, action="done")
    TaskChecklistItem.objects.create(task=task, title="Required evidence")
    with pytest.raises(ValidationError, match="checklist"):
        transition_task(actor=manager, task=task, action="done")
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO


def test_reproject_reads_do_not_grow_with_steps(manager, template, renewal):
    # Writes are audited per changed row; an unchanged projection costs the same for any flow size.
    run = start(manager, renewal)
    with CaptureQueriesContext(connection) as small:
        flows.reproject(run, today=MONDAY)
    for position in range(4, 14):
        FlowTemplateStep.objects.create(
            template=template,
            code=str(position),
            position=position,
            title="Extra",
            duration_days=1,
            assignee=manager,
        )
    flows.cancel_run(run, reason="x")
    run = start(manager, renewal)
    with CaptureQueriesContext(connection) as large:
        flows.reproject(run, today=MONDAY)
    assert len(large) == len(small)


def test_closing_the_contract_cancels_the_flow(manager, template, renewal):
    run = start(manager, renewal)
    close_contract(
        actor=manager, contract=renewal, reason="Closed", objectives="Delivered.", lessons_learned="None."
    )
    run.refresh_from_db()
    assert run.state == FlowRunState.CANCELLED
    assert set(Task.objects.filter(flow_step__run=run).values_list("status", flat=True)) == {
        TaskStatus.CANCELLED
    }


def test_cancelling_every_task_cancels_the_run_and_its_renewal_mark(manager, template, renewal):
    run = start(manager, renewal)
    Task.objects.filter(flow_step__run=run).update(status=TaskStatus.CANCELLED, closed_at=timezone.now())
    run = flows.reproject(run, today=MONDAY)
    assert run.state == FlowRunState.CANCELLED
    renewal.refresh_from_db()
    assert renewal.renewal_started_at is None


def test_start_alerts_escalate_through_every_milestone(manager, template, renewal, monkeypatch):
    # Latest start: Wednesday 14 (6 days of steps and 2 of margin before Friday 23).
    monkeypatch.setattr(get_flow_type("contract-renewal"), "recipients", lambda subject: {manager})
    for today in (date(2026, 9, 30), date(2026, 10, 7), date(2026, 10, 14)):
        flows.start_alerts(today=today)
    keys = Notification.objects.filter(recipient=manager).values_list("dedup_key", flat=True)
    assert sorted(key.split(":")[-2] for key in keys) == ["0", "30", "7"]


def test_duplicating_a_template_twice_keeps_names_unique(template):
    assert len({flows.duplicate_template(template).name for _ in range(2)}) == 2


def test_daily_job_isolates_failures(manager, template, renewal, monkeypatch):
    run = start(manager, renewal)
    real = flows.reproject

    def broken(pk, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(flows, "reproject", broken)
    assert flows.project_all(today=date(2026, 10, 7))["failures"] == 1
    run.refresh_from_db()
    assert run.last_error
    monkeypatch.setattr(flows, "reproject", real)
    assert flows.project_all(today=date(2026, 10, 7)) == {"projected": 1, "cancelled": 0, "failures": 0}


def test_settings_and_run_views_are_guarded(client, manager, template, renewal, user_factory, other_unit):
    run = start(manager, renewal)
    client.force_login(manager)
    assert client.get(reverse("management:flow-template-list")).status_code == 403
    assert client.get(reverse("management:flow-run-detail", args=[run.pk])).status_code == 200
    page = client.get(reverse("management:contract-detail", args=[renewal.pk]))
    assert "Open flow" in page.content.decode()
    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert client.get(reverse("management:flow-run-detail", args=[run.pk])).status_code in {403, 404}
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    for name, args in [
        ("flow-template-list", []),
        ("flow-template-detail", [template.pk]),
        ("flow-template-edit", [template.pk]),
        ("flow-calendar", []),
        ("flow-run-list", []),
    ]:
        assert client.get(reverse(f"management:{name}", args=args)).status_code == 200, name


def test_admin_builds_a_template_in_settings(client, user_factory, manager):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    data = {
        "flow_type": "contract-renewal",
        "name": "Simple renewal",
        "safety_margin_days": "5",
        "is_default": "on",
        "active": "on",
        "steps-TOTAL_FORMS": "3",
        "steps-INITIAL_FORMS": "0",
        "steps-MIN_NUM_FORMS": "1",
        "steps-MAX_NUM_FORMS": "1000",
        # An untouched extra row, as the browser posts it.
        "steps-2-duration_days": "1",
    }
    for index, (title, days, predecessors) in enumerate([("Consultation", "2", ""), ("Amendment", "4", "")]):
        data |= {
            f"steps-{index}-position": str(index + 1),
            f"steps-{index}-title": title,
            f"steps-{index}-duration_days": days,
            f"steps-{index}-assignee": str(manager.pk),
            f"steps-{index}-predecessors": predecessors,
        }
    response = client.post(reverse("management:flow-template-create"), data)
    assert response.status_code == 302, (
        response.context["form"].errors,
        response.context["formset"].errors,
        response.context["formset"].non_form_errors(),
    )
    template = FlowTemplate.objects.get(name="Simple renewal")
    steps = list(template.steps.order_by("position"))
    assert [(s.code, s.duration_days) for s in steps] == [("1", 2), ("2", 4)]
    assert list(steps[1].predecessors.values_list("code", flat=True)) == ["1"]
    assert flows.default_template("contract-renewal") == template
    edit = client.get(reverse("management:flow-template-edit", args=[template.pk])).content.decode()
    # A root step shows "-" so moving it later keeps it a root instead of depending on the previous step.
    assert 'name="steps-0-predecessors" value="-"' in edit
    assert 'name="steps-1-predecessors" value="1"' in edit


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("invalid_steps", [False, True])
def test_replacing_default_template_is_atomic(
    client, user_factory, manager, template, editing, invalid_steps
):
    client.force_login(user_factory(role=Role.ADMIN))
    replacement = flows.duplicate_template(template) if editing else None
    steps = list(replacement.steps.all()) if replacement else [None]
    data = {
        "flow_type": "contract-renewal",
        "name": "Replacement",
        "safety_margin_days": "2",
        "is_default": "on",
        "active": "on",
        "steps-TOTAL_FORMS": str(len(steps)),
        "steps-INITIAL_FORMS": str(len(steps) if editing else 0),
        "steps-MIN_NUM_FORMS": "1",
        "steps-MAX_NUM_FORMS": "1000",
    }
    for index, step in enumerate(steps):
        data.update(
            {
                f"steps-{index}-id": str(step.pk) if step else "",
                f"steps-{index}-position": str(index + 1),
                f"steps-{index}-code": str(index + 1),
                f"steps-{index}-title": f"Step {index + 1}",
                f"steps-{index}-duration_days": "1",
                f"steps-{index}-assignee": str(manager.pk),
                f"steps-{index}-predecessors": "1" if invalid_steps else "-",
            }
        )
    url = (
        reverse("management:flow-template-edit", args=[replacement.pk])
        if editing
        else reverse("management:flow-template-create")
    )
    response = client.post(url, data)
    template.refresh_from_db()
    if invalid_steps:
        assert response.status_code == 200
        assert response.context["form"].non_field_errors()
        assert flows.default_template("contract-renewal") == template
        assert template.is_default
        assert not FlowTemplate.objects.filter(name="Replacement").exists()
    else:
        assert response.status_code == 302
        assert flows.default_template("contract-renewal").name == "Replacement"
        assert not template.is_default


def test_steps_wait_for_their_predecessors(manager, template, renewal):
    run = start(manager, renewal)
    steps = {step.code: step for step in run.steps.select_related("task")}
    with pytest.raises(ValidationError, match="Finish the previous flow steps first: Consult the contractor"):
        transition_task(actor=manager, task=steps["2"].task, action="start")
    transition_task(actor=manager, task=steps["1"].task, action="done")
    transition_task(actor=manager, task=steps["2"].task, action="start")
    assert Task.objects.get(pk=steps["2"].task_id).status == TaskStatus.IN_PROGRESS


def test_contract_explains_a_missing_renewal_template(client, manager, renewal):
    client.force_login(manager)
    page = client.get(reverse("management:contract-detail", args=[renewal.pk])).content.decode()
    assert "No active template exists for this flow type" in page


def test_start_form_preselects_the_only_active_template(template):
    from work.flow_forms import StartFlowForm

    FlowTemplate.objects.filter(pk=template.pk).update(is_default=False)
    form = StartFlowForm(flow_type_code="contract-renewal")
    assert form.initial["template"] == template


def test_run_page_renders_steps_assigned_by_role(client, manager, renewal):
    from core.models import AccessRole

    template = flows.save_template(
        FlowTemplate(flow_type="contract-renewal", name="Pool renewal", is_default=True),
        [
            {
                "instance": FlowTemplateStep(
                    position=1,
                    title="Assess renewal",
                    duration_days=2,
                    required_role=AccessRole.objects.get(code=Role.CONTRACT_MANAGER),
                )
            }
        ],
    )
    run = start(manager, renewal)
    assert run.template == template and run.steps.get().task.assignee is None
    client.force_login(manager)
    response = client.get(reverse("management:flow-run-detail", args=[run.pk]))
    assert response.status_code == 200
    assert "Assess renewal" in response.content.decode()


def test_expired_contract_cannot_start_renewal(manager, template, contract):
    Contract.objects.filter(pk=contract.pk).update(current_end_date=date(2026, 10, 4))
    contract.refresh_from_db()
    with pytest.raises(ValidationError, match="expired contract cannot be renewed"):
        start(manager, contract)
    assert not contract.renewal_started_at
    Contract.objects.filter(pk=contract.pk).update(current_end_date=MONDAY)
    assert start(manager, contract).state == FlowRunState.RUNNING  # the last day still counts
