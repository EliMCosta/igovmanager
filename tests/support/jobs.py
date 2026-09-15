from __future__ import annotations

from core.models import (
    AccessRole,
    Capability,
    RoleAssignment,
)


def grant_job_operation(user) -> None:
    role = AccessRole.objects.create(code=f"JOB_OPERATOR_{user.pk}", name="Operador da fila")
    role.capabilities.add(
        Capability.objects.get(pk="operation.jobs.read"),
        Capability.objects.get(pk="operation.jobs.execute"),
    )
    RoleAssignment.objects.create(user=user, role=role, unit=None)
