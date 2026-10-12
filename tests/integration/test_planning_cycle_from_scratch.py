from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance.models import (
    GuidingDocumentRevision,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    PerformanceIndicator,
    PlanningAction,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGuidingDocument,
    PlanningMode,
    PlanningPrinciple,
    PlanningSolution,
    PlanningSolutionAssessment,
    PlanningSolutionOption,
)
from governance.services.planning import submit_work_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _institutional_context as _institutional_context
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_plan as _tactical_plan
from tests.support.planning_workspace import planning_case as _fixture_planning_case

planning_case = _fixture_planning_case


def _login(client, user):
    user.set_unusable_password()  # an SSO-style account: no local MFA enrollment
    user.save(update_fields=["password"])
    client.force_login(user)


def _draft_foundation(cycle, manager):
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Participatory workshops.",
        organizational_strategies="Institutional strategy.",
        work_plan="Prepare, diagnose, plan, deliberate and publish.",
        work_start=today,
        work_end=today + timedelta(days=120),
        created_by=manager,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation, code="VALUE", title="Public value", description="Prioritize results."
    )
    return foundation


@pytest.mark.django_db
def test_an_organizational_plan_starting_later_grounds_the_cycle(client, user_factory):
    manager = user_factory(superuser=True, username="future.manager")
    approver = user_factory(superuser=True, username="future.approver")
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="FUT")
    foundation = _draft_foundation(cycle, manager)
    revision, _objective = _institutional_context(foundation, manager, approver)
    PlanningGuidingDocument.objects.filter(foundation=foundation).delete()
    today = timezone.localdate()
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(effective_from=today + timedelta(days=80))
    revision.refresh_from_db()

    _login(client, manager)
    picker = client.get(
        reverse("management:planning-content-create", args=["guiding-document", foundation.pk])
    )
    assert f'value="{revision.pk}"' in picker.content.decode()
    assert "expired plans are not offered" in picker.content.decode()
    PlanningGuidingDocument.objects.create(foundation=foundation, document_revision=revision)
    submit_work_plan(foundation, manager, approver)
    foundation.refresh_from_db()
    assert foundation.state == PlanningFoundationState.PREPARATION_REVIEW

    # An expired plan is still neither offered nor accepted.
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
        effective_from=today - timedelta(days=400), effective_to=today - timedelta(days=1)
    )
    revision.refresh_from_db()
    with pytest.raises(ValidationError):
        PlanningGuidingDocument(foundation=foundation, document_revision=revision).clean()


@pytest.fixture
def tactical_case(unit, user_factory):
    """A separate-plans cycle: an approved strategic revision with a selected solution, an empty tactical draft."""
    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="T11")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    _strategic_content(strategic, manager)
    ICTPlanRevision.objects.filter(pk=strategic.pk).update(state=ICTPlanRevisionState.APPROVED)
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle, unit), foundation, manager, strategic=strategic)
    return manager, strategic, tactical


def _payload(form):
    """The bound values a browser would post back for ``form`` unchanged."""
    data = {}
    for name in form.fields:
        value = form[name].value()
        if value in (None, False, ""):
            continue
        data[name] = [str(item) for item in value] if isinstance(value, (list, tuple)) else value
        if value is True:
            data[name] = "on"
    return data


@pytest.mark.django_db
def test_action_form_lists_what_the_plan_submission_still_requires(client, planning_case):
    manager, *_, revision, action = planning_case
    PlanningAction.objects.filter(pk=action.pk).update(monitoring_method="")
    client.force_login(manager)
    page = client.get(reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]))
    html = page.content.decode()
    assert "Pending items for submission" in html
    assert f"Define monitoring and evaluation for action {action.code}." in html


@pytest.mark.django_db
def test_solution_form_requires_complete_analysis_for_a_build_alternative(client, planning_case):
    manager, *_, action = planning_case
    solution = action.solution
    PlanningSolutionOption.objects.create(
        solution=solution,
        title="Build in house",
        approach="BUILD",
        description="New component",
        expected_benefit="Availability",
        risks="Delivery risk",
        person_days=5,
        assumptions="Team available",
    )
    PlanningSolution.objects.filter(pk=solution.pk).update(analysis_level="SIMPLIFIED")
    client.force_login(manager)
    url = reverse("management:planning-value-edit", args=["solutions", solution.pk])
    response = client.post(url, _payload(client.get(url).context["form"]))
    assert response.status_code == 200
    assert "require complete analysis" in " ".join(response.context["form"].errors["analysis_level"])


@pytest.mark.django_db
def test_consolidation_refusal_links_to_creating_the_target_scenario(client, planning_case):
    manager, *_, action = planning_case
    solution = action.solution
    option = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Build in house",
        approach="BUILD",
        description="New component",
        expected_benefit="Availability",
        risks="Delivery risk",
        person_days=5,
        assumptions="Team available",
    )
    PlanningSolution.objects.filter(pk=solution.pk).update(analysis_level="COMPLETE")
    assessment = PlanningSolutionAssessment.objects.get(solution=solution)
    PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(option=option, state="DRAFT")
    RoleAssignment.objects.create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=None)
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-assessment-consolidate", args=[assessment.pk]), follow=True
    )
    html = response.content.decode()
    assert "Describe the target architecture and transition for the proposed change." in html
    assert reverse("management:architecture-create", args=["scenarios"]) in html
    assert "Create the target scenario" in html


@pytest.mark.django_db
def test_empty_goal_and_indicator_pickers_explain_the_filter(client, tactical_case, unit):
    manager, _strategic, tactical = tactical_case
    _login(client, manager)
    goal = client.get(reverse("management:planning-content-create", args=["goal", tactical.pk]))
    html = goal.content.decode()
    assert "Only tactical and operational objectives of this revision are offered" in html
    assert reverse("management:planning-content-create", args=["tactical-objective", tactical.pk]) in html
    indicator = client.get(reverse("management:planning-content-create", args=["indicator", tactical.pk]))
    html = indicator.content.decode()
    assert "No catalog indicator fits this plan" in html
    assert f"Create a tactical indicator for {unit.name}" in html
    assert reverse("management:indicator-create") in html


@pytest.mark.django_db
def test_indicator_without_a_scope_link_reports_a_field_error():
    indicator = PerformanceIndicator(code="NO-SCOPE", name="Without scope")
    with pytest.raises(ValidationError) as refused:
        indicator.full_clean()
    assert "Link the indicator to exactly one" in " ".join(refused.value.message_dict["objective"])
    assert "indicator_exactly_one_scope" not in str(refused.value)
