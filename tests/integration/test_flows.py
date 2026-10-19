from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from core.models import GovernanceSettings, Notification, Role
from governance.models import Contract
from governance.services.contracts import close_contract
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows
from work.flow_models import FlowRun, FlowRunState, FlowTemplate, FlowTemplateStep, ScheduleStatus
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
    # Friday, 10 working days after the flow's 6-day critical path; the flow follows a "Renew" decision.
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=date(2026, 10, 23), renewal_decision="RENEW"
    )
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
    # The contract stays "renewing" until an addendum extends the term (FIN-02).
    assert renewal.renewal_started_at == run.started_on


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
    assert renewal.renewal_started_at == run.started_on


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
    # On the class: monkeypatch would restore an instance attribute as a bound method left on the shared
    # registered object, hiding later patches of the class.
    monkeypatch.setattr(
        type(get_flow_type("contract-renewal")), "recipients", lambda self, subject: {manager}
    )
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
    run_detail = reverse("management:flow-run-detail", args=[run.pk])
    for name in ("flow-template-list", "flow-calendar", "flow-run-list"):
        assert 'class="filter-toolbar' in client.get(reverse(f"management:{name}")).content.decode(), name
    client.force_login(manager)
    listing = reverse("management:flow-run-list")
    assert run_detail in client.get(listing, {"state": ""}).content.decode()
    assert run_detail not in client.get(listing, {"state": FlowRunState.CANCELLED}).content.decode()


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
    Contract.objects.filter(pk=contract.pk).update(current_end_date=MONDAY, renewal_decision="RENEW")
    assert start(manager, contract).state == FlowRunState.RUNNING  # the last day still counts


def test_renewal_cannot_start_before_the_window_opens(manager, template, contract):
    window = GovernanceSettings.load().start_renewal_days
    Contract.objects.filter(pk=contract.pk).update(current_end_date=MONDAY + timedelta(days=window + 1))
    contract.refresh_from_db()
    with pytest.raises(ValidationError, match="renewal can only start"):
        start(manager, contract)
    assert not contract.renewal_started_at
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=MONDAY + timedelta(days=window), renewal_decision="RENEW"
    )
    assert start(manager, contract).state == FlowRunState.RUNNING  # the window's first day counts


def test_template_graph_uses_saved_codes_dependencies_and_responsibilities(template, manager, unit):
    from work.flow_diagrams import template_graph

    graph = template_graph(template)
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert nodes["step_1"]["name"] == "Consult the contractor"
    assert nodes["step_1"]["duration_days"] == 2
    assert nodes["join_3"]["type"] == "parallelGateway"
    assert nodes["fork_1"]["type"] == "parallelGateway"
    assert {f["source"] for f in graph["flows"] if f["target"] == "join_3"} == {"fork_1", "step_2"}
    first = template.steps.get(code="1")
    first.description = 'Inspect <documents> & "evidence".'
    first.unit = unit
    first.save()
    second = template.steps.get(code="2")
    second.assignee = None
    second.required_role_id = Role.CONTRACT_MANAGER
    second.save()
    # Reordering positions in persisted data never invents new predecessor edges.
    template.steps.filter(code="1").update(position=10)
    template.steps.filter(code="2").update(position=20)
    template.refresh_from_db()
    changed = template_graph(template)
    assert changed["flows"] == graph["flows"]
    changed_nodes = {n["id"]: n for n in changed["nodes"]}
    assert changed_nodes["step_1"]["documentation"] == first.description
    assert str(unit) in changed_nodes["step_1"]["actor"]
    assert changed_nodes["step_1"]["actor"] != changed_nodes["step_2"]["actor"]
    assert changed_nodes["step_1"]["element_id"] == nodes["step_1"]["element_id"]


def test_template_graph_parallel_roots_and_empty_configuration(manager):
    from work.flow_diagrams import template_graph

    template = FlowTemplate.objects.create(flow_type="contract-renewal", name="Parallel")
    assert template_graph(template) is None
    for i in range(1, 3):
        FlowTemplateStep.objects.create(
            template=template,
            code=f"parallel-{i}",
            position=i,
            title=f"Independent {i}",
            assignee=manager,
            duration_days=i,
        )
    graph = template_graph(template)
    assert {n["id"] for n in graph["nodes"] if n["type"] == "parallelGateway"} == {"flow_fork", "flow_join"}
    assert {f["target"] for f in graph["flows"] if f["source"] == "flow_fork"} == {
        "step_parallel-1",
        "step_parallel-2",
    }
    assert {f["source"] for f in graph["flows"] if f["target"] == "flow_join"} == {
        "step_parallel-1",
        "step_parallel-2",
    }


@pytest.mark.parametrize(
    "dependencies",
    [
        {"start": (), "other": (), "a": ("start",), "b": ("start",)},
        {"a": (), "b": (), "end": ("a", "b"), "other": ()},
    ],
    ids=["start-code", "end-code"],
)
def test_template_graph_boundary_ids_do_not_collide_with_step_codes(manager, dependencies):
    from work.flow_diagrams import template_graph

    template = FlowTemplate.objects.create(flow_type="contract-renewal", name="Boundary codes")
    steps = {}
    for position, code in enumerate(dependencies, 1):
        step = FlowTemplateStep(
            template=template, code=code, position=position, title=code, assignee=manager, duration_days=1
        )
        step.full_clean()
        step.save()
        steps[code] = step
    for code, predecessors in dependencies.items():
        steps[code].predecessors.set(steps[p] for p in predecessors)

    graph = template_graph(template)
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert len(nodes) == len(graph["nodes"])
    incoming = {node_id: set() for node_id in nodes}
    for flow in graph["flows"]:
        assert flow["source"] in nodes and flow["target"] in nodes
        incoming[flow["target"]].add(flow["source"])

    # Crossing only gateways must recover exactly the saved predecessor tasks.
    def predecessors(node_id):
        result = set()
        pending = list(incoming[node_id])
        seen = set()
        while pending:
            source = pending.pop()
            if source in seen:
                continue
            seen.add(source)
            if nodes[source]["type"] == "userTask":
                result.add(nodes[source]["code"])
            else:
                pending.extend(incoming[source])
        return result

    for code, expected in dependencies.items():
        assert predecessors(f"step_{code}") == set(expected)


def test_template_read_permission_is_global_and_does_not_grant_mutations(
    client, user_factory, template, unit
):
    from core.models import AccessRole, Capability, RoleAssignment

    role = AccessRole.objects.create(code="FLOW_DOC_READ", name="Flow documentation reader")
    role.capabilities.add(Capability.objects.get(code="settings.flows.read"))
    actor = user_factory(role=None)
    assignment = RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    client.force_login(actor)
    detail = reverse("management:flow-template-detail", args=[template.pk])
    assert client.get(detail).status_code == 403
    assignment.unit = None
    assignment.save()
    response = client.get(detail)
    assert response.status_code == 200
    assert response.context["editor_config"]["editable"] is False
    assert response.context["template_graph"]["nodes"]
    assert not response.context["can_manage"]
    assert response.context["reference_url"]
    assert client.get(response.context["reference_url"]).status_code == 200
    html = response.content.decode()
    assert reverse("management:flow-template-edit", args=[template.pk]) not in html
    assert reverse("management:flow-template-duplicate", args=[template.pk]) not in html
    assert client.get(reverse("management:flow-template-list")).status_code == 200
    for route, args in [
        ("flow-template-edit", [template.pk]),
        ("flow-template-create", []),
        ("flow-calendar", []),
    ]:
        assert client.get(reverse("management:" + route, args=args)).status_code == 403
    assert client.post(reverse("management:flow-template-duplicate", args=[template.pk])).status_code == 403
    assert set(role.capabilities.values_list("code", flat=True)) == {"settings.flows.read"}


def test_template_links_match_type_metadata_and_explicit_managed_association(
    client, user_factory, template, unit
):
    from core.models import AccessRole, Capability, ModuleConfiguration, RoleAssignment
    from governance.services.process_reference import adopt
    from tests.support.it_processes import make_process

    admin = user_factory(role=Role.ADMIN)
    role = AccessRole.objects.create(code="FLOW_PROCESS_READ", name="Manage associated processes")
    role.capabilities.add(*Capability.objects.filter(code__startswith="portfolio.processes."))
    RoleAssignment.objects.create(user=admin, role=role, unit=unit)
    client.force_login(admin)
    url = reverse("management:flow-template-detail", args=[template.pk])
    response = client.get(reverse("management:process-reference-detail", args=["contract-renewal"]))
    assert url in response.content.decode()
    response = client.get(reverse("management:process-reference-detail", args=["procurement-flow"]))
    assert url not in response.content.decode()
    process = make_process(unit, admin)
    template.process = process
    template.save()
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert url in response.content.decode()
    adopted, _ = adopt(admin, "contract-renewal", unit=unit, owner=admin, next_review=date(2027, 1, 1))
    response = client.get(reverse("management:process-detail", args=[adopted.pk]))
    assert url not in response.content.decode()  # A matching reference key is not an explicit association.
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    response = client.get(url)
    assert response.status_code == 200 and response.context["reference_url"]
    assert client.get(response.context["reference_url"]).status_code == 200


def test_template_diagram_changes_preserve_existing_run_steps(manager, template, renewal):
    from work.flow_diagrams import template_graph

    run = start(manager, renewal)
    frozen = list(run.steps.values("code", "title", "duration_days", "predecessor_codes", "task_id"))
    template.steps.filter(code="2").update(
        title="Changed future work", description="Changed instructions", duration_days=12
    )
    second = template.steps.get(code="2")
    second.predecessors.clear()
    template.refresh_from_db()
    graph = template_graph(template)
    assert next(n for n in graph["nodes"] if n["id"] == "step_2")["name"] == "Changed future work"
    flows.reproject(run, today=MONDAY)
    assert list(run.steps.values("code", "title", "duration_days", "predecessor_codes", "task_id")) == frozen


def test_pages_name_pending_predecessors_before_the_attempt(client, manager, template, renewal):
    run = start(manager, renewal)
    steps = {step.code: step for step in run.steps.select_related("task")}
    client.force_login(manager)
    page = client.get(reverse("management:task-detail", args=[steps["2"].task_id])).content.decode()
    assert 'id="flow-order-required"' in page
    assert 'disabled aria-describedby="flow-order-required"' in page
    assert reverse("management:task-detail", args=[steps["1"].task_id]) in page
    flow_page = client.get(reverse("management:flow-run-detail", args=[run.pk])).content.decode()
    assert f'title="{steps["1"].code}">{steps["1"].title}</a>' in flow_page
    assert flow_page.count("Ready to start") == 1
    Task.objects.filter(pk=steps["1"].task_id).update(status=TaskStatus.IN_PROGRESS)
    flow_page = client.get(reverse("management:flow-run-detail", args=[run.pk])).content.decode()
    assert "Ready to start" not in flow_page


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_flow_start_does_not_deadlock_with_a_graph_holder(manager, template, renewal):
    # A responsibility-source save (e.g. a continuity plan edit) takes the graph lock in pre_save,
    # then the audit lock; starting a flow audits its run before it creates the step tasks.
    from core.models import AuditEvent
    from tests.support.lock_order import race_with_lock_holder
    from work.project_services import lock_graph

    race_with_lock_holder(
        lock_graph,
        lambda: start(manager, renewal),
        holder_then=lambda: AuditEvent.append(action="WORKFLOW", object_type="test.workflow"),
    )

    assert flows.running_run("contract-renewal", renewal.pk)


# --- renewal journey (FIN-02, PROC-05) ------------------------------------------------------------


def finish(run, day=MONDAY):
    for step in run.steps.select_related("task"):
        close(step.task, day)
    return flows.reproject(run, today=day)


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


def test_completed_renewal_flow_keeps_the_contract_renewing_until_an_addendum(manager, template, renewal):
    from governance.models import ContractInstrument, ContractRenewalDecision, InstrumentType

    run = finish(start(manager, renewal))
    assert run.state == FlowRunState.COMPLETED
    renewal.refresh_from_db()
    assert renewal.renewal_started_at == MONDAY
    ContractInstrument.objects.create(
        contract=renewal,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=date(2026, 10, 24),
        end_date=date(2027, 10, 23),
        value=None,
    )
    renewal.refresh_from_db()
    assert renewal.current_end_date == date(2027, 10, 23)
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
    manager, template, contract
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
    run = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    action = contract_next_action(contract)
    assert str(action["action"]) == "Carry out the renewal flow"
    assert [item.url for item in action["pending"]] == [reverse("management:flow-run-detail", args=[run.pk])]
    finish(run, today)
    addendum = reverse("management:instrument-create", args=[contract.pk]) + "?instrument_type=ADDENDUM"
    action = contract_next_action(contract)
    assert [(str(item), item.url) for item in action["pending"]] == [
        ("Add an addendum that extends the term", addendum)
    ]


def test_the_renewal_flow_starts_only_after_a_renew_decision(client, manager, template, contract):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=30))
    flow_type = get_flow_type("contract-renewal")
    url = reverse("management:contract-detail", args=[contract.pk])
    client.force_login(manager)
    # Undecided: the flow cannot jump the decision (and its approved evaluation); the card says why.
    assert not flow_type.startable(contract)
    with pytest.raises(ValidationError, match="Record the renewal decision before starting the flow"):
        flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    assert contract in flow_type.pending_start(contract.current_end_date)  # the start deadline still warns
    # A new procurement replaces the contract: no renewal flow is offered or accepted.
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="NEW_PROCUREMENT")
    contract.refresh_from_db()
    assert not flow_type.is_open(contract)
    assert "Start flow" not in client.get(url).content.decode()
    with pytest.raises(ValidationError, match="no longer accepts a flow"):
        flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    assert contract not in flow_type.pending_start(contract.current_end_date)
    # "Renew" opens the start, and the alert keeps warning until the flow starts.
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    contract.refresh_from_db()
    assert flow_type.startable(contract) and contract in flow_type.pending_start(contract.current_end_date)
    assert "Start flow" in client.get(url).content.decode()
    flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)


def test_an_evaluation_under_way_is_the_pending_item_instead_of_a_new_one(
    client, manager, template, contract, user_factory, unit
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
    client, manager, template, contract, user_factory, unit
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


def test_contract_page_offers_the_addendum_instead_of_a_new_flow_once_the_run_completed(
    client, manager, template, contract
):
    today = timezone.localdate()
    ready_contract(contract, manager, ends=today + timedelta(days=20))
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    client.force_login(manager)
    url = reverse("management:contract-detail", args=[contract.pk])
    assert "Start flow" in client.get(url).content.decode()
    run = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    run = finish(run, today)
    html = client.get(url).content.decode()
    assert run.state == FlowRunState.COMPLETED
    assert "Start flow" not in html and "Latest start to finish before the target date" not in html
    assert "?instrument_type=ADDENDUM" in html
    # A new term date makes the previous run history, not the current renewal.
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=350))
    assert "Start flow" in client.get(url).content.decode()


def test_instrument_form_honours_the_requested_type(client, manager, contract):
    client.force_login(manager)
    url = reverse("management:instrument-create", args=[contract.pk])
    form = client.get(url, {"instrument_type": "ADDENDUM"}).context["form"]
    assert form.initial["instrument_type"] == "ADDENDUM"
    assert client.get(url, {"instrument_type": "NOPE"}).context["form"].initial["instrument_type"] != "NOPE"


def test_a_completed_run_outranks_a_cancelled_one_started_the_same_day(client, manager, template, renewal):
    from django.template import Context
    from django.test import RequestFactory

    from governance.templatetags.flows import flow_panel

    cancelled = start(manager, renewal)
    flows.cancel_run(cancelled, actor=manager, reason="Wrong template")
    completed = finish(start(manager, renewal))
    request = RequestFactory().get("/")
    request.user = manager
    panel = flow_panel(Context({"request": request}), "contract-renewal", renewal)
    assert panel["run"].pk == completed.pk


# --- step responsibility (PROC-02) -----------------------------------------------------------------


def test_template_step_assignee_must_carry_out_tasks_in_the_step_unit(
    manager, unit, other_unit, user_factory
):
    from work.flow_forms import FlowStepForm

    viewer = user_factory(role=Role.VIEWER, unit=unit)
    elsewhere = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)

    def validate(assignee):
        form = FlowStepForm(
            data={
                "position": "1",
                "title": "Legal opinion",
                "unit": str(unit.pk),
                "assignee": str(assignee.pk),
                "duration_days": "1",
            }
        )
        form.is_valid()
        return form

    assert "assignee" not in validate(manager).errors
    assert "cannot carry out tasks" in " ".join(validate(elsewhere).errors["assignee"])
    # The picker offers people who can carry out tasks somewhere, not everyone with a login.
    offered = set(FlowStepForm().fields["assignee"].queryset)
    assert {manager, elsewhere} <= offered and viewer not in offered
    assert "assignee" in validate(viewer).errors


def test_start_refuses_a_step_whose_assignee_cannot_carry_it_out(manager, template, renewal, user_factory):
    viewer = user_factory(role=Role.VIEWER, unit=renewal.unit)
    step = template.steps.get(code="2")
    step.assignee = viewer
    step.save()
    with pytest.raises(ValidationError, match='Step "Report".*cannot carry out tasks'):
        start(manager, renewal)
    assert not flows.running_run("contract-renewal", renewal.pk)
    viewer.is_active = False
    viewer.save()
    with pytest.raises(ValidationError, match='Step "Report"'):
        start(manager, renewal)


def test_flow_owner_sees_and_reassigns_a_stuck_step(client, manager, template, renewal, user_factory):
    from core.models import RoleAssignment
    from work.permissions import (
        can_reassign_task,
        can_view_task,
        task_assignee_queryset,
        task_queryset_for_user,
    )
    from work.services import assign_task

    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    template.steps.filter(code="1").update(assignee=colleague)
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    run = start(owner, renewal)
    task = run.steps.get(code="1").task
    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=renewal.unit)
    assert not can_view_task(outsider, task) and not can_reassign_task(outsider, task)
    # The colleague loses the permission to work in the unit: the step is stuck.
    RoleAssignment.objects.filter(user=colleague).delete()
    assert can_view_task(owner, task) and can_reassign_task(owner, task)
    assert task_queryset_for_user(owner).filter(pk=task.pk).exists()
    assert not task_queryset_for_user(outsider).filter(pk=task.pk).exists()
    client.force_login(owner)
    assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
    assert manager in task_assignee_queryset(task)
    assign_task(actor=owner, task=task, assignee=manager, reason="Colleague left the unit")
    task.refresh_from_db()
    assert task.assignee == manager


# --- default template (PROC-06) --------------------------------------------------------------------


def test_new_default_template_names_the_one_it_replaces(client, user_factory, manager, template):
    from django.contrib.messages import get_messages

    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    page = client.get(reverse("management:flow-template-create")).content.decode()
    # The checkbox says what it will replace before it is ticked.
    assert "Renewal" in page[page.index('name="is_default"') :][:600]
    data = {
        "flow_type": "contract-renewal",
        "name": "Fast renewal",
        "safety_margin_days": "1",
        "is_default": "on",
        "active": "on",
        "steps-TOTAL_FORMS": "1",
        "steps-INITIAL_FORMS": "0",
        "steps-MIN_NUM_FORMS": "1",
        "steps-MAX_NUM_FORMS": "1000",
        "steps-0-position": "1",
        "steps-0-title": "Decide",
        "steps-0-duration_days": "1",
        "steps-0-assignee": str(manager.pk),
        "steps-0-predecessors": "-",
    }
    response = client.post(reverse("management:flow-template-create"), data)
    assert response.status_code == 302
    text = " ".join(str(message) for message in get_messages(response.wsgi_request))
    assert 'replaces "Renewal"' in text
    assert not FlowTemplate.objects.get(pk=template.pk).is_default


# --- step tasks (FIN-10) ---------------------------------------------------------------------------


def test_step_tasks_carry_instructions_open_at_the_record_and_point_to_the_next_step(
    client, manager, template, renewal, django_capture_on_commit_callbacks
):
    template.steps.filter(code="1").update(description="Ask the contractor for a written position.")
    run = start(manager, renewal)
    steps = {step.code: step for step in run.steps.select_related("task")}
    assert steps["1"].task.description == "Ask the contractor for a written position."
    # A step without instructions still says where it sits in the flow and for which record.
    fallback = steps["2"].task.display_description
    assert "Step 2 of 3" in fallback and str(renewal) in fallback
    assert steps["1"].task.source_url == reverse("management:contract-detail", args=[renewal.pk])
    client.force_login(manager)
    first = reverse("management:task-detail", args=[steps["1"].task_id])
    assert "Next step:" not in client.get(first).content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("management:task-transition", args=[steps["1"].task_id, "done"]))
    html = client.get(first).content.decode()
    # Step 2 became ready; step 3 still waits for it and is not offered yet.
    note = html[html.index("Next step:") :][:600]
    assert reverse("management:task-detail", args=[steps["2"].task_id]) in note
    assert reverse("management:task-detail", args=[steps["3"].task_id]) not in note


def test_run_page_stacks_the_steps_and_explains_the_dates_and_the_risk(client, manager, template, renewal):
    run = start(manager, renewal)
    FlowRun.objects.filter(pk=run.pk).update(
        schedule_status=ScheduleStatus.AT_RISK, target_date=date(2026, 10, 13)
    )
    client.force_login(manager)
    html = client.get(reverse("management:flow-run-detail", args=[run.pk])).content.decode()
    table = html[html.index("operational-table") :]
    for label in ("Step", "Responsible", "Status", "Planned", "Projected / actual", "Delay (working days)"):
        assert f'data-label="{label}"' in table, label
    assert "baseline set when the flow started" in html
    assert 'title="The projected end leaves less than 2 working days of slack' in html


def test_template_detail_names_people_and_predecessor_steps(client, user_factory, template, manager):
    from core.forms import person_label

    manager.first_name, manager.last_name = "Elena", "Contracts"
    manager.save()
    from core.models import AccessRole, Capability, RoleAssignment

    role = AccessRole.objects.create(code="FLOW_DOC_READ", name="Flow documentation reader")
    role.capabilities.add(Capability.objects.get(code="settings.flows.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=None)
    client.force_login(reader)
    page = client.get(reverse("management:flow-template-detail", args=[template.pk]))
    assert page.context["steps"][2]["predecessors"] == ["Consult the contractor", "Report"]
    assert person_label(manager) in page.text and manager.username not in page.text


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_flow_start_locks_the_task_graph_before_the_contract(manager, template, renewal):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # Editing the contract takes the graph lock in pre_save, then updates its row: starting its
    # renewal flow locks the contract in the same order.
    with advisory_lock_before_rows("governance_contract", GRAPH_LOCK):
        start(manager, renewal)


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
    client, manager, planning_manager, template, contract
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
    assert str(action["pending"][-1]) == (
        f"Planning requested on {format_date(today)} from {person_label(planning_manager)}."
    )
    client.force_login(planning_manager)
    assert refer in client.get(url).content.decode()
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="WILL_NOT_RENEW")
    html = client.get(url).content.decode()
    assert refer not in html and request not in html


def test_the_flow_panel_leads_the_page_only_while_the_renewal_is_live(client, manager, template, contract):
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
    flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    Contract.objects.filter(pk=contract.pk).update(
        renewal_started_at=None, current_end_date=today + timedelta(days=400)
    )
    assert panel_before_the_metrics()  # a flow run exists for it


def test_the_next_action_never_links_to_a_flow_start_the_window_refuses(client, manager, template, contract):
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
    manager, template, contract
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
    run = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=today)
    assert str(contract_next_action(contract, manager)["action"]) == "Carry out the renewal flow"
    finish(run, today)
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


def test_a_restricted_procurement_flow_stays_with_who_sees_the_demand(client, unit, user_factory):
    from core.models import RoleAssignment

    def planner():
        user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
        RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER, unit=unit)
        return user

    owner, colleague = planner(), planner()
    procurement = _restricted_procurement(owner, unit)
    flows.save_template(
        FlowTemplate(flow_type="procurement", name="Procurement flow", safety_margin_days=1, is_default=True),
        [
            {"instance": FlowTemplateStep(position=1, title="Prepare", duration_days=2, assignee=owner)},
            {"instance": FlowTemplateStep(position=2, title="Review", duration_days=1, assignee=colleague)},
        ],
    )
    run = flows.start_run(actor=owner, flow_type_code="procurement", subject=procurement, today=MONDAY)
    prepare, review = (run.steps.get(position=position).task for position in (1, 2))
    detail = reverse("management:flow-run-detail", args=[run.pk])
    client.force_login(owner)
    assert detail in client.get(reverse("management:flow-run-list"), {"state": ""}).content.decode()
    client.force_login(colleague)
    assert (
        "SECRET-PROCUREMENT-TITLE"
        not in client.get(reverse("management:flow-run-list"), {"state": ""}).content.decode()
    )
    assert client.get(detail).status_code in {403, 404}
    assert client.get(
        reverse("management:flow-run-start", args=["procurement", procurement.pk])
    ).status_code in {403, 404}
    client.post(reverse("management:flow-run-cancel", args=[run.pk]), {"reason": "Colleague cancels"})
    run.refresh_from_db()
    assert run.state == FlowRunState.RUNNING
    # Nor does the colleague start a flow on another restricted procurement.
    other = _restricted_procurement(owner, unit, number=2)
    start = reverse("management:flow-run-start", args=["procurement", other.pk])
    refused = client.post(start, {"template": run.template_id})
    # A refused POST goes back to the submitting page with the reason (core.middleware), not to a run.
    assert refused.status_code == 403 or refused.url.startswith(reverse("management:index") + "?")
    with pytest.raises(PermissionDenied):
        flows.start_run(actor=colleague, flow_type_code="procurement", subject=other, today=MONDAY)
    assert not FlowRun.objects.filter(subject_id=str(other.pk)).exists()
    # A step's assignee keeps their own task, not the others.
    assert client.get(reverse("management:task-detail", args=[review.pk])).status_code == 200
    assert client.get(reverse("management:task-detail", args=[prepare.pk])).status_code in {403, 404}
    bystander = user_factory(role=Role.PROJECT_MANAGER, unit=unit)  # Manages the unit's tasks, no planning.
    client.force_login(bystander)
    assert client.get(reverse("management:task-detail", args=[prepare.pk])).status_code in {403, 404}
    assert "SECRET-PROCUREMENT-TITLE" not in client.get(reverse("management:task-list")).content.decode()


def test_a_restricted_procurement_pool_step_stays_with_its_pool(client, unit, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment

    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.GOVERNANCE_MANAGER, unit=unit)
    pool = AccessRole.objects.create(code="FLOW_POOL_TEST", name="Flow pool")
    pool.capabilities.add(*Capability.objects.filter(code__startswith="management.tasks."))
    member = user_factory(role=None)
    RoleAssignment.objects.create(user=member, role=pool, unit=unit)
    procurement = _restricted_procurement(owner, unit)
    flows.save_template(
        FlowTemplate(flow_type="procurement", name="Procurement flow", safety_margin_days=1, is_default=True),
        [
            {
                "instance": FlowTemplateStep(
                    position=1, title="Price research", duration_days=2, required_role=pool
                )
            }
        ],
    )
    run = flows.start_run(actor=owner, flow_type_code="procurement", subject=procurement, today=MONDAY)
    step = run.steps.get().task
    client.force_login(member)  # In the pool, without access to the demand.
    assert client.get(reverse("management:task-detail", args=[step.pk])).status_code == 200
    client.force_login(user_factory(role=Role.PROJECT_MANAGER, unit=unit))  # Neither pool nor reader.
    assert client.get(reverse("management:task-detail", args=[step.pk])).status_code in {403, 404}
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
