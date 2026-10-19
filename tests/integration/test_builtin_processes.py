"""The processes the platform ships for contract renewals and procurements: created once a root unit has a
head, owned by them, run by default for their kind."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import (
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    Role,
)
from governance.models import Contract, ITProcess, Lifecycle, ReferenceValue
from governance.services import bpms_plan, builtin_processes
from governance.services.bpm_steps import step_predecessors
from governance.services.bpms_engine import default_process, live_deployment
from tests.support.bpms import run_jobs
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows

contract = _fixture_contract
pytestmark = pytest.mark.django_db
KINDS = {"contract-renewal", "procurement"}


@pytest.fixture
def career():
    return JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI", name="IT Analyst")


@pytest.fixture
def head(user_factory):
    return user_factory(role=None, username="head")


def seat(unit, occupant, career, capture):
    with capture(execute=True):
        return Position.objects.create(
            unit=unit, career_position=career, leadership="HEAD", occupant=occupant
        )


def steps(process):
    nodes = live_deployment(process).graph["nodes"]
    return {node["name"]: node for node in nodes.values() if node["kind"] in {"userTask", "manualTask"}}


def test_a_root_head_gets_one_default_process_per_kind(
    unit, head, career, django_capture_on_commit_callbacks
):
    seat(unit, head, career, django_capture_on_commit_callbacks)

    processes = ITProcess.objects.filter(flow_type__in=KINDS)
    assert {p.flow_type for p in processes} == KINDS
    for process in processes:
        assert (process.unit, process.owner, process.lifecycle) == (unit, head, Lifecycle.ACTIVE)
        assert default_process(process.flow_type) == process
    for process in processes:  # whoever starts the flow from the record carries out its steps
        assert {node["task"]["performer"] for node in steps(process).values()} == {"starter"}

    assert builtin_processes.ensure() == []  # once
    assert processes.count() == 2


def test_a_built_in_process_stays_for_its_kind_and_its_adoption_is_a_standard_change(
    unit, head, career, django_capture_on_commit_callbacks
):
    from django.core.exceptions import ValidationError

    from governance.models import ChangeAssessment
    from governance.services.portfolio import allowed_lifecycle_targets

    seat(unit, head, career, django_capture_on_commit_callbacks)
    process = ITProcess.objects.get(flow_type="procurement")
    assert process.builtin
    change = ChangeAssessment.objects.get(owner_authorized_process=process)
    assert (change.operational_class, change.owner) == ("STANDARD", head)

    assert {target for target, _label, _reason in allowed_lifecycle_targets(process)} == {Lifecycle.SUSPENDED}
    for field, value in (
        ("flow_type", ""),
        ("flow_type", "contract-renewal"),
        ("lifecycle", Lifecycle.RETIRED),
    ):
        candidate = ITProcess.objects.get(pk=process.pk)
        setattr(candidate, field, value)
        with pytest.raises(ValidationError) as raised:
            candidate.full_clean()
        assert field in raised.value.message_dict


def test_the_renewal_checks_interest_and_prices_in_parallel_before_the_legal_review(
    unit, head, career, django_capture_on_commit_callbacks
):
    seat(unit, head, career, django_capture_on_commit_callbacks)
    graph = live_deployment(ITProcess.objects.get(flow_type="contract-renewal")).graph
    name = {ident: node["name"] for ident, node in graph["nodes"].items()}
    before = {name[step]: {name[p] for p in found} for step, found in step_predecessors(graph).items()}
    assert (
        before["Confirm the supplier's interest"] == before["Check prices"] == {"Assess contract performance"}
    )
    assert before["Legal review"] == {"Confirm the supplier's interest", "Check prices"}


def test_a_kind_that_already_has_a_process_gets_none(unit, head, career, django_capture_on_commit_callbacks):
    own = ITProcess.objects.create(
        code="OWN",
        name="Our renewals",
        description="Ours",
        purpose="Ours",
        inputs="Contract",
        outputs="Amendment",
        unit=unit,
        owner=head,
        category=ReferenceValue.objects.filter(kind="PROCESS_CATEGORY").first(),
        next_review=timezone.localdate() + timedelta(days=30),
        flow_type="contract-renewal",
    )
    seat(unit, head, career, django_capture_on_commit_callbacks)
    assert list(ITProcess.objects.filter(flow_type="contract-renewal")) == [own]
    assert ITProcess.objects.filter(flow_type="procurement").count() == 1


def test_without_an_active_head_nothing_is_created_and_the_contract_says_why(
    unit, head, career, contract, user_factory, client, django_capture_on_commit_callbacks
):
    head.is_active = False
    head.save(update_fields=["is_active"])
    Position.objects.create(unit=unit, career_position=career, leadership="HEAD")  # vacant
    assert builtin_processes.ensure() == []
    assert not ITProcess.objects.filter(flow_type__in=KINDS).exists()

    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    page = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert "start once TIC — Information Technology has a head" in page


def test_a_unit_below_the_root_does_not_trigger_it(unit, head, career, django_capture_on_commit_callbacks):
    child = OrganizationUnit.objects.create(code="TIC-APP", name="Applications", parent=unit)
    seat(child, head, career, django_capture_on_commit_callbacks)
    assert not ITProcess.objects.filter(flow_type__in=KINDS).exists()


@pytest.mark.locale("pt-br")
def test_names_are_stored_in_the_organization_language(
    unit, head, career, django_capture_on_commit_callbacks
):
    from core.models import GovernanceSettings

    GovernanceSettings.objects.update_or_create(defaults={"default_language": "pt-br"})
    seat(unit, head, career, django_capture_on_commit_callbacks)
    process = ITProcess.objects.get(flow_type="contract-renewal")
    assert process.name == "Renovação contratual"
    assert "Revisão jurídica" in steps(process)


def test_a_renewal_starts_on_the_built_in_process(
    unit, head, career, contract, user_factory, django_capture_on_commit_callbacks
):
    seat(unit, head, career, django_capture_on_commit_callbacks)
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    instance = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract)
    run_jobs()
    found = {instance.element_name(ident): task for ident, task in bpms_plan.tasks(instance).items()}
    assert len(found) == 5
    first = found["Assess contract performance"]
    assert first.assignee == manager and first.unit_id == unit.pk  # the starter's, in the record's unit
