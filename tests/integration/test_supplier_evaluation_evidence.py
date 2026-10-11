from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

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
    url = "/api/v1/management/supplier-evaluations/"

    refused = client.post(url, {**payload, "supplier": str(elsewhere.pk)}, content_type="application/json")
    assert refused.status_code == 403
    created = client.post(url, {**payload, "supplier": str(acme.pk)}, content_type="application/json")
    assert created.status_code == 201, created.content
    assert SupplierEvaluation.objects.get().supplier == acme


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
    assert "Guarantee" in page.text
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
    assert "Choose the supplier and the period to see the measured evidence" in page.text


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
