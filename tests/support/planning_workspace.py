import pytest
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content


def _grant_work_management(user) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="PLANNING_WORK_MANAGER_TEST",
        defaults={"name": "Gestor de execução do planejamento"},
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=None)


@pytest.fixture
def planning_case(unit, user_factory):
    from governance.models import PlanningTemplate, RiskPolicy

    PlanningTemplate.objects.get_or_create(
        code="SISP", defaults={"name": "SISP — PETI/PDTI", "is_default": True}
    )
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    RiskPolicy.objects.get_or_create(
        version=1,
        defaults={"state": "APPROVED", "approved_by": approver, "approved_at": timezone.now()},
    )
    _grant_work_management(manager)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    approver.set_unusable_password()
    approver.save(update_fields=["password"])
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, budget, risk = _tactical_content(revision, objective, indicator, need, manager)
    return manager, approver, cycle, foundation, need, revision, action


def _grant_planning_portfolio(user):
    role = AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE)
        )
    )
