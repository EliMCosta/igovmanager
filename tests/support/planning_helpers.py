"""Factories for ICT strategic objectives linked to a plan revision.

Every test objective belongs to a consolidated cycle/plan with an approved
revision, reflecting the platform rule that objectives require a plan.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance.models import (
    GovernanceBody,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ObjectiveStatus,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningMode,
    PlanningScope,
    PlanningTemplate,
    PlanningVisibility,
)

_counter = 0
# Set by tests.support.work.deferred_responsibility_sync while bulk seeding.
sync_deferred = False


def _unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}-{_counter}"


def planned_objective(
    *,
    code: str,
    owner,
    unit=None,
    title: str | None = None,
    description: str = "Objective definition linked to a plan.",
    target_description: str = "Expected result of the objective.",
    start_date=None,
    target_date=None,
    status: str = ObjectiveStatus.ACTIVE,
    progress_percent: int = 0,
    visibility: str = PlanningVisibility.INTERNAL,
    processes=(),
    services=(),
) -> ICTStrategicObjective:
    """Create an ICT strategic objective and its definition in an approved plan revision.

    With ``unit``, the cycle covers selected units including that unit.
    Without a unit, the cycle has institutional scope.
    """
    today = timezone.localdate()
    start_date = start_date or today
    target_date = target_date or today + timedelta(days=365)
    rev_start = min(today, start_date) - timedelta(days=90)
    rev_end = max(today, target_date) + timedelta(days=90)
    next_review = min(rev_start + timedelta(days=170), rev_end)
    chair = get_user_model().objects.create_user(
        username=_unique("chair-obj"),
        password="correct-horse-battery-staple",
    )
    RoleAssignment.objects.create(user=chair, role=Role.GOVERNANCE_MANAGER)
    body = GovernanceBody.objects.create(
        code=_unique("BODY-OBJ"),
        name="Test planning board",
        mandate="Deliberate on planning in tests.",
        chair=chair,
    )
    cycle = PlanningCycle.objects.create(
        code=_unique("CYCLE-OBJ"),
        title="Test planning cycle",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS if unit else PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=owner,
    )
    if unit:
        cycle.covered_units.add(unit)
    plan = ICTPlan.objects.create(
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=_unique("PLAN-OBJ"),
        title="Test consolidated plan",
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Synthetic methodology for tests.",
        organizational_strategies="Test institutional strategies.",
        work_plan="Run the cycle in tests.",
        work_start=today - timedelta(days=30),
        work_end=today + timedelta(days=30),
        previous_plan_results="Previous cycle results recorded.",
        ict_organization="Central IT unit.",
        execution_capacity="Capacity sized for the tests.",
        created_by=owner,
    )
    revision = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=rev_start,
        end_date=rev_end,
        next_review=next_review,
        presentation="Consolidated planning for tests.",
        introduction="The plan organizes objectives, actions and resources.",
        created_by=owner,
    )
    objective = ICTStrategicObjective.objects.create(
        code=code,
        unit=unit,
        status=status,
        progress_percent=progress_percent,
    )
    version = ICTStrategicObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=revision,
        title=title or f"Objective {code}",
        description=description,
        target_description=target_description,
        start_date=start_date,
        target_date=target_date,
        owner=owner,
        visibility=visibility,
    )
    if processes:
        version.processes.set(processes)
    if services:
        version.services.set(services)
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=revision)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_by=owner,
        approved_at=timezone.now(),
    )
    version.refresh_from_db()
    # Real approval saves the revision and triggers responsibility synchronization;
    # the test shortcut must reproduce those domain signals.
    if not sync_deferred:
        from work.reconciliation import reconcile_responsibilities

        reconcile_responsibilities({owner.pk})
    return objective


def link_project_product(project, owner=None):
    from core.models import OrganizationUnit
    from governance.models import Product

    unit = (
        project.unit
        or OrganizationUnit.objects.get_or_create(
            code="PROJECT-PORTFOLIO", defaults={"name": "Project portfolio"}
        )[0]
    )
    product = Product.objects.create(
        name=f"Product {project.code}",
        description="Project scope",
        purpose="Delivery",
        expected_results="Evolution",
        unit=unit,
        owner=owner or project.manager,
    )
    project.products.add(product)
    return product


def plan_execution(*, baseline=None, indicator=None, continuity=None, project=None, task=None, risk=None):
    """Seed an approved commitment for tests of downstream domain behavior.

    Approval itself is exercised through the real workflow in test_pdca_authorization.py.
    This factory does not change, disable or mock the execution gates.
    """
    from governance import models as m
    from governance.services import pdca
    from work.models import PlanningActionProjectLink, PlanningActionTaskLink

    if task and PlanningActionTaskLink.objects.filter(task=task, kind="EXECUTION").exists():
        return
    if baseline and m.PlanningManagementCommitment.objects.filter(baseline=baseline).exists():
        return
    if continuity and m.PlanningManagementCommitment.objects.filter(continuity_plan=continuity).exists():
        return
    if indicator and m.PlanningAction.objects.filter(linked_indicators=indicator).exists():
        return
    if project and not project.products.exists() and not project.services.exists():
        link_project_product(project)
    if project and PlanningActionProjectLink.objects.filter(project=project).exists():
        return
    m.PlanningTemplate.objects.get_or_create(
        code="STANDARD", defaults={"name": "Standard IT planning", "is_default": True}
    )
    planner = get_user_model().objects.create_user(username=_unique("planner"))
    RoleAssignment.objects.create(user=planner, role=Role.GOVERNANCE_MANAGER)
    start = (
        min(timezone.localdate() - timedelta(days=366), project.planned_start)
        if project
        else timezone.localdate() - timedelta(days=366)
    )
    end = (
        max(timezone.localdate() + timedelta(days=1464), project.planned_end)
        if project
        else timezone.localdate() + timedelta(days=1464)
    )
    objective = planned_objective(code=_unique("EXEC"), owner=planner, start_date=start, target_date=end)
    version = objective.versions.get()
    revision = version.plan_revision
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
    revision.refresh_from_db()
    tactical = m.PlanningTacticalObjective.objects.create(
        plan_revision=revision,
        strategic_objective=version,
        code="EXEC",
        title="Carry out commitments",
        description="Tactical objective for the domain test.",
        owner=planner,
    )
    operational = m.PlanningOperationalObjective.objects.create(
        plan_revision=revision,
        tactical_objective=tactical,
        code="EXEC",
        title="Carry out commitment",
        description="Operational objective for the domain test.",
        owner=planner,
    )
    goal = m.PlanningGoal.objects.create(
        plan_revision=revision,
        operational_objective=operational,
        code="EXEC",
        title="Carry out commitment",
        description="Commitment planned for the domain test.",
        target_description="Verified result",
        target_date=end,
        owner=planner,
    )
    from core.models import OrganizationUnit

    solution = m.PlanningSolution.objects.create(
        plan_revision=revision,
        code="EXEC",
        title="Authorized test scope",
        description="Downstream domain fixture",
        owner=planner,
        unit=(
            project.unit
            if project and project.unit_id
            else OrganizationUnit.objects.first()
            or OrganizationUnit.objects.create(code="EXECUTION", name="Execution tests")
        ),
        analysis_reason="Downstream execution fixture",
    )
    solution.goals.add(goal)
    choice = m.PlanningSolutionOption.objects.create(
        solution=solution,
        title="Existing capability",
        approach="REUSE",
        description="Domain fixture",
        expected_benefit="Verified result",
        risks="Known",
        assumptions="Test",
        person_days=1,
    )
    solution.selected_option, solution.state = choice, "SELECTED"
    solution.save()
    action = m.PlanningAction.objects.create(
        solution=solution,
        execution_scope="Test scenario scope",
        plan_revision=revision,
        operational_objective=operational,
        goal=goal,
        code="EXEC",
        title="Carry out commitment",
        description="Execute and assess",
        owner=planner,
        planned_start=start,
        planned_end=end,
    )
    if baseline or continuity:
        m.PlanningManagementCommitment.objects.create(
            plan_revision=revision,
            action=action,
            baseline=baseline,
            continuity_plan=continuity,
            scope="Test scenario scope",
            expected_result="Expected result",
            verification_method="Verification with evidence",
            resources="Available resources",
        )
    if indicator:
        action.linked_indicators.add(indicator)
    if risk:
        action.governance_risks.add(risk)
    if project:
        from governance.services.planning_solutions import execution_scope_snapshot

        PlanningActionProjectLink.objects.create(
            action=action,
            project=project,
            created_by=planner,
            scope_snapshot=execution_scope_snapshot(action, project),
        )
    if task:
        from governance.services.planning_solutions import execution_scope_snapshot

        PlanningActionTaskLink.objects.create(
            action=action,
            task=task,
            kind="EXECUTION",
            created_by=planner,
            scope_snapshot=execution_scope_snapshot(action, task),
        )
    payload = {"management": pdca.management_payload(revision)}
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state="APPROVED",
        snapshot={
            "restricted": payload,
            "internal": payload,
            "public": {"management": {"annexes": [], "commitments": []}},
        },
    )


def save_reviewed_dependency(**kwargs):
    from work.project_services import save_dependency
    from work.scheduling import SchedulePreviewRequired

    try:
        return save_dependency(**kwargs)
    except SchedulePreviewRequired as exc:
        return save_dependency(**kwargs, preview_token=exc.preview["token"])


def plan_source_execution(source):
    """Authorize the source's existing execution responsibilities in a downstream fixture."""
    from governance.services.execution_authority import source_policy, source_tasks

    if source._meta.label_lower == "governance.release":
        from work.release_services import reconcile_release_tasks

        reconcile_release_tasks()
    for task in source_tasks(source):
        if source_policy(task) == "EXECUTION":
            plan_execution(task=task)


def month_period(day):
    """Monitoring period covering the calendar month of ``day``."""
    start = day.replace(day=1)
    return {
        "period_start": start,
        "period_end": (start + timedelta(days=32)).replace(day=1) - timedelta(days=1),
    }
