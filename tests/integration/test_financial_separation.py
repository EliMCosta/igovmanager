"""Financial type, unit and budget controls at the web, API, import and model boundaries."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.models import BudgetAppropriation, FinancialEntry
from governance.services.finance_imports import import_entries
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.financial_permissions import FINANCIAL_API as API
from tests.support.financial_permissions import financial_data as data
from tests.support.financial_permissions import financial_entry as entry

contract_case = _contract_case
pytestmark = pytest.mark.django_db


def actor(user_factory, unit, resource):
    role = AccessRole.objects.create(code="TEST_" + resource.split(".")[-1], name=resource)
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                resource + ".read",
                resource + ".create",
                resource + ".update",
                "contracts.records.read",
                "contracts.inspection.read",
                "governance.budget.read",
            ]
        )
    )
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


@pytest.mark.parametrize("role", [Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR, Role.BUDGET_MANAGER])
def test_old_roles_do_not_write_finance(client, user_factory, contract_case, role):
    _, _, c = contract_case
    u = user_factory(role=role, unit=c.unit)
    client.force_login(u)
    assert client.get(reverse("management:financial-create", args=[c.pk])).status_code == 403
    assert client.post(API, data(c), content_type="application/json").status_code == 403


def test_finance_import_follows_ledger_write_access(client, user_factory, contract_case):
    _, _, c = contract_case
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=c.unit))
    import_url = reverse("management:finance-import")
    assert import_url not in client.get(reverse("management:finance-entry-list")).content.decode()
    assert client.get(import_url).status_code == 403
    for resource in ("governance.financial-execution", "governance.payments"):
        client.force_login(actor(user_factory, c.unit, resource))
        assert import_url in client.get(reverse("management:finance-entry-list")).content.decode()
        assert client.get(import_url).status_code == 200


def test_executor_cannot_pay_or_reverse_payment(client, user_factory, contract_case):
    _, _, c = contract_case
    for kind in ["COMMITMENT", "SETTLEMENT", "PAYMENT"]:
        obj = entry(c, kind)
    client.force_login(actor(user_factory, c.unit, "governance.financial-execution"))
    assert client.post(API, data(c, "PAYMENT"), content_type="application/json").status_code == 403
    payload = data(c, "REVERSAL", reversal_of=str(obj.pk))
    assert client.post(API, payload, content_type="application/json").status_code == 403
    assert (
        client.patch(
            API + str(obj.pk) + "/", {"notes": "bypass"}, content_type="application/json"
        ).status_code
        == 403
    )
    assert client.get(reverse("management:financial-edit", args=[c.pk, obj.pk])).status_code == 403
    response = client.get(reverse("management:financial-create", args=[c.pk]))
    assert response.status_code == 200
    assert "PAYMENT" not in dict(response.context["form"].fields["entry_type"].choices)


def test_payer_cannot_commit_but_can_pay_and_reverse(client, user_factory, contract_case):
    _, _, c = contract_case
    entry(c)
    entry(c, "SETTLEMENT")
    client.force_login(actor(user_factory, c.unit, "governance.payments"))
    assert client.post(API, data(c), content_type="application/json").status_code == 403
    response = client.post(API, data(c, "PAYMENT"), content_type="application/json")
    assert response.status_code == 201, response.content
    paid = FinancialEntry.objects.get(pk=response.json()["id"])
    response = client.post(
        API, data(c, "REVERSAL", reversal_of=str(paid.pk)), content_type="application/json"
    )
    assert response.status_code == 201, response.content


def test_budget_exception_required_and_immutable(contract_case):
    _, _, c = contract_case
    values = data(c)
    values["contract"] = c
    values["budget_exception_reason"] = "  "
    with pytest.raises(ValidationError, match="justify"):
        FinancialEntry.objects.create(**values)
    values["budget_exception_reason"] = "Authorized exception TEST"
    obj = FinancialEntry.objects.create(**values)
    obj.budget_exception_reason = "Rewritten history"
    with pytest.raises(ValidationError, match="recorded|Recorded|changed"):
        obj.save()


def test_linked_entry_needs_no_exception(client, user_factory, contract_case):
    _, _, c = contract_case
    a = BudgetAppropriation.objects.create(
        unit=c.unit, code="A", name="Budget", fiscal_year=timezone.localdate().year, initial_amount=100
    )
    client.force_login(actor(user_factory, c.unit, "governance.financial-execution"))
    payload = data(c, appropriation=str(a.pk))
    payload["budget_exception_reason"] = ""
    response = client.post(API, payload, content_type="application/json")
    assert response.status_code == 201, response.content
    assert FinancialEntry.objects.get(pk=response.json()["id"]).appropriation_id == a.pk


def test_unlinked_form_and_api_rejected(client, user_factory, contract_case):
    _, _, c = contract_case
    client.force_login(actor(user_factory, c.unit, "governance.financial-execution"))
    payload = data(c)
    payload["budget_exception_reason"] = " "
    response = client.post(API, payload, content_type="application/json")
    assert response.status_code == 400, response.content
    response = client.post(reverse("management:financial-create", args=[c.pk]), payload)
    assert response.status_code == 200
    assert "budget_exception_reason" in response.context["form"].errors
    assert not FinancialEntry.objects.filter(contract=c).exists()


def test_wrong_unit_cannot_write(client, user_factory, contract_case, other_unit):
    _, _, c = contract_case
    client.force_login(actor(user_factory, other_unit, "governance.payments"))
    assert client.post(API, data(c, "PAYMENT"), content_type="application/json").status_code in (400, 403)
    assert client.get(reverse("management:financial-create", args=[c.pk])).status_code == 403


def test_import_does_not_bypass_payment_permission(user_factory, contract_case):
    _, _, c = contract_case
    entry(c)
    entry(c, "SETTLEMENT")
    user = actor(user_factory, c.unit, "governance.financial-execution")
    csv = f"entry_type,reference,occurred_on,amount,contract,budget_exception_reason\nPAYMENT,IMP,{timezone.localdate()},10,{c.number}/{c.year},Authorized test\n"
    result = import_entries(user, csv.encode(), commit=True)
    assert result[0]["error"]
    assert not FinancialEntry.objects.filter(reference="IMP").exists()


@pytest.mark.parametrize(
    "resource,kind,expected",
    [
        ("governance.financial-execution", "COMMITMENT", 201),
        ("governance.financial-execution", "PAYMENT", 403),
        ("governance.payments", "COMMITMENT", 403),
        ("governance.payments", "PAYMENT", 201),
    ],
)
def test_direct_entry_type_permissions(client, user_factory, contract_case, resource, kind, expected):
    _, supplier, c = contract_case
    a = BudgetAppropriation.objects.create(
        unit=c.unit, code="DIRECT", name="Budget", fiscal_year=timezone.localdate().year, initial_amount=100
    )
    for t in ["COMMITMENT", "SETTLEMENT"]:
        FinancialEntry.objects.create(
            supplier=supplier,
            appropriation=a,
            description="Test direct expense",
            entry_type=t,
            reference="DIRECT-" + t,
            amount=20,
            fiscal_year=timezone.localdate().year,
            occurred_on=timezone.localdate(),
        )
    client.force_login(actor(user_factory, c.unit, resource))
    payload = data(c, kind)
    payload.pop("contract")
    payload.update(supplier=str(supplier.pk), appropriation=str(a.pk), description="Test expense")
    response = client.post("/api/v1/management/finance/entries/", payload, content_type="application/json")
    assert response.status_code == expected, response.content


def test_existing_unlinked_history_remains_editable(contract_case):
    _, _, c = contract_case
    values = data(c)
    values.update(contract=c, budget_exception_reason="")
    # Legacy rows have an empty new column; bulk insertion models the historical row.
    obj = FinancialEntry(**values)
    FinancialEntry.objects.bulk_create([obj])
    obj.notes = "Historical reference clarified"
    obj.save()
    assert obj.budget_exception_reason == ""


def test_django_admin_uses_financial_type_permissions(client, user_factory, contract_case):
    _, _, c = contract_case
    fiscal = user_factory(role=Role.CONTRACT_INSPECTOR, unit=c.unit)
    fiscal.is_staff = True
    fiscal.save(update_fields=["is_staff"])
    client.force_login(fiscal)
    url = reverse("admin:governance_financialentry_add")
    assert client.get(url).status_code == 403
    entry(c)
    entry(c, "SETTLEMENT")
    executor = actor(user_factory, c.unit, "governance.financial-execution")
    executor.is_staff = True
    executor.save(update_fields=["is_staff"])
    client.force_login(executor)
    assert client.get(url).status_code == 200
    payload = data(c, "PAYMENT")
    payload.update(description="", notes="", process_reference="")
    assert client.post(url, payload).status_code == 403
    assert not FinancialEntry.objects.filter(entry_type="PAYMENT").exists()
