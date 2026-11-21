import pytest
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.services import planning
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
        defaults={"name": "Planning execution manager"},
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


def _build_planning_case(unit, make_superuser):
    from core.models import GovernanceSettings
    from governance.models import PlanningTemplate, RiskPolicy

    # Plans compare estimates in the organization currency, which a new installation leaves unset.
    GovernanceSettings.load()
    GovernanceSettings.objects.update(currency="BRL")
    PlanningTemplate.objects.get_or_create(
        code="STANDARD", defaults={"name": "Standard IT planning", "is_default": True}
    )
    manager = make_superuser()
    approver = make_superuser()
    RiskPolicy.objects.get_or_create(
        version=1,
        defaults={"state": "APPROVED", "approved_by": approver, "approved_at": timezone.now()},
    )
    _grant_work_management(manager)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    approver.set_unusable_password()
    approver.save(update_fields=["password"])
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="CASE")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    cycle.refresh_from_db()
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, budget, risk = _tactical_content(revision, objective, need, manager)
    return manager, approver, cycle, foundation, need, revision, action


# The (unit, case) built by the active module's planning_world, or None.
active_world = None


def _transactional(item) -> bool:
    marker = item.get_closest_marker("django_db")
    return bool(marker and marker.kwargs.get("transaction")) or "transactional_db" in item.fixturenames


def _shares_world(request) -> bool:
    from django.db import connection

    return connection.vendor == "sqlite" and not _transactional(request.node)


@pytest.fixture(scope="module")
def planning_world(request, django_db_setup, django_db_blocker):
    """Build planning_case once per module; each test then runs in a savepoint inside it.

    Setup is dominated by per-save task reconciliation (~2 s), and 100+ tests use it.
    """
    global active_world
    from django.contrib.auth import get_user_model
    from django.db import connection, transaction

    module_items = [item for item in request.session.items if item.module is request.module]
    if connection.vendor != "sqlite" or any(_transactional(item) for item in module_items):
        # A flush inside the shared outer atomic block would break isolation.
        yield None
        return

    from core.models import OrganizationUnit

    counter = 0

    def make_superuser():
        nonlocal counter
        counter += 1
        return get_user_model().objects.create_user(
            username=f"planning-world-{counter}", password=None, is_superuser=True, is_staff=True
        )

    atomic = transaction.atomic()
    with django_db_blocker.unblock():
        atomic.__enter__()
        try:
            unit = OrganizationUnit.objects.create(code="TIC", name="Information Technology")
            active_world = unit, _build_planning_case(unit, make_superuser)
        except BaseException:
            transaction.set_rollback(True)
            atomic.__exit__(None, None, None)
            raise
    yield active_world
    active_world = None
    with django_db_blocker.unblock():
        transaction.set_rollback(True)
        atomic.__exit__(None, None, None)


@pytest.fixture
def planning_case(request, planning_world, unit, user_factory):
    # planning_world is requested statically so its atomic block opens before the test's.
    if planning_world is None or not _shares_world(request):
        return _build_planning_case(unit, lambda: user_factory(superuser=True))
    _unit, case = planning_world
    fresh = tuple(type(obj).objects.get(pk=obj.pk) for obj in case)
    from core.models import UserIdentity

    locale = request.node.get_closest_marker("locale")
    if locale is None or locale.args:
        UserIdentity.objects.filter(user__in=fresh[:2]).update(
            preferred_language=locale.args[0] if locale else "en"
        )
    return fresh


def add_team_member(cycle, user, role="MEMBER"):
    """Record a team member as if added during preparation.

    The team locks once the foundation leaves preparation, which planning_case
    has already done; bulk_create skips that model guard deliberately.
    """
    from governance.models import PlanningTeamMember

    return PlanningTeamMember.objects.bulk_create([PlanningTeamMember(cycle=cycle, user=user, role=role)])[0]


def _grant_planning_portfolio(user):
    role = AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE)
        )
    )


@pytest.fixture
def charged(planning_case, contract_case):
    """An approved plan action with a 100000 budget item, serving a contract."""
    manager, approver, _, _, _, revision, action = planning_case
    contract = contract_case[2]
    action.contracts.add(contract)
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-CONTRACT-BUDGET"))
    item = revision.planningbudgetitems.get()
    return manager, approver, revision, action, item, contract


def revise(revision, manager):
    """A new approved revision of the plan, as approval leaves it: the old one superseded."""
    from governance.models import ICTPlan, ICTPlanRevision
    from governance.services.planning import (
        _supersede_approved_plan_revisions,
        create_monitoring_periods,
        create_plan_revision,
    )

    successor = create_plan_revision(revision.plan, manager)
    _supersede_approved_plan_revisions(revision.plan)
    ICTPlanRevision.objects.filter(pk=successor.pk).update(state="APPROVED")
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=successor)
    successor.refresh_from_db()
    create_monitoring_periods(successor)
    return successor
