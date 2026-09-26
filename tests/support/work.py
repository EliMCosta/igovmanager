from __future__ import annotations

from contextlib import contextmanager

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


@contextmanager
def deferred_responsibility_sync(*users):
    """Seed many source records, then reconcile their users' tasks once.

    Each responsibility-source save reconciles every related user's open items,
    so seeding N records costs O(N^2). Only use this where intermediate task
    history is irrelevant.
    """
    from django.db.models.signals import post_save

    from tests.support import planning_helpers
    from work.reconciliation import reconcile_responsibilities
    from work.signals import synchronize_source_responsibilities

    post_save.disconnect(synchronize_source_responsibilities)
    planning_helpers.sync_deferred = True
    try:
        yield
    finally:
        planning_helpers.sync_deferred = False
        post_save.connect(synchronize_source_responsibilities)
    reconcile_responsibilities({user.pk for user in users})
