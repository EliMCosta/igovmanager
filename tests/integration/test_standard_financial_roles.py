"""Usable financial defaults with opt-in access and a small segregation matrix."""

import importlib

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.urls import reverse
from django.utils.translation import override

from core.access_control import PROTECTED_ROLE_DEFINITIONS, granular_codes_for_capability
from core.models import AccessRole, Role, RoleAssignment, SegregationRule
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.financial_permissions import FINANCIAL_API as API
from tests.support.financial_permissions import financial_data as data
from tests.support.financial_permissions import financial_entry as entry

contract_case = _contract_case
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("code", [Role.FINANCIAL_EXECUTOR, Role.PAYMENT_OFFICER])
def test_standard_financial_role_matches_runtime_defaults(code):
    role = AccessRole.objects.get(pk=code)
    expected = {
        c for legacy in PROTECTED_ROLE_DEFINITIONS[code][2] for c in granular_codes_for_capability(legacy)
    }
    assert role.active and role.protected
    assert set(role.capabilities.values_list("code", flat=True)) == expected
    assert len(expected) == 6
    assert not RoleAssignment.objects.filter(role=role).exists()


@pytest.mark.parametrize("other", [Role.FINANCIAL_EXECUTOR, Role.CONTRACT_INSPECTOR])
@pytest.mark.parametrize("reverse_order", [False, True])
def test_payment_incompatible_assignments_across_units(user_factory, unit, other_unit, other, reverse_order):
    roles = [other, Role.PAYMENT_OFFICER]
    if reverse_order:
        roles.reverse()
    user = user_factory(role=roles[0], unit=unit)
    with pytest.raises(ValidationError, match="incompatible"):
        RoleAssignment.objects.create(user=user, role_id=roles[1], unit=other_unit)
    assert RoleAssignment.objects.filter(user=user).count() == 1


def test_budget_and_execution_can_be_combined(user_factory, unit):
    user = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=user, role_id=Role.FINANCIAL_EXECUTOR, unit=unit)
    assert RoleAssignment.objects.filter(user=user).count() == 2


@pytest.mark.parametrize(
    "role,allowed,denied",
    [(Role.FINANCIAL_EXECUTOR, "COMMITMENT", "PAYMENT"), (Role.PAYMENT_OFFICER, "PAYMENT", "COMMITMENT")],
)
def test_standard_roles_can_record_only_their_financial_types(
    client, user_factory, contract_case, role, allowed, denied
):
    _, _, contract = contract_case
    if allowed == "PAYMENT":
        entry(contract)
        entry(contract, "SETTLEMENT")
    client.force_login(user_factory(role=role, unit=contract.unit))
    response = client.get(reverse("management:financial-create", args=[contract.pk]))
    assert response.status_code == 200
    choices = dict(response.context["form"].fields["entry_type"].choices)
    assert allowed in choices and denied not in choices
    assert client.post(API, data(contract, denied), content_type="application/json").status_code == 403
    response = client.post(API, data(contract, allowed), content_type="application/json")
    assert response.status_code == 201, response.content


@pytest.mark.parametrize("role", [Role.FINANCIAL_EXECUTOR, Role.PAYMENT_OFFICER])
def test_standard_financial_roles_are_unit_scoped(client, user_factory, contract_case, other_unit, role):
    _, _, contract = contract_case
    client.force_login(user_factory(role=role, unit=other_unit))
    assert client.get(reverse("management:financial-create", args=[contract.pk])).status_code == 403


@pytest.mark.locale("pt-br")
def test_budget_name_and_financial_translations(client, user_factory):
    with override("pt-br"):
        assert AccessRole.objects.get(pk=Role.BUDGET_MANAGER).display_name == "Gestor de orçamento"
        assert AccessRole.objects.get(pk=Role.FINANCIAL_EXECUTOR).display_name == "Executor financeiro"
        assert AccessRole.objects.get(pk=Role.PAYMENT_OFFICER).display_name == "Responsável por pagamentos"
        client.force_login(user_factory(role=Role.ADMIN))
        response = client.get(reverse("management:access-role-detail", args=[Role.PAYMENT_OFFICER]))
        assert response.status_code == 200
        assert "Pagamentos" in response.content.decode()
        assert "Payments —" not in response.content.decode()


def test_additive_seed_preserves_customizations_and_disabled_rule(user_factory, unit):
    seed = importlib.import_module("core.migrations.0005_standard_financial_roles").seed
    role = AccessRole.objects.get(pk=Role.FINANCIAL_EXECUTOR)
    role.name = "Institutional execution team"
    role.save()
    role.capabilities.remove("contracts.inspection.read")
    user_factory(role=role.code, unit=unit)
    rule = SegregationRule.objects.get(role_a_id=Role.FINANCIAL_EXECUTOR, role_b_id=Role.PAYMENT_OFFICER)
    rule.active = False
    rule.save()

    class Editor:
        connection = None

    editor = Editor()
    editor.connection = connection
    before = RoleAssignment.objects.count()
    seed(apps, editor)
    seed(apps, editor)
    role.refresh_from_db()
    rule.refresh_from_db()
    assert role.name == "Institutional execution team"
    assert not role.capabilities.filter(pk="contracts.inspection.read").exists()
    assert not rule.active
    assert RoleAssignment.objects.count() == before


def test_seed_rejects_reserved_custom_role_collision():
    seed = importlib.import_module("core.migrations.0005_standard_financial_roles").seed
    AccessRole.objects.filter(pk=Role.FINANCIAL_EXECUTOR).update(protected=False)

    class Editor:
        connection = None

    editor = Editor()
    editor.connection = connection
    with pytest.raises(RuntimeError, match="code collision"), transaction.atomic():
        seed(apps, editor)
