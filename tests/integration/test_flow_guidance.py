"""What a configurable flow tells the people around it (R3-PROC-02, FIN-10)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.forms import person_label
from core.models import Role
from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    InstrumentType,
)
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows
from work.flow_forms import FlowStepForm
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.models import TaskStatus

contract = _fixture_contract
pytestmark = pytest.mark.django_db


@pytest.fixture
def manager(user_factory, unit):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=unit)


@pytest.fixture
def renewal(contract, manager):
    """A complete contract inside its renewal window, decided "Renew" (the flow prepares that renewal)."""
    ends = timezone.localdate() + timedelta(days=30)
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
    Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW")
    contract.refresh_from_db()
    return contract


def template_with(*steps):
    rows = [{"instance": FlowTemplateStep(position=n, **values)} for n, values in enumerate(steps, 1)]
    return flows.save_template(
        FlowTemplate(flow_type="contract-renewal", name="Renewal", is_default=True), rows
    )


def start(actor, subject):
    return flows.start_run(actor=actor, flow_type_code="contract-renewal", subject=subject)


def test_a_step_without_unit_warns_where_its_assignee_carries_out_tasks(manager, unit, user_factory):
    def warning(assignee):
        form = FlowStepForm(
            data={
                "position": "1",
                "title": "Legal opinion",
                "assignee": str(assignee.pk),
                "duration_days": "1",
            }
        )
        assert form.is_valid(), form.errors
        return getattr(form, "warning", "")

    assert f'Step "Legal opinion": {person_label(manager)} carries out tasks only in {unit};' in warning(
        manager
    )
    assert warning(user_factory(role=Role.CONTRACT_MANAGER)) == ""  # a global grant works everywhere


def test_saving_a_template_warns_per_kept_step_and_not_for_a_deleted_one(client, manager, unit, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    data = {
        "flow_type": "contract-renewal",
        "name": "Warned",
        "safety_margin_days": "2",
        "active": "on",
        "steps-TOTAL_FORMS": "2",
        "steps-INITIAL_FORMS": "0",
        "steps-MIN_NUM_FORMS": "1",
        "steps-MAX_NUM_FORMS": "1000",
    }
    for index, title in enumerate(["Legal opinion", "Dropped step"]):
        data.update(
            {
                f"steps-{index}-position": str(index + 1),
                f"steps-{index}-title": title,
                f"steps-{index}-assignee": str(manager.pk),
                f"steps-{index}-duration_days": "1",
                f"steps-{index}-predecessors": "-",
            }
        )
    data["steps-1-DELETE"] = "on"
    response = client.post(reverse("management:flow-template-create"), data, follow=True)
    warnings = [m.message for m in response.context["messages"] if m.level_tag == "warning"]
    assert FlowTemplate.objects.filter(name="Warned").exists()
    assert len(warnings) == 1 and warnings[0].startswith('Step "Legal opinion": ')
    assert f"carries out tasks only in {unit}" in warnings[0] and "Dropped step" not in warnings[0]


def test_the_start_refusal_names_who_can_change_the_template(manager, renewal, user_factory):
    admin = user_factory(role=Role.ADMIN)
    viewer = user_factory(role=Role.VIEWER, unit=renewal.unit)
    template_with({"title": "Legal opinion", "duration_days": 1, "assignee": viewer})
    with pytest.raises(ValidationError) as refusal:
        start(manager, renewal)
    assert (
        f"Ask an administrator (Settings → Configurable flows): {person_label(admin)}."
        in refusal.value.messages[0]
    )


def test_step_tasks_carry_the_step_description_and_one_final_period(manager, renewal):
    template_with(
        {
            "title": "Legal opinion",
            "duration_days": 1,
            "assignee": manager,
            "description": "Attach the opinion.",
        },
        {"title": "Sign", "duration_days": 1, "assignee": manager},
    )
    run = start(manager, renewal)
    first, second = (step.task for step in run.steps.select_related("task").order_by("position"))
    assert first.description == "Attach the opinion."
    assert run.subject_label.endswith(".") and not second.description.endswith("..")


def test_closing_the_last_step_points_to_the_contract_addendum(client, manager, renewal):
    template_with({"title": "Sign", "duration_days": 1, "assignee": manager})
    run = start(manager, renewal)
    task = run.steps.get().task
    task.status, task.closed_at = TaskStatus.DONE, timezone.now()
    task.save()
    flows.reproject(run)
    client.force_login(manager)
    page = client.get(reverse("management:task-detail", args=[task.pk])).text
    addendum = reverse("management:instrument-create", args=[renewal.pk]) + "?instrument_type=ADDENDUM"
    assert 'id="flow-completed-next"' in page
    assert addendum in page and "Add an addendum that extends the term" in page
    # R4-PROC-03: who comes back through Flows reads the same next step on the completed run.
    run_page = client.get(reverse("management:flow-run-detail", args=[run.pk])).text
    assert 'id="flow-completed-next"' in run_page
    assert addendum in run_page and "Add an addendum that extends the term" in run_page
