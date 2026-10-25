"""Explicit financial operators for existing ledger calculation/scope scenarios."""

from core.models import AccessRole, Capability, RoleAssignment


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
