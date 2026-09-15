from uuid import uuid4

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import (
    Product,
)


def grant(user, unit, *resources):
    role = AccessRole.objects.create(code=f"PORT-{uuid4().hex[:20]}", name="Gestão de portfólio")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                f"{resource}.{action}"
                for resource in resources
                for action in ("read", "create", "update", "delete")
            ]
        )
    )
    RoleAssignment.objects.create(user=user, role=role, unit=unit)


def product(unit, owner, **kwargs):
    return Product.objects.create(
        name="Gestão de pessoas",
        description="Sistema institucional",
        purpose="Apoiar servidores",
        expected_results="Reduzir o tempo de atendimento",
        owner=owner,
        unit=unit,
        **kwargs,
    )
