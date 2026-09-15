from __future__ import annotations

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from tests.support.planning_helpers import plan_execution as plan_execution


def grant_work_management(user, *, unit=None) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="TEST_WORK_MANAGER",
        defaults={"name": "Gestor de projetos e tarefas para testes"},
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=unit)
