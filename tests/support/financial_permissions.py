"""Explicit financial operators for existing ledger calculation/scope scenarios."""

from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import FinancialEntry

FINANCIAL_API = "/api/v1/portfolio/contracts/financial-entries/"


def financial_data(contract, kind="COMMITMENT", **kwargs):
    return dict(
        contract=str(contract.pk),
        entry_type=kind,
        reference="TEST-" + kind,
        amount="10",
        fiscal_year=timezone.localdate().year,
        occurred_on=timezone.localdate().isoformat(),
        budget_exception_reason="Isolated test: no appropriated budget; authorization TEST-1.",
        **kwargs,
    )


def financial_entry(contract, kind="COMMITMENT"):
    values = financial_data(contract, kind)
    values["contract"] = contract
    values["reference"] = "SEED-" + kind
    return FinancialEntry.objects.create(**values)


def grant_financial_operator(user, unit):
    role, _ = AccessRole.objects.get_or_create(
        code="TEST_FINANCIAL_OPERATOR", defaults={"name": "Financial test operator"}
    )
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                f"governance.{resource}.{action}"
                for resource in ("financial-execution", "payments")
                for action in ("read", "create", "update")
            ]
        )
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=unit)
