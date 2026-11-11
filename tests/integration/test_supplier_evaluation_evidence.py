from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.models import (
    Contract,
    ContractObligation,
    ContractPerformanceReview,
    MeasurementState,
    Supplier,
    SupplierEvaluation,
)

pytestmark = pytest.mark.django_db


def _evaluation(unit, evaluator, supplier, **kwargs):
    kwargs = {"period_start": date(2026, 1, 1), **kwargs}
    return SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_end=date(2026, 6, 30),
        evaluator=evaluator,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Observed",
        **kwargs,
    )


def test_evaluation_shows_obligations_of_the_period(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role_id=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    ContractObligation.objects.create(
        contract=contract,
        title="Guarantee",
        description="D",
        due_date=date(2026, 3, 1),
        status="NONCOMPLIANT",
    )
    ContractObligation.objects.create(
        contract=contract, title="Report", description="D", due_date=date(2026, 12, 1), status="NONCOMPLIANT"
    )
    evaluation = _evaluation(unit, manager, supplier, contract=contract)
    client.force_login(manager)
    page = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk]))
    assert page.status_code == 200
    evidence = page.context["evidence"]
    assert evidence["obligations_total"] == 1
    assert [item.title for item in evidence["noncompliant_obligations"]] == ["Guarantee"]


def test_evaluated_contract_must_belong_to_the_supplier(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other = Contract.objects.create(
        number="2", year=2026, object="Obj", supplier=Supplier.objects.create(legal_name="Other"), unit=unit
    )
    evaluation = SupplierEvaluation(
        supplier=Supplier.objects.create(legal_name="Acme"),
        unit=unit,
        contract=other,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 6, 30),
        evaluator=manager,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="x",
    )
    with pytest.raises(ValidationError):
        evaluation.full_clean()


def test_evaluator_without_contract_access_is_told_so(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    evaluation = _evaluation(unit, manager, supplier)
    client.force_login(manager)
    page = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk]))
    assert page.context["evidence"]["contracts_visible"] is False


def test_evaluation_manager_picks_the_suppliers_of_their_units(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    Supplier.objects.create(legal_name="Elsewhere")
    client.force_login(manager)

    form = client.get(reverse("management:supplier-evaluation-create")).context["form"]

    assert list(form.fields["supplier"].queryset) == [supplier]


def test_evaluation_form_explains_an_empty_supplier_list(client, unit, user_factory):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    page = client.get(reverse("management:supplier-evaluation-create")).content.decode()
    assert "No supplier is available" in page


def test_evaluation_contracts_follow_the_selected_supplier(client, unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    acme, other = (Supplier.objects.create(legal_name=name) for name in ("Acme", "Other"))
    own = Contract.objects.create(number="1", year=2026, object="Obj", supplier=acme, unit=unit)
    foreign = Contract.objects.create(number="2", year=2026, object="Obj", supplier=other, unit=unit)
    client.force_login(manager)
    url = reverse("management:supplier-evaluation-create")

    form = client.get(url, {"supplier": str(acme.pk)}).context["form"]
    assert list(form.fields["contract"].queryset) == [own]

    response = client.post(url, {"supplier": str(acme.pk), "contract": str(foreign.pk)})
    assert "contract" in response.context["form"].errors


def test_a_chosen_contract_fixes_the_evaluation_unit(client, unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    acme = Supplier.objects.create(legal_name="Acme")
    own = Contract.objects.create(number="1", year=2026, object="Obj", supplier=acme, unit=unit)
    client.force_login(manager)
    url = reverse("management:supplier-evaluation-create")
    page = client.get(url, {"supplier": str(acme.pk)})
    form = page.context["form"]
    assert not form.fields["unit"].disabled and 'id="id_unit_search"' in page.content.decode()
    # Choosing the contract re-renders the unit field, now showing the contract's unit.
    assert form.fields["contract"].widget.attrs["hx-target"] == "[data-field-name=unit]"
    page = client.get(url, {"supplier": str(acme.pk), "contract": str(own.pk)})
    form = page.context["form"]
    assert form.fields["unit"].disabled and form["unit"].value() == unit.pk
    # A locked unit offers no search box to filter it.
    assert 'id="id_unit_search"' not in page.content.decode()


def test_evaluation_api_takes_only_the_suppliers_of_the_evaluator_units(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    acme = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Obj", supplier=acme, unit=unit)
    elsewhere = Supplier.objects.create(legal_name="Elsewhere")
    client.force_login(manager)
    payload = {
        "unit": str(unit.pk),
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "evaluator": manager.pk,
        "quality_score": 3,
        "timeliness_score": 3,
        "support_score": 3,
        "compliance_score": 3,
        "findings": "Observed",
    }
    url = "/api/v1/management/suppliers/assessments/"

    refused = client.post(url, {**payload, "supplier": str(elsewhere.pk)}, content_type="application/json")
    assert refused.status_code == 403
    created = client.post(url, {**payload, "supplier": str(acme.pk)}, content_type="application/json")
    assert created.status_code == 201, created.content
    assert SupplierEvaluation.objects.get().supplier == acme


def test_contract_inspector_is_told_which_role_evaluating_a_supplier_takes(client, unit, user_factory):
    fiscal = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    client.force_login(fiscal)
    response = client.get(reverse("management:supplier-evaluation-create"))
    assert response.status_code == 403
    page = response.content.decode()
    assert "supplier evaluation" in page and "What to do next" in page and "Review my access" in page


def test_evaluation_form_explains_contracts_the_evaluator_cannot_read(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    acme = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Obj", supplier=acme, unit=unit)
    client.force_login(manager)
    url = reverse("management:supplier-evaluation-create")

    page = client.get(url, {"supplier": str(acme.pk)})
    assert not page.context["form"].fields["contract"].queryset.exists()
    assert "so none can be linked here." in page.text
    # The supplier picker refreshes the whole contract field, so the explanation follows the choice.
    assert 'hx-select="[data-field-name=contract]"' in page.text


def _evidence_setup(unit, evaluator):
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="77", year=2026, object="Obj", supplier=supplier, unit=unit)
    ContractPerformanceReview.objects.create(
        contract=contract,
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        prepared_by=evaluator,
        summary="Below target",
        gross_amount=Decimal("1000.00"),
        deduction_amount=Decimal("500.00"),
        state=MeasurementState.APPROVED,
    )
    for title, status in (("Guarantee", "NONCOMPLIANT"), ("Report", "COMPLIANT")):
        ContractObligation.objects.create(
            contract=contract, title=title, description="D", due_date=date(2026, 3, 1), status=status
        )
    return _evaluation(unit, evaluator, supplier)


def test_evaluator_without_contract_access_sees_the_period_evidence_but_no_contract(
    client, unit, user_factory
):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evidence_setup(unit, evaluator)
    client.force_login(evaluator)

    page = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk]))

    evidence = page.context["evidence"]
    assert evidence["contracts_visible"] is False
    assert evidence["deductions"] == Decimal("500.00")
    assert (evidence["obligations_compliant"], evidence["obligations_total"]) == (1, 2)
    assert evidence["reviews"] == []
    assert evidence["noncompliant_obligations"] == []
    assert "Guarantee" not in page.text
    assert "Deductions applied" in page.text
    assert "77/2026" not in page.text
    assert str(evaluation.supplier.contracts.get().pk) not in page.text


def test_unrelated_reader_of_an_evaluation_sees_no_period_evidence(client, unit, user_factory):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evidence_setup(unit, evaluator)
    role = AccessRole.objects.create(code="EVALUATION_READER", name="Evaluation reader")
    role.capabilities.add(*Capability.objects.filter(code="governance.supplier-evaluations.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)

    page = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk]))

    assert page.status_code == 200
    evidence = page.context["evidence"]
    assert evidence["contracts_visible"] is False
    assert (evidence["deductions"], evidence["obligations_total"], evidence["noncompliant_obligations"]) == (
        Decimal("0"),
        0,
        [],
    )
    assert "Guarantee" not in page.text


def test_evaluation_form_asks_for_the_supplier_and_period_before_showing_evidence(client, unit, user_factory):
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    page = client.get(reverse("management:supplier-evaluation-create"))
    assert "Choose the contract or the supplier, and the period, to see the measured evidence" in page.text


def test_evaluation_tasks_name_the_period_and_the_list_names_the_evaluator_of_an_overdue_plan(
    client, unit, user_factory
):
    from datetime import timedelta

    from django.utils import timezone

    from governance.services.oversight import approve_supplier_evaluation, submit_supplier_evaluation
    from governance.services.responsibilities import collect_open_responsibilities

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="7", year=2026, object="Obj", supplier=supplier, unit=unit)
    past = timezone.localdate() - timedelta(days=3)
    evaluation = _evaluation(unit, evaluator, supplier, contract=contract, action_plan="Fix", action_due=past)

    titles = [str(item["title"]) for item in collect_open_responsibilities(evaluator)["tasks"]]
    assert any("Acme · 06/2026 · 7/2026" in title for title in titles)

    submit_supplier_evaluation(evaluation, evaluator, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    client.force_login(reviewer)
    listing = client.get(reverse("management:supplier-evaluation-list")).content.decode()
    assert evaluator.username in listing and "Deadline passed" in listing


def test_past_action_deadline_warns_before_submitting_and_the_contract_lists_its_evaluations(
    client, unit, user_factory
):
    from datetime import timedelta

    from django.utils import timezone

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=evaluator, role_id=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="8", year=2026, object="Obj", supplier=supplier, unit=unit)
    past = timezone.localdate() - timedelta(days=3)
    evaluation = _evaluation(unit, evaluator, supplier, contract=contract, action_plan="Fix", action_due=past)
    client.force_login(evaluator)

    detail = client.get(
        reverse("management:supplier-evaluation-detail", args=[evaluation.pk])
    ).content.decode()
    assert "has already passed" in detail
    assert reverse("management:contract-detail", args=[contract.pk]) in detail
    assert (
        "contract-supplier-evaluations"
        in client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    )


def test_evaluation_form_shows_the_measured_evidence_before_the_scores(client, unit, user_factory):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=evaluator, role_id=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="9", year=2026, object="Obj", supplier=supplier, unit=unit)
    ContractObligation.objects.create(
        contract=contract, title="Report", description="D", due_date=date(2026, 3, 1), status="COMPLIANT"
    )
    client.force_login(evaluator)
    query = {"supplier": supplier.pk, "contract": contract.pk, "unit": unit.pk}
    url = reverse("management:supplier-evaluation-create")
    empty = client.get(url, query)
    assert empty.context.get("evidence") is None
    page = client.get(url, {**query, "period_start": "2026-01-01", "period_end": "2026-06-30"})
    assert page.context["evidence"]["obligations_total"] == 1
    html = page.content.decode()
    assert html.index("evaluation-evidence-slot") < html.index('name="quality_score"')


def test_submit_and_approve_warn_when_the_action_deadline_has_passed(client, unit, user_factory):
    from datetime import timedelta

    from django.contrib.messages import get_messages
    from django.utils import timezone

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    past = timezone.localdate() - timedelta(days=3)
    evaluation = _evaluation(unit, evaluator, supplier, action_plan="Fix", action_due=past)
    client.force_login(evaluator)
    response = client.post(
        reverse("management:supplier-evaluation-submit", args=[evaluation.pk]), {"reviewer": reviewer.pk}
    )
    assert any("has already passed" in str(msg) for msg in get_messages(response.wsgi_request))
    client.force_login(reviewer)
    response = client.post(reverse("management:supplier-evaluation-approve", args=[evaluation.pk]))
    assert any("has already passed" in str(msg) for msg in get_messages(response.wsgi_request))
    # More than ten evaluations: the contract page links the filtered list.
    RoleAssignment.objects.create(user=evaluator, role_id=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(evaluator)
    contract = Contract.objects.create(number="10", year=2026, object="Obj", supplier=supplier, unit=unit)
    for month in range(1, 12):
        _evaluation(unit, evaluator, supplier, contract=contract, period_start=date(2025, month, 1))
    page = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert f"?contract={contract.pk}" in page


def _evaluator_in(user_factory, *units):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=units[0])
    for unit in units:
        for role in (Role.GOVERNANCE_MANAGER, Role.CONTRACT_MANAGER):
            RoleAssignment.objects.get_or_create(user=evaluator, role_id=role, unit=unit)
    return evaluator


def _form_data(evaluator, **overrides):
    return {
        "evaluator": str(evaluator.pk),
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "quality_score": "3",
        "timeliness_score": "3",
        "support_score": "3",
        "compliance_score": "3",
        "findings": "Observed",
        **overrides,
    }


def test_evaluation_of_a_contract_takes_its_unit_and_supplier(client, unit, other_unit, user_factory):
    evaluator = _evaluator_in(user_factory, unit, other_unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    client.force_login(evaluator)
    url = reverse("management:supplier-evaluation-create")
    # The unit picked apart from the contract is replaced by the contract's own.
    response = client.post(
        url,
        _form_data(evaluator, supplier=str(supplier.pk), contract=str(contract.pk), unit=str(other_unit.pk)),
    )
    assert response.status_code == 302, response.context["form"].errors
    assert SupplierEvaluation.objects.get().unit == unit
    SupplierEvaluation.objects.all().delete()
    # Choosing the contract first is enough: the supplier and the unit follow.
    response = client.post(url, _form_data(evaluator, contract=str(contract.pk)))
    assert response.status_code == 302, response.context["form"].errors
    saved = SupplierEvaluation.objects.get()
    assert (saved.supplier, saved.unit) == (supplier, unit)
    # Validation derives the unit before the evaluator and uniqueness checks look at it.
    checked = SupplierEvaluation(
        supplier=supplier,
        contract=contract,
        unit=other_unit,
        evaluator=evaluator,
        period_start=date(2026, 7, 1),
        period_end=date(2026, 12, 31),
    )
    checked.clean()
    assert checked.unit == unit


def test_evaluation_refuses_a_contract_in_a_unit_the_evaluator_cannot_assess(
    client, unit, other_unit, user_factory
):
    evaluator = _evaluator_in(user_factory, unit)
    # The contract is readable there, but evaluations are not assessed in that unit.
    reader = AccessRole.objects.create(code="CONTRACT_READER", name="Contract reader")
    reader.capabilities.add(Capability.objects.get(code="contracts.records.read"))
    RoleAssignment.objects.create(user=evaluator, role=reader, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    foreign = Contract.objects.create(number="2", year=2026, object="Obj", supplier=supplier, unit=other_unit)
    client.force_login(evaluator)
    response = client.post(
        reverse("management:supplier-evaluation-create"),
        _form_data(evaluator, supplier=str(supplier.pk), contract=str(foreign.pk), unit=str(unit.pk)),
    )
    assert response.status_code == 200 and "contract" in response.context["form"].errors
    assert not SupplierEvaluation.objects.exists()


def test_evaluation_form_shows_the_evidence_for_a_contract_chosen_before_the_supplier(
    client, unit, user_factory
):
    evaluator = _evaluator_in(user_factory, unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="9", year=2026, object="Obj", supplier=supplier, unit=unit)
    ContractObligation.objects.create(
        contract=contract, title="Report", description="D", due_date=date(2026, 3, 1), status="COMPLIANT"
    )
    client.force_login(evaluator)
    page = client.get(
        reverse("management:supplier-evaluation-create"),
        {"contract": contract.pk, "period_start": "2026-01-01", "period_end": "2026-06-30"},
    )
    assert page.context["evidence"]["obligations_total"] == 1


API = "/api/v1/management/suppliers/assessments/"


def _api_payload(evaluator, supplier, contract, unit, **overrides):
    return {
        "supplier": str(supplier.pk),
        "contract": str(contract.pk),
        "unit": str(unit.pk),
        "evaluator": evaluator.pk,
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "quality_score": 3,
        "timeliness_score": 3,
        "support_score": 3,
        "compliance_score": 3,
        "findings": "Observed",
        **overrides,
    }


def _contracts_in(unit, other_unit):
    supplier = Supplier.objects.create(legal_name="Acme")
    mine = Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    theirs = Contract.objects.create(number="2", year=2026, object="Obj", supplier=supplier, unit=other_unit)
    return supplier, mine, theirs


def _contract_reader(user, unit):
    role = AccessRole.objects.create(code="CONTRACT_READER", name="Contract reader")
    role.capabilities.add(Capability.objects.get(code="contracts.records.read"))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)


def test_api_evaluation_of_a_contract_is_stored_and_scoped_in_the_contracts_unit(
    client, unit, other_unit, user_factory
):
    evaluator = _evaluator_in(user_factory, unit, other_unit)
    supplier, _mine, theirs = _contracts_in(unit, other_unit)
    client.force_login(evaluator)
    created = client.post(
        API, _api_payload(evaluator, supplier, theirs, unit), content_type="application/json"
    )
    # Create rights in both units: the unit sent with the contract is replaced by the contract's.
    assert created.status_code == 201, created.content
    assert SupplierEvaluation.objects.get().unit == other_unit
    # The same period again is a validation error on the contract's unit, not a database error.
    again = client.post(API, _api_payload(evaluator, supplier, theirs, unit), content_type="application/json")
    assert again.status_code == 400, again.content


def test_api_evaluation_of_a_contract_needs_write_rights_in_the_contracts_unit(
    client, unit, other_unit, user_factory
):
    evaluator = _evaluator_in(user_factory, unit)
    _contract_reader(evaluator, other_unit)
    supplier, mine, theirs = _contracts_in(unit, other_unit)
    client.force_login(evaluator)
    # Rights in the unit sent, only read access to the contract in another unit.
    refused = client.post(
        API, _api_payload(evaluator, supplier, theirs, unit), content_type="application/json"
    )
    assert refused.status_code == 403, refused.content
    assert not SupplierEvaluation.objects.exists()
    # Moving a draft onto that contract is refused the same way and leaves it where it was.
    created = client.post(API, _api_payload(evaluator, supplier, mine, unit), content_type="application/json")
    assert created.status_code == 201, created.content
    draft = SupplierEvaluation.objects.get()
    moved = client.patch(f"{API}{draft.pk}/", {"contract": str(theirs.pk)}, content_type="application/json")
    assert moved.status_code == 403, moved.content
    draft.refresh_from_db()
    assert (draft.contract, draft.unit) == (mine, unit)


def _legacy_mismatch(unit, other_unit, evaluator):
    """An evaluation recorded before the unit followed the contract: its unit is not the contract's."""
    from datetime import timedelta

    from django.utils import timezone

    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(
        number="5", year=2026, object="Obj", supplier=supplier, unit=other_unit
    )
    return _evaluation(
        unit,
        evaluator,
        supplier,
        contract=contract,
        action_plan="Fix",
        action_due=timezone.localdate() + timedelta(days=10),
    )


def test_evaluation_with_a_stored_unit_other_than_its_contracts_keeps_going_through_its_workflow(
    unit, other_unit, user_factory
):
    from governance.services.oversight import (
        approve_supplier_evaluation,
        complete_supplier_action,
        submit_supplier_evaluation,
    )

    # Both people work in the stored unit only; the contract's unit would refuse them.
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _legacy_mismatch(unit, other_unit, evaluator)
    evaluation.full_clean()
    assert evaluation.unit == unit  # a stored evaluation keeps the unit it was recorded with
    submit_supplier_evaluation(evaluation, evaluator, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    completed = complete_supplier_action(
        evaluation,
        reviewer,
        responsible=reviewer,
        notes="Done.",
        evidence_url="https://evidence.example.gov.br/1",
    )
    assert completed.action_completed_at is not None
    completed.refresh_from_db()
    assert completed.unit == unit


def test_moving_a_stored_evaluation_to_another_contract_derives_the_new_unit(unit, other_unit, user_factory):
    evaluator = _evaluator_in(user_factory, unit, other_unit)
    evaluation = _legacy_mismatch(unit, other_unit, evaluator)
    own = Contract.objects.create(
        number="6", year=2026, object="Obj", supplier=evaluation.supplier, unit=other_unit
    )
    other = Contract.objects.create(
        number="7", year=2026, object="Obj", supplier=evaluation.supplier, unit=unit
    )
    evaluation.contract = other
    evaluation.unit = other_unit
    evaluation.clean()
    assert evaluation.unit == unit
    assert own.unit == other_unit


def test_evaluation_page_discards_a_draft_and_hands_it_to_another_evaluator(client, unit, user_factory):
    from core.models import Notification

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    successor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    evaluation = _evaluation(unit, evaluator, supplier)
    detail = reverse("management:supplier-evaluation-detail", args=[evaluation.pk])

    client.force_login(evaluator)
    page = client.get(detail)
    assert successor in page.context["evaluator_choices"]
    assert reverse("management:supplier-evaluation-delete", args=[evaluation.pk]) in page.content.decode()
    url = reverse("management:supplier-evaluation-evaluator", args=[evaluation.pk])
    assert client.post(url, {"evaluator": successor.pk, "reason": ""}).status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.evaluator == evaluator
    client.post(url, {"evaluator": successor.pk, "reason": "Evaluator on leave."})
    evaluation.refresh_from_db()
    assert evaluation.evaluator == successor
    assert Notification.objects.filter(recipient=successor, message="Evaluator on leave.").exists()

    # Only the assigned evaluator discards the draft.
    delete = reverse("management:supplier-evaluation-delete", args=[evaluation.pk])
    assert not client.get(detail).context["can_discard"]
    client.post(delete)
    assert SupplierEvaluation.objects.filter(pk=evaluation.pk).exists()
    client.force_login(successor)
    assert client.post(delete).url.startswith(reverse("management:supplier-evaluation-list"))
    assert not SupplierEvaluation.objects.filter(pk=evaluation.pk).exists()


def test_editing_a_draft_without_contract_read_keeps_its_contract(client, unit, user_factory):
    evaluator = user_factory(
        role=Role.GOVERNANCE_MANAGER, unit=unit
    )  # manages evaluations, reads no contracts
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    evaluation = _evaluation(unit, evaluator, supplier, contract=contract)
    client.force_login(evaluator)
    url = reverse("management:supplier-evaluation-edit", args=[evaluation.pk])

    form = client.get(url).context["form"]
    assert form.fields["contract"].disabled and form["contract"].value() == contract.pk
    assert form.fields["contract"].help_text == (
        "You cannot read this contract, so it stays linked and cannot be changed here."
    )
    # The browser sends no value for a disabled field.
    data = {
        "supplier": str(supplier.pk),
        "unit": str(unit.pk),
        "evaluator": str(evaluator.pk),
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "quality_score": 4,
        "timeliness_score": 3,
        "support_score": 3,
        "compliance_score": 3,
        "findings": "Observed (scores corrected)",
        "action_plan": "",
        "action_due": "",
    }
    response = client.post(url, data)

    assert response.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.contract_id == contract.pk and evaluation.quality_score == 4


def _submitted_meanwhile(unit, user_factory):
    """A draft whose evaluator, in another tab, submits it while this request waits for the lock."""
    from governance.services.oversight import submit_supplier_evaluation

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    evaluation = _evaluation(unit, evaluator, supplier)

    def submit():
        submit_supplier_evaluation(SupplierEvaluation.objects.get(pk=evaluation.pk), evaluator, reviewer)

    return evaluator, evaluation, submit


def test_an_edit_does_not_revert_a_submit_committed_while_it_waited(client, unit, user_factory):
    from django.contrib.messages import get_messages

    from tests.support.client import refused_post
    from tests.support.lock_order import commits_while_waiting_for_the_graph

    evaluator, evaluation, submit = _submitted_meanwhile(unit, user_factory)
    client.force_login(evaluator)
    data = {
        "supplier": str(evaluation.supplier_id),
        "unit": str(unit.pk),
        "evaluator": str(evaluator.pk),
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "quality_score": 4,
        "timeliness_score": 3,
        "support_score": 3,
        "compliance_score": 3,
        "findings": "Edited while the other tab submitted",
    }
    url = reverse("management:supplier-evaluation-edit", args=[evaluation.pk])
    with commits_while_waiting_for_the_graph(submit, "governance.management_views.supplier_evaluations"):
        response = client.post(url, data)
    # The refusal also rolls back the submit it simulated: its transaction stands for the other tab.
    assert refused_post(response), response
    assert "Only editable evaluations can be changed." in [
        str(message) for message in get_messages(response.wsgi_request)
    ]


def test_an_api_edit_does_not_revert_a_submit_committed_while_it_waited(client, unit, user_factory):
    from tests.support.lock_order import commits_while_waiting_for_the_graph

    evaluator, evaluation, submit = _submitted_meanwhile(unit, user_factory)
    client.force_login(evaluator)
    with commits_while_waiting_for_the_graph(submit, "governance.api"):
        response = client.patch(
            f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
            {"findings": "Edited while the other tab submitted"},
            content_type="application/json",
        )
    assert response.status_code == 403, response.content
    assert "Only editable evaluations can be changed." in response.content.decode()


def test_aggregates_without_contract_access_stay_in_the_evaluation_unit_subtree(
    client, unit, other_unit, user_factory
):
    from core.models import OrganizationUnit

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)  # no contract access
    supplier = Supplier.objects.create(legal_name="Acme")
    subunit = OrganizationUnit.objects.create(code="SUB", name="Subunit", parent=unit)
    for number, owner in (("A1", unit), ("S1", subunit), ("B1", other_unit)):
        contract = Contract.objects.create(
            number=number, year=2026, object="Obj", supplier=supplier, unit=owner
        )
        ContractObligation.objects.create(
            contract=contract,
            title=f"Guarantee of {owner.code}",
            description="D",
            due_date=date(2026, 3, 1),
            status="NONCOMPLIANT",
        )
    ContractPerformanceReview.objects.create(
        contract=contract,  # the other unit's
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        prepared_by=evaluator,
        summary="Below target",
        gross_amount=Decimal("1000.00"),
        deduction_amount=Decimal("500.00"),
        state=MeasurementState.APPROVED,
    )
    evaluation = _evaluation(unit, evaluator, supplier)
    client.force_login(evaluator)
    evidence = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk])).context[
        "evidence"
    ]
    assert evidence["aggregates_only"] is True
    assert evidence["deductions"] == 0
    assert evidence["obligations_total"] == 2
    assert evidence["obligations_compliant"] == 0
    assert evidence["noncompliant_obligations"] == []


def test_approval_does_not_recheck_that_the_evaluator_is_active(unit, user_factory):
    from governance.services.oversight import approve_supplier_evaluation, submit_supplier_evaluation

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evaluation(unit, evaluator, Supplier.objects.create(legal_name="Acme"))
    submit_supplier_evaluation(evaluation, evaluator, reviewer)
    evaluator.is_active = False
    evaluator.save()

    approved = approve_supplier_evaluation(evaluation, reviewer)

    assert approved.state == "APPROVED"
    # A change of evaluator is still checked.
    draft = _evaluation(unit, evaluator, Supplier.objects.create(legal_name="Other"))
    with pytest.raises(ValidationError, match="not active"):
        draft.full_clean()


def test_an_action_plan_needs_its_deadline(client, unit, user_factory):
    evaluator = _evaluator_in(user_factory, unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    client.force_login(evaluator)
    url = reverse("management:supplier-evaluation-create")
    data = _form_data(evaluator, supplier=str(supplier.pk), unit=str(unit.pk), action_plan="Fix the flow")

    response = client.post(url, data)
    assert response.status_code == 200
    assert "action_due" in response.context["form"].errors
    assert not SupplierEvaluation.objects.exists()

    assert client.post(url, {**data, "action_due": "2026-12-01"}).status_code == 302


def test_whitespace_is_not_an_action_plan_and_a_deadline_needs_a_plan(client, unit, user_factory):
    evaluator = _evaluator_in(user_factory, unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    client.force_login(evaluator)
    url = reverse("management:supplier-evaluation-create")
    base = _form_data(evaluator, supplier=str(supplier.pk), unit=str(unit.pk))

    # A deadline with only a recommendation in the findings is not a corrective action plan.
    response = client.post(url, {**base, "action_plan": "", "action_due": "2026-12-01"})
    assert response.status_code == 200
    assert "action_due" in response.context["form"].errors
    assert not SupplierEvaluation.objects.exists()

    # Whitespace typed as a plan does not trigger the deadline either, and is not stored.
    response = client.post(url, {**base, "action_plan": "   "})
    assert response.status_code == 302
    assert SupplierEvaluation.objects.get().action_plan == ""


def test_saving_a_returned_evaluation_does_not_claim_it_is_a_draft(client, unit, user_factory):
    from django.contrib.messages import get_messages

    evaluator = _evaluator_in(user_factory, unit)
    evaluation = _evaluation(unit, evaluator, Supplier.objects.create(legal_name="Acme"), state="RETURNED")
    client.force_login(evaluator)

    response = client.post(
        reverse("management:supplier-evaluation-edit", args=[evaluation.pk]),
        _form_data(evaluator, supplier=str(evaluation.supplier_id), unit=str(unit.pk)),
    )

    assert response.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.state == "RETURNED"
    messages_shown = [str(item) for item in get_messages(response.wsgi_request)]
    assert messages_shown and not any("draft" in item for item in messages_shown)


def test_score_help_is_on_the_scores_not_on_the_period_end(client, unit, user_factory):
    evaluator = _evaluator_in(user_factory, unit)
    client.force_login(evaluator)
    form = client.get(reverse("management:supplier-evaluation-create")).context["form"]
    assert "revise the scores" not in str(form.fields["period_end"].help_text)
    assert "revise the scores" in str(form.fields["quality_score"].help_text)


def test_supplier_page_header_shows_a_finished_sanction_as_over(client, user_factory):
    over = Supplier.objects.create(
        legal_name="Over",
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Reason",
        sanction_reference="PROC-1",
    )
    Supplier.objects.filter(pk=over.pk).update(blocked_until=timezone.localdate() - timedelta(days=1))
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))

    header = (
        client.get(reverse("management:supplier-detail", args=[over.pk]))
        .content.decode()
        .split("detail-header-meta")[1]
        .split("</div>")[0]
    )
    assert "Sanction period over" in header and ">Blocked<" not in header


def test_a_stored_approved_plan_without_deadline_can_still_be_completed(unit, user_factory):
    from governance.services.oversight import complete_supplier_action

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evaluation(
        unit,
        evaluator,
        Supplier.objects.create(legal_name="Acme"),
        action_plan="Fix",
        state="APPROVED",
        approved_by=reviewer,
        approved_at=timezone.now(),
    )

    done = complete_supplier_action(
        evaluation, reviewer, responsible=reviewer, notes="Done", evidence_url="https://example.org/e"
    )

    assert done.action_completed_at


def test_an_approved_evaluation_keeps_its_content_and_a_completed_plan_is_written_once(
    client, unit, user_factory
):
    from governance.services.oversight import complete_supplier_action

    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evaluation(
        unit,
        evaluator,
        Supplier.objects.create(legal_name="Acme"),
        action_plan="Fix",
        action_due=timezone.localdate(),
        state="APPROVED",
        approved_by=reviewer,
        approved_at=timezone.now(),
    )

    evaluation.findings = "changed"
    with pytest.raises(ValidationError, match="content of approved evaluations"):
        evaluation.save()
    evaluation.refresh_from_db()
    with pytest.raises(ValidationError, match="cannot be deleted"):
        evaluation.delete()

    done = complete_supplier_action(
        evaluation, reviewer, responsible=reviewer, notes="Done", evidence_url="https://example.org/e1"
    )
    with pytest.raises(ValidationError):
        complete_supplier_action(
            done, reviewer, responsible=reviewer, notes="Again", evidence_url="https://example.org/e2"
        )
    done.refresh_from_db()
    done.action_completion_notes = "rewritten"
    with pytest.raises(ValidationError, match="conclusion of the action plan"):
        done.save()

    client.force_login(evaluator)
    patched = client.patch(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {"findings": "api"},
        content_type="application/json",
    )
    assert patched.status_code == 403
    evaluation.refresh_from_db()
    assert evaluation.findings == "Observed" and evaluation.action_completion_notes == "Done"


@pytest.mark.parametrize("value", ["abc", "1.5"])
def test_evaluator_reassignment_with_a_malformed_id_is_a_form_error(client, unit, user_factory, value):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _evaluation(unit, evaluator, Supplier.objects.create(legal_name="Acme"))
    client.force_login(evaluator)
    url = reverse("management:supplier-evaluation-evaluator", args=[evaluation.pk])
    assert client.post(url, {"evaluator": value, "reason": "On leave."}).status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.evaluator == evaluator


def test_draft_evidence_ignores_a_unit_the_evaluator_cannot_pick(client, unit, other_unit, user_factory):
    """G13: ?unit= of another unit previewed that unit's contract deductions and obligations."""
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    preparer = user_factory(role=Role.CONTRACT_INSPECTOR, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    Contract.objects.create(number="1", year=2026, object="Own", supplier=supplier, unit=unit)
    foreign = Contract.objects.create(
        number="2", year=2026, object="Foreign", supplier=supplier, unit=other_unit
    )
    ContractObligation.objects.create(
        contract=foreign,
        title="Secret foreign duty",
        description="D",
        due_date=date(2026, 3, 1),
        status="NONCOMPLIANT",
    )
    ContractPerformanceReview.objects.create(
        contract=foreign,
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
        prepared_by=preparer,
        summary="x",
        gross_amount=Decimal("1000.00"),
        deduction_amount=Decimal("777.00"),
        state=MeasurementState.APPROVED,
    )
    client.force_login(evaluator)
    query = {"supplier": str(supplier.pk), "period_start": "2026-01-01", "period_end": "2026-06-30"}
    url = reverse("management:supplier-evaluation-create")
    page = client.get(url, {**query, "unit": str(other_unit.pk)})
    assert page.status_code == 200
    assert "evidence" not in page.context and "Secret foreign duty" not in page.text
    assert "evidence" in client.get(url, {**query, "unit": str(unit.pk)}).context
