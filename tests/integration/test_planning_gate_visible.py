# ruff: noqa: F811
"""The planning gate shows on the record before its final step, not only when that step fails."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import (
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
)
from governance.services.oversight import approve_continuity_plan, submit_continuity_plan
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution, plan_source_execution
from tests.support.releases import make_change
from tests.support.releases import release_actor as release_actor
from tests.support.releases import release_reviewer as release_reviewer
from tests.support.releases import release_setup as release_setup

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]

GATE = 'id="planning-gate"'
BLOCKED = 'disabled aria-describedby="planning-gate"'


def _service(unit):
    return Service.objects.create(
        name="Portal", service_type=ServiceType.BUSINESS, description="Service", unit=unit
    )


def test_indicator_page_shows_the_gate_before_the_measurement_is_submitted(client, unit, user_factory):
    measurer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="AVAIL",
        name="Availability",
        description="Availability.",
        unit=unit,
        owner=measurer,
        service=_service(unit),
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available hours divided by planned hours.",
    )
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("98"),
        measured_by=measurer,
    )
    client.force_login(measurer)
    detail = reverse("management:indicator-detail", args=[indicator.pk])

    response = client.get(detail)
    html = response.content.decode()
    assert GATE in html and "No IT plan coverage for this indicator" in html
    assert "Link this indicator to an authorized planning action" in html
    assert BLOCKED in html  # "Send for review" stays visible, disabled with the banner as its reason
    next_action = html.split('id="workflow-next-action"', 1)[1].split("</section>", 1)[0]
    assert "Link this indicator to an authorized planning action" in next_action
    # The banner keeps its title and links but does not repeat what the next action already lists.
    assert any("Link this indicator" in issue for issue in response.context["planning_gate"]["issues"])
    banner = html.split('role="status" id="planning-gate"', 1)[1].split("</div>", 1)[0]
    assert "Link this indicator to an authorized planning action" not in banner
    assert GATE in client.get(reverse("management:measurement-create", args=[indicator.pk])).content.decode()

    plan_execution(indicator=indicator)
    html = client.get(detail).content.decode()
    assert GATE not in html and BLOCKED not in html


def test_continuity_finish_is_disabled_while_the_plan_is_uncovered(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = ContinuityPlan.objects.create(
        code="PC-GATE",
        title="Portal recovery",
        service=_service(unit),
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability.",
        recovery_procedure="Restore.",
        communication_plan="Notify.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    client.force_login(owner)
    detail = reverse("management:continuity-detail", args=[plan.pk])
    complete = reverse("management:continuity-exercise-complete", args=[exercise.pk])

    html = client.get(detail).content.decode()
    assert GATE in html and "No IT plan coverage for this continuity plan" in html
    assert BLOCKED in html and complete not in html
    next_action = html.split('id="workflow-next-action"', 1)[1].split("</section>", 1)[0]
    assert "Get IT plan coverage to complete the exercise planned for" in next_action
    assert "Carry out the exercise" not in next_action
    assert "approved continuity commitment" in next_action and "href=" in next_action
    assert BLOCKED in client.get(complete).content.decode()
    assert (
        GATE in client.get(reverse("management:continuity-exercise-create", args=[plan.pk])).content.decode()
    )

    plan_execution(continuity=plan)
    html = client.get(detail).content.decode()
    assert GATE not in html and complete in html


def test_approved_change_shows_the_gate_and_disables_completion(client, release_setup, unit):
    s = release_setup
    change = make_change(s, unit)
    change.status = ChangeStatus.APPROVED
    change.save()
    client.force_login(s["actor"])
    detail = reverse("management:change-detail", args=[change.pk])

    html = client.get(detail).content.decode()
    assert GATE in html and "Completion waits for authorized planning coverage." in html
    assert BLOCKED in html

    plan_source_execution(change)
    html = client.get(detail).content.decode()
    assert GATE not in html and BLOCKED not in html


def test_project_task_waiting_for_its_action_window_says_when_and_who(client, user_factory):
    from core.models import AccessRole
    from governance.models import PlanningAction
    from tests.support.project_workspace import make_project_setup
    from work.project_configuration import planning_issues
    from work.services import add_project_member, create_project, create_task
    from work.task_workflow import evaluate_project_transition

    manager, _active = make_project_setup(user_factory)
    member = user_factory(role=AccessRole.objects.get(code="TEST_PROJECT_MANAGER"))
    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="WAIT-1",
        title="Waiting project",
        description="Test",
        manager=manager,
        planned_start=today - timedelta(days=5),
        planned_end=today + timedelta(days=365),
        approach="TRADITIONAL",
    )
    plan_execution(project=project)
    opens = today + timedelta(days=10)
    PlanningAction.objects.filter(project_links__project=project).update(planned_start=opens)
    add_project_member(actor=manager, project=project, user=member, unit=project.unit)
    task = create_task(
        actor=manager,
        project=project,
        assignee=member,
        title="Gather requirements",
        parent=project.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        start_date=today,
        due_date=today + timedelta(days=2),
    )

    [issue] = planning_issues(project, member)
    assert "starts on" in issue and "wait until then" in issue
    with pytest.raises(
        ValidationError, match=f"ask {manager.get_full_name() or manager.username} to activate"
    ):
        evaluate_project_transition(actor=member, task=task, target="IN_PROGRESS")

    client.force_login(member)
    badge = f"Waiting for the project to start (from {opens.strftime('%m/%d/%Y')})"
    assert badge in client.get(reverse("management:task-list") + "?view=list").content.decode()
    assert badge in client.get(reverse("management:task-detail", args=[task.pk])).content.decode()

    # Active, but the plan action's window has not opened yet: the tasks still wait.
    project.__class__.objects.filter(pk=project.pk).update(status="ACTIVE")
    assert badge in client.get(reverse("management:task-detail", args=[task.pk])).content.decode()

    # Another linked action whose window is open lets the start gate pass: no badge.
    from work.models import PlanningActionProjectLink

    seed = create_task(actor=manager, title="Seed", assignee=manager, unit=project.unit)
    plan_execution(task=seed)
    PlanningActionProjectLink.objects.create(
        action=seed.planning_action_links.get().action, project=project, created_by=manager
    )
    assert (
        "Waiting for the project"
        not in client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    )
