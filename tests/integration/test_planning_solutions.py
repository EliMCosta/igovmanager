import uuid

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from governance import models as m
from governance.services import planning_assurance as assurance
from governance.services import planning_solutions as solutions
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.frontend import has_control
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
contract_case = _contract_case
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def english():
    from django.utils.translation import override

    with override("en"):
        yield


def test_assessment_precedes_actions(planning_case, client):
    actor, _, _, _, _, revision, action = planning_case
    solution = action.solution
    action.needs.clear()
    m.PlanningAction.objects.filter(pk=action.pk).update(solution=None)
    assessment = solution.assessment
    assessment = assurance.save_assessment(
        actor, assessment, {"catalog_analysis": "Existing service evaluated before actions"}
    )
    # Assess, consolidate, then choose: until then the choice waits, saying why (R5-PLAN-01).
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["solutions", solution.pk])
    html = client.get(detail).content.decode()
    reason = "Consolidate the assessment of the proposed alternative before selecting it."
    assert 'disabled aria-describedby="choice-blocked"' in html and reason in html
    assert has_control(
        html, "Consolidate assessment", tag="button", **{"class": "ui-button ui-button-primary"}
    )
    # One sentence asks to consolidate (R6-PLAN-05).
    assert assurance.unconsolidated() not in html
    response = client.get(reverse("management:planning-solution-select", args=[solution.pk]), follow=True)
    assert [url.split("?")[0] for url, _ in response.redirect_chain] == [detail]
    assert [str(message) for message in response.context["messages"]] == [reason]
    assurance.complete_assessment(actor, assessment)
    # Its single alternative comes chosen (R8-PLAN-04).
    select = reverse("management:planning-solution-select", args=[solution.pk])
    assert client.get(select).context["form"].initial["option"] == assessment.option_id
    chosen = solutions.select_option(
        actor, solution, assessment.option, "Adequate response before action decomposition"
    )
    assert chosen.state == "SELECTED"
    assert not chosen.actions.exists()
    html = client.get(detail).content.decode()
    assert "Assessment consolidated" in html and "Change the choice" in html
    assert "Consolidate assessment" not in html and ">Choose the solution<" not in html
    assert solutions.plan_issues(revision)  # An incomplete delivery plan still cannot be submitted.


def test_the_choose_page_names_the_single_alternative_reason_it_waits_for(planning_case, client):
    actor, *_, revision, action = planning_case
    solution = action.solution
    # Legacy data: the assessment was consolidated before the single-alternative reason was required, and
    # its snapshot already records it empty (R13 review).
    m.PlanningSolution.objects.filter(pk=solution.pk).update(
        analysis_level="COMPLETE", single_option_reason=""
    )
    assessment = m.PlanningSolutionAssessment.objects.get(pk=solution.assessment.pk)
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(
        snapshot=assurance.assessment_definition(assessment)
    )
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["solutions", solution.pk])
    response = client.get(reverse("management:planning-solution-select", args=[solution.pk]), follow=True)
    assert [url.split("?")[0] for url, _ in response.redirect_chain] == [detail]
    assert [str(message) for message in response.context["messages"]] == [
        "Compare viable alternatives or explain why only one is viable."
    ]


def test_a_conclusion_that_does_not_fit_the_alternative_says_what_fits(planning_case, client):
    actor, *_, revision, action = planning_case
    solution = action.solution
    assessment = solution.assessment
    m.PlanningSolutionOption.objects.filter(pk=assessment.option_id).update(approach="REUSE")
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(conclusion="ADAPT")
    assessment = m.PlanningSolutionAssessment.objects.get(pk=assessment.pk)
    edit = reverse("management:planning-assessment-edit", args=[revision.pk, assessment.pk])
    advice = (
        "With the conclusion “Viable adaptation”, the alternative must be “Improve the process or service”; "
        "for “Reuse an existing solution”, choose “Existing solution meets the need”."
    )
    issue = next(item for item in assurance.assessment_issues(assessment) if item == advice)
    assert issue.url == edit
    client.force_login(actor)
    html = client.get(
        reverse("management:planning-value-detail", args=["solutions", solution.pk])
    ).content.decode()
    # Consolidating would be refused: editing the assessment leads, the reason beside it (R7-PLAN-04).
    assert f'class="ui-button ui-button-primary" href="{edit}' in html
    assert has_control(
        html,
        "Consolidate assessment",
        tag="button",
        disabled=None,
        **{"aria-describedby": "consolidate-blocked"},
    )
    assert (
        f'<span class="ui-hint" id="consolidate-blocked"><a href="{edit}?' in html
        and f">{advice}</a>" in html
    )
    # A solution with a single alternative assesses that one.
    assert solution.options.count() == 1
    form = client.get(
        reverse("management:planning-assessment-create", args=[revision.pk]), {"solution": solution.pk}
    ).context["form"]
    assert form.initial["option"] == assessment.option_id
    # The conclusion that fits it is said before saving, else each approach's (R8-PLAN-04).
    assert form.fields["conclusion"].help_text == (
        "For “Reuse an existing solution”, choose “Existing solution meets the need”."
    )
    assert "otherwise “Existing alternatives are insufficient”" in assurance.conclusion_help()


def test_a_solution_without_alternatives_leads_to_adding_one(planning_case, client):
    actor, *_, revision, action = planning_case
    solution = solutions.save_solution(
        actor,
        m.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "SOL-NEW",
            "title": "New response",
            "description": "Response still without alternatives",
            "owner": actor,
            "unit": action.solution.unit,
            "analysis_reason": "Simple response",
            "visibility": "INTERNAL",
        },
    )
    client.force_login(actor)
    html = client.get(
        reverse("management:planning-value-detail", args=["solutions", solution.pk])
    ).content.decode()
    add = reverse("management:planning-value-create", args=["options"]) + f"?solution={solution.pk}"
    # Nothing to assess yet: the first step is registering an alternative (R6-PLAN-05).
    assert f'class="ui-button ui-button-primary" href="{add}' in html
    assert "Register an alternative to assess it." in html
    assert "Assess alternatives" not in html


def test_assessing_or_choosing_in_a_revision_no_longer_in_draft_says_why(planning_case, client):
    actor, *_, revision, action = planning_case
    solution = action.solution
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    client.force_login(actor)
    detail = reverse("management:planning-value-detail", args=["solutions", solution.pk])
    # An old tab or Back reaches the forms: a message on the solution, not a server error (R6-PLAN-07).
    for url in (
        reverse("management:planning-assessment-create", args=[revision.pk]) + f"?solution={solution.pk}",
        reverse("management:planning-solution-select", args=[solution.pk]),
    ):
        response = client.get(url, follow=True)
        assert [url.split("?")[0] for url, _ in response.redirect_chain] == [detail]
        assert [str(message) for message in response.context["messages"]] == [
            "Return or revise the plan before editing its technical evidence."
        ]
    # A superseded revision can no longer be returned or revised (R7-PLAN-05).
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    response = client.get(reverse("management:planning-solution-select", args=[solution.pk]), follow=True)
    assert [str(message) for message in response.context["messages"]] == [
        "This revision is superseded and can no longer be edited."
    ]


def test_shared_solution_covers_two_units_without_duplicate_choices(planning_case, other_unit):
    actor, _, _, _, need, revision, action = planning_case
    demand = m.PlanningDemand.objects.create(
        unit=other_unit,
        owner=actor,
        requester=actor,
        title="Shared service for administration",
        category=need.category,
        description=need.description,
        justification=need.justification,
        expected_outcome=need.expected_outcome,
        visibility=need.visibility,
    )
    values = {
        f.attname: getattr(need, f.attname)
        for f in need._meta.concrete_fields
        if not f.primary_key and f.name not in {"created_at", "updated_at"}
    }
    values.update(code="NEC-SECOND", unit_id=other_unit.pk, inventory_item_id=demand.pk)
    second = m.PlanningNeed(**values)
    m.PlanningNeed.objects.bulk_create([second])
    solution = solutions.save_solution(actor, action.solution, {"needs": [need, second]})
    action.needs.add(second)
    assessment = assurance.save_assessment(
        actor, solution.assessment, {"catalog_analysis": "Shared response for both units"}
    )
    assurance.complete_assessment(actor, assessment)
    solutions.select_option(actor, solution, assessment.option, "Shared capacity meets both needs")
    assert not solutions.plan_issues(revision)
    assert len(solutions.payload(revision)) == 1
    assert len(solutions.payload(revision)[0]["needs"]) == 2
    from io import BytesIO

    from openpyxl import load_workbook

    from governance.services.planning_spreadsheets import action_plan_workbook

    workbook = load_workbook(BytesIO(action_plan_workbook(revision, actor)))
    rows = list(workbook.active.values)[1:]
    assert sum(row[10] or 0 for row in rows) == float(action.estimated_cost)


def test_same_need_cannot_have_competing_solutions(planning_case):
    actor, _, _, _, need, revision, action = planning_case
    with pytest.raises(ValidationError, match="another solution"):
        solutions.save_solution(
            actor,
            m.PlanningSolution(),
            {
                "plan_revision": revision,
                "code": "DUP",
                "title": "Duplicate response",
                "description": "Duplicate scope",
                "owner": actor,
                "unit": need.unit,
                "needs": [need],
                "analysis_reason": "Existing service",
                "visibility": action.visibility,
            },
        )


def test_simple_analysis_has_four_dimensions_and_purchase_requires_complete(planning_case):
    actor, _, _, _, _, _, action = planning_case
    solution = action.solution
    assessment = solution.assessment
    dimensions = {key: assessment.dimensions[key] for key in ("capacity", "cost", "risk", "outcomes")}
    assessment = assurance.save_assessment(actor, assessment, {"dimensions": dimensions})
    assurance.complete_assessment(actor, assessment)
    option = solutions.save_option(
        actor,
        m.PlanningSolutionOption(),
        {
            "solution": solution,
            "title": "New procurement",
            "approach": "BUY",
            "description": "Purchase a replacement",
            "expected_benefit": "Availability",
            "risks": "Migration",
            "person_days": 5,
            "assumptions": "Market study",
        },
    )
    with pytest.raises(ValidationError, match="complete analysis"):
        solutions.select_option(actor, solution, option, "Replacement")


def test_goals_solution_and_scope_are_submission_requirements(planning_case):
    _, _, _, _, _, revision, action = planning_case
    action.contributing_goals.clear()
    m.PlanningAction.objects.filter(pk=action.pk).update(goal=None, execution_scope="")
    issues = solutions.plan_issues(revision)
    assert f"Link action {action.code} to measurable goals of its solution." in issues
    assert any("execution scope" in issue for issue in issues)


def test_action_without_solution_lists_every_pending_item_with_a_link(planning_case):
    _, _, _, _, _, revision, action = planning_case
    action.contributing_goals.clear()
    m.PlanningAction.objects.filter(pk=action.pk).update(solution=None, goal=None, execution_scope="")
    action.refresh_from_db()
    issues = solutions.action_issues(action)
    assert [issue.split()[0] for issue in issues] == ["Link", "Link", "Describe"]
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    assert {issue.url for issue in issues} == {edit}


def test_unauthorized_user_cannot_read_or_choose_shared_solution(planning_case, user_factory):
    _, _, _, _, _, _, action = planning_case
    outsider = user_factory(role=None)
    assert not solutions.visible(outsider).exists()
    with pytest.raises(PermissionDenied):
        solutions.select_option(outsider, action.solution, action.solution.selected_option, "Unauthorized")


def test_solution_page_and_api_expose_revision_owned_decision(planning_case, client):
    actor, _, _, _, need, revision, action = planning_case
    client.force_login(actor)
    page = client.get(reverse("management:planning-value-detail", args=["solutions", action.solution_id]))
    assert page.status_code == 200
    assert action.solution.title in page.content.decode()
    api = APIClient()
    api.force_authenticate(actor)
    result = api.get(f"/api/v1/management/planning/value/solutions/{action.solution_id}/")
    assert result.status_code == 200
    assert result.data["plan_revision"] == revision.pk
    demand = api.get(f"/api/v1/management/planning/value/needs/{need.inventory_item_id}/")
    assert "selected_option" not in demand.data


def test_selected_alternative_is_immutable(planning_case):
    actor, _, _, _, _, _, action = planning_case
    option = action.solution.selected_option
    with pytest.raises(ValidationError, match="immutable"):
        solutions.save_option(actor, option, {"description": "Silently changed scope"})


def test_solution_form_offers_accepted_needs_before_actions(planning_case, client):
    actor, _, _, _, need, revision, _ = planning_case
    client.force_login(actor)
    page = client.get(
        reverse("management:planning-value-create", args=["solutions"]) + f"?revision={revision.pk}"
    )
    assert page.status_code == 200
    assert page.context["form"].fields["needs"].queryset.filter(pk=need.pk).exists()


def test_strategic_plan_flags_an_accepted_need_without_a_solution(planning_case, client):
    from governance.services.planning import plan_content_issues
    from governance.services.planning_workspace import cycle_url

    actor, _, cycle, _, need, revision, action = planning_case
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    action.solution.needs.clear()
    revision.refresh_from_db()
    notice = f"Need {need.code}, accepted in the inventory, has no strategic solution yet: create one."
    create = reverse("management:planning-value-create", args=["solutions"])
    link = f"{create}?revision={revision.pk}&amp;need={need.pk}"
    client.force_login(actor)
    # In the overview's next actions and atop Solutions and goals, with "New solution" carrying the need.
    for page in (
        cycle_url(cycle, "overview", revision=revision),
        cycle_url(cycle, "plan", revision=revision, section="solutions"),
    ):
        html = client.get(page).content.decode()
        assert f'href="{link}' in html and notice in html
    form = client.get(f"{create}?revision={revision.pk}&need={need.pk}").context["form"]
    assert form["needs"].value() == [str(need.pk)]
    # Coordinated by the need's unit unless changed (R9-PLAN-05).
    assert form["unit"].value() == need.unit_id
    # A notice, not a submission issue (R8-PLAN-02).
    assert notice not in [str(issue) for issue in plan_content_issues(revision)]


def test_breaking_a_solution_down_comes_with_its_goals_objective_and_single_goal(planning_case, client):
    actor, *_, revision, action = planning_case
    client.force_login(actor)
    create = reverse("management:planning-content-create", args=["action", revision.pk])
    form = client.get(create, {"solution": action.solution_id}).context["form"]
    # Without the objective the goal list stays empty: both come chosen (R9-PLAN-05).
    assert form.initial["alignment_objective"] == f"OPERATIONAL:{action.goal.operational_objective_id}"
    assert form.initial["goal"] == action.goal_id


def test_solution_edit_form_keeps_the_owner_and_rejects_malformed_ids(planning_case, client, user_factory):
    actor, _, _, _, _, _, action = planning_case
    owner = user_factory(role=None)
    type(action.solution).objects.filter(pk=action.solution_id).update(owner=owner)
    client.force_login(actor)
    page = client.get(reverse("management:planning-value-edit", args=["solutions", action.solution_id]))
    assert page.status_code == 200
    assert page.context["form"]["owner"].value() == owner.pk
    create = reverse("management:planning-value-create", args=["options"])
    assert client.get(create + "?solution=abc").status_code == 404
    option_fields = list(client.get(create + f"?solution={action.solution_id}").context["form"].fields)
    assert option_fields.index("title") < option_fields.index("migration_cost")
    solutions_create = reverse("management:planning-value-create", args=["solutions"])
    assert client.get(solutions_create + "?revision=abc").status_code == 404


def test_descriptive_solution_edit_keeps_the_selected_alternative(planning_case):
    actor, *_, action = planning_case
    solution = action.solution
    assert solution.state == "SELECTED"
    solutions.save_solution(actor, solution, {"description": "Clearer boundaries of the response"})
    solution.refresh_from_db()
    assert solution.state == "SELECTED"
    solutions.save_solution(actor, solution, {"high_risk": not solution.high_risk})
    solution.refresh_from_db()
    assert solution.state == "DRAFT"


def test_scope_confirmation_detects_unrelated_work(planning_case):
    from types import SimpleNamespace

    _, _, _, _, _, _, action = planning_case
    target = SimpleNamespace(
        pk=uuid.uuid4(), title="Delivery", description="Redundancy", unit_id=action.execution_unit_id
    )
    link = SimpleNamespace(action=action, scope_snapshot=solutions.execution_scope_snapshot(action, target))
    solutions.check_execution_scope(link, target)
    target.description = "Unrelated acquisition"
    with pytest.raises(ValidationError, match="scope changed"):
        solutions.check_execution_scope(link, target)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_solution_membership_keeps_one_response(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    actor, _, _, _, need, revision, action = planning_case
    action.needs.clear()
    action.solution.needs.clear()
    barrier = Barrier(2)

    def create(index):
        close_old_connections()
        try:
            barrier.wait(timeout=20)
            try:
                solutions.save_solution(
                    actor,
                    m.PlanningSolution(),
                    {
                        "plan_revision": revision,
                        "code": f"PARALLEL-{index}",
                        "title": "Shared response",
                        "description": "Bounded reuse",
                        "owner": actor,
                        "unit": need.unit,
                        "needs": [need],
                        "analysis_reason": "Existing service",
                        "visibility": need.visibility,
                    },
                )
                return True
            except ValidationError:
                return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, range(2))) == [False, True]
    assert m.PlanningSolution.objects.filter(plan_revision=revision, needs=need).count() == 1


def test_api_decomposition_preserves_shared_solution_and_goals(planning_case):
    actor, _, _, _, need, revision, action = planning_case
    api = APIClient()
    api.force_authenticate(actor)
    result = api.post(
        "/api/v1/management/planning/actions/",
        {
            "plan_revision": str(revision.pk),
            "solution": str(action.solution_id),
            "operational_objective": str(action.operational_objective_id),
            "goal": str(action.goal_id),
            "needs": [str(need.pk)],
            "code": "SHARED-DELIVERY",
            "title": "Shared delivery",
            "description": "Explicit delivery boundary",
            "execution_scope": "Deploy redundancy for both units",
            "owner": actor.pk,
            "execution_unit": str(need.unit_id),
            "planned_start": str(action.planned_start),
            "planned_end": str(action.planned_end),
        },
        format="json",
    )
    assert result.status_code == 201, result.data
    created = m.PlanningAction.objects.get(pk=result.data["id"])
    assert created.solution_id == action.solution_id
    assert created.goal_id == action.goal_id
    assert list(created.needs.all()) == [need]


def test_new_unplanned_work_runs_free_and_macroaction_cannot_authorize(planning_case):
    from governance.services import pdca
    from work.services import create_task, transition_task

    actor, _, _, _, need, revision, action = planning_case
    task = create_task(actor=actor, title="Uncovered work", assignee=actor, unit=need.unit)
    assert transition_task(actor=actor, task=task, action="start").status == "IN_PROGRESS"
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    action.refresh_from_db()
    assert not pdca.action_authorized(action)
    with pytest.raises(ValidationError, match="macro action"):
        solutions.execution_scope_snapshot(action, task)


def test_public_payload_hides_solution_if_any_demand_is_restricted(planning_case):
    _, _, _, _, need, revision, action = planning_case
    m.PlanningDemand.objects.filter(pk=need.inventory_item_id).update(visibility="RESTRICTED")
    from governance.services.planning import plan_payload

    payload = plan_payload(revision, public=True)
    assert not payload["solution_choices"]
    assert all(not row.get("solution_id") for row in payload["actions"])


def test_goal_creation_from_solution_keeps_context(planning_case, client):
    actor, _, _, _, _, revision, action = planning_case
    client.force_login(actor)
    source = action.goal
    url = reverse("management:planning-content-create", args=["goal", revision.pk])
    response = client.post(
        f"{url}?solution={action.solution_id}",
        {
            "sort_order": 0,
            "code": "ADDITIONAL",
            "title": "Availability verified",
            "description": "Verify continuity",
            "target_description": "Agreed availability",
            "target_date": source.target_date,
            "owner": actor.pk,
            "visibility": source.visibility,
            "strategic_objective": source.strategic_objective_id or "",
            "tactical_objective": source.tactical_objective_id or "",
            "operational_objective": source.operational_objective_id or "",
            "indicator_commitments": list(source.indicator_commitments.values_list("pk", flat=True)),
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    assert action.solution.goals.filter(code="ADDITIONAL").exists()
    from urllib.parse import urlsplit

    assert urlsplit(response.url).path == reverse(
        "management:planning-value-detail", args=["solutions", action.solution_id]
    )


@pytest.mark.parametrize("kind", ["goal", "action"])
def test_malformed_solution_context_is_not_a_server_error(planning_case, client, kind):
    actor, _, _, _, _, revision, _ = planning_case
    client.force_login(actor)
    url = reverse("management:planning-content-create", args=[kind, revision.pk])
    assert client.get(url + "?solution=invalid").status_code == 404


@pytest.mark.parametrize("resource", ["solutions", "options"])
@pytest.mark.parametrize("grant", ["create", "update"])
def test_solution_api_checks_the_requested_write_action(planning_case, user_factory, resource, grant):
    from core.models import AccessRole, Capability, RoleAssignment
    from tests.support.planning_workspace import add_team_member

    _, _, cycle, _, need, revision, action = planning_case
    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="SOLUTION_WRITE_TEST", name="Scoped solution writer")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["governance.planning.read", f"governance.planning.{grant}"])
    )
    RoleAssignment.objects.create(user=actor, role=role)
    add_team_member(cycle, actor)
    if resource == "solutions":
        action.needs.clear()
        action.solution.needs.clear()
        values = {
            "plan_revision": str(revision.pk),
            "code": "WRITE-CHECK",
            "title": "New solution",
            "description": "Bounded response",
            "owner": actor.pk,
            "unit": str(need.unit_id),
            "needs": [str(need.pk)],
            "analysis_reason": "Existing service",
            "visibility": action.visibility,
        }
        existing = action.solution
    else:
        values = {
            "solution": str(action.solution_id),
            "title": "New alternative",
            "approach": "NO_CHANGE",
            "description": "Keep the service",
            "expected_benefit": "Availability",
            "risks": "Adoption",
            "person_days": 2,
            "assumptions": "Existing capacity",
        }
        existing = m.PlanningSolutionOption.objects.create(
            **{**values, "solution": action.solution, "title": "Editable alternative"}
        )
    api = APIClient()
    api.force_authenticate(actor)
    url = f"/api/v1/management/planning/value/{resource}/"
    model = type(existing)
    before = model.objects.count()
    response = api.post(url, values, format="json")
    assert response.status_code == (201 if grant == "create" else 403), response.data
    assert model.objects.count() == before + (grant == "create")
    response = api.patch(f"{url}{existing.pk}/", {"title": "Edited response"}, format="json")
    assert response.status_code == (200 if grant == "update" else 403), response.data


@pytest.mark.parametrize("legacy_provenance", [False, True])
def test_regrouped_need_can_be_assessed_without_changing_old_provenance(planning_case, legacy_provenance):
    actor, _, _, _, need, revision, action = planning_case
    old = action.solution.assessment
    if legacy_provenance:
        m.PlanningSolutionAssessment.objects.filter(pk=old.pk).update(demand=need.inventory_item)
        old.refresh_from_db()
    old_snapshot, old_demand = old.snapshot, old.demand_id
    action.needs.clear()
    solutions.save_solution(actor, action.solution, {"needs": []})
    new = solutions.save_solution(
        actor,
        m.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "REGROUPED",
            "title": "Regrouped response",
            "description": "New grouping of the same accepted need",
            "owner": actor,
            "unit": need.unit,
            "needs": [need],
            "analysis_reason": "Bounded reuse",
            "visibility": action.visibility,
        },
    )
    from tests.support.planning_value import option

    alternative = option(actor, need.inventory_item, solution=new, approach="NO_CHANGE")
    assessment = assurance.save_assessment(
        actor,
        m.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "solution": new,
            "option": alternative,
            "requirements": "Availability",
            "catalog_analysis": "Service assessed",
            "conclusion": "GAP",
            "dimensions": old.dimensions,
        },
    )
    assurance.complete_assessment(actor, assessment)
    assert solutions.select_option(actor, new, alternative, "Adequate response").state == "SELECTED"
    assert assessment.demand_id is None
    old.refresh_from_db()
    assert (old.snapshot, old.demand_id) == (old_snapshot, old_demand)


@pytest.mark.parametrize("field", ["execution_mode", "services", "execution_unit"])
@pytest.mark.parametrize("approved", [False, True])
def test_urgent_authorization_freezes_operational_coverage(planning_case, other_unit, field, approved):
    from datetime import timedelta

    from django.utils import timezone

    from governance.services import pdca

    actor, approver, _, _, need, _, action = planning_case
    authorization = pdca.request_authorization(
        actor=actor,
        action=action,
        justification="Urgent delivery",
        scope=action.execution_scope,
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    decision = {
        "actor": approver,
        "authorization": authorization,
        "approve": True,
        "reference": "URGENT-SCOPE",
        "evidence_url": "https://atas.example.invalid/urgent-scope",
    }
    if approved:
        pdca.decide_authorization(**decision)
        assert pdca.action_authorized(action)
    if field == "services":
        service = m.Service.objects.create(
            name="Additional service",
            service_type="TECHNICAL",
            description="Operation",
            owner=actor,
            unit=need.unit,
        )
        action.services.add(service)
    else:
        setattr(action, field, "SUSTAIN" if field == "execution_mode" else other_unit)
        action.save()
    assert not pdca.action_authorized(action)
    if not approved:
        with pytest.raises(ValidationError, match="commitment has changed"):
            pdca.decide_authorization(**decision)


def test_service_work_needs_a_new_urgent_decision_after_delivery_scope_changes(planning_case):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role, RoleAssignment
    from governance.services import pdca
    from tests.support.planning_value import demand
    from work.services import transition_task

    actor, approver, _, _, need, _, action = planning_case
    RoleAssignment.objects.get_or_create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=need.unit)

    def authorize():
        authorization = pdca.request_authorization(
            actor=actor,
            action=action,
            justification="Urgent operation",
            scope=action.execution_scope,
            regularize_by=timezone.localdate() + timedelta(days=5),
        )
        pdca.decide_authorization(
            actor=approver,
            authorization=authorization,
            approve=True,
            reference="URGENT-SERVICE",
            evidence_url="https://atas.example.invalid/urgent-service",
        )

    authorize()
    service = m.Service.objects.create(
        name="Additional service",
        service_type="TECHNICAL",
        description="Operation",
        owner=actor,
        unit=need.unit,
    )
    request = assurance.triage(
        actor, demand(actor, need.unit), "OPERATION", "Service request", service=service
    )
    action = solutions.save_action(actor, action, {"execution_mode": "SUSTAIN", "services": [service]})
    with pytest.raises(ValidationError, match="current plan or urgent authorization"):
        transition_task(actor=actor, task=request.triage_task, action="start")
    request.triage_task.refresh_from_db()
    assert request.triage_task.status == "TODO"
    authorize()
    transition_task(actor=actor, task=request.triage_task, action="start")
    request.triage_task.refresh_from_db()
    assert request.triage_task.status == "IN_PROGRESS"


def test_planning_manager_classifies_a_decomposed_action(planning_case, user_factory):
    from core.models import Role
    from tests.support.planning_workspace import add_team_member

    _, _, cycle, _, _, _, action = planning_case
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    add_team_member(cycle, manager, "COORDINATOR")
    cloud = m.ReferenceValue.objects.get(kind="INITIATIVE_TYPE", code="INFRASTRUCTURE_CLOUD")
    action = solutions.save_action(manager, action, {"initiative_type": cloud})
    assert action.initiative_type == cloud


def test_complete_assessment_leads_to_its_target_scenario_and_back(planning_case, client):
    from core.models import Role, RoleAssignment
    from governance.services import architecture as arch

    actor, _, _, _, need, revision, action = planning_case
    RoleAssignment.objects.get_or_create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=need.unit)
    m.PlanningSolution.objects.filter(pk=action.solution_id).update(analysis_level="COMPLETE")
    m.ArchitectureScenario.objects.filter(plan_revision=revision).delete()
    client.force_login(actor)
    assess = (
        reverse("management:planning-assessment-create", args=[revision.pk])
        + f"?solution={action.solution_id}"
    )
    page = client.get(assess)
    link = next(link["url"] for link in page.context["heading_links"])
    create = client.get(link)
    assert create.context["form"].initial["plan_revision"] == str(revision.pk)
    from tests.support.architecture import element

    arch.verify(actor, element(actor, need.unit), "Current platform verified")
    baseline = arch.capture(actor, need.unit, "Scenario baseline")
    response = client.post(
        link,
        {
            "unit": need.unit.pk,
            "owner": actor.pk,
            "title": "Target for the assessment",
            "visibility": "INTERNAL",
            "baseline": baseline.pk,
            "plan_revision": revision.pk,
            "target_description": "Redundant platform",
            "gaps": "Single server",
            "transition_strategy": "Parallel run, then retire",
        },
    )
    assert response.status_code == 302 and response.url.startswith(assess)  # Back to the assessment.
    scenario = m.ArchitectureScenario.objects.get(title="Target for the assessment")
    # Back with the new scenario chosen, and told it was saved (R3-PLAN-10).
    back = client.get(response.url)
    assert back.context["form"].initial["scenario"] == str(scenario.pk)
    assert "Scenario saved." in back.content.decode()
    assert list(client.get(assess).context["form"].fields["scenario"].queryset) == [scenario]


def _scoped_planner_case(unit, other_unit, user_factory, contract_case):
    """An action linked to a contract and a service the planner cannot read, and to ones they can."""
    from core.models import Role, RoleAssignment
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )
    from tests.support.planning_workspace import add_team_member

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="W24")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, _indicator = _strategic_content(revision, manager)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    own = contract_case[2]
    foreign = m.Contract.objects.create(
        number="HIDDEN-1", year=2026, object="Foreign", supplier=contract_case[1], unit=other_unit
    )
    action.contracts.add(own, foreign)
    service = m.Service.objects.create(
        unit=other_unit, owner=manager, name="Hidden service", service_type="BUSINESS", description="Linked"
    )
    action.services.add(service)
    planner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=planner, role=Role.CONTRACT_MANAGER, unit=unit)
    add_team_member(cycle, planner)
    return planner, revision, action, own, foreign, service


def _form_post(client, url):
    """What a browser posts back: every field as rendered; options outside the queryset do not exist."""
    from django.forms import ModelMultipleChoiceField

    form = client.get(url).context["form"]
    data = {}
    for name, field in form.fields.items():
        value = form[name].value()
        if value is None:
            continue
        if isinstance(field, ModelMultipleChoiceField):
            allowed = {str(pk) for pk in field.queryset.values_list("pk", flat=True)}
            data[name] = [str(v) for v in value if str(v) in allowed]
        elif isinstance(value, (list, tuple)):
            data[name] = [str(v) for v in value]
        else:
            data[name] = str(value)
    return data, form


def test_editing_an_action_keeps_links_the_planner_cannot_see(
    unit, other_unit, user_factory, contract_case, client
):
    planner, revision, action, own, foreign, service = _scoped_planner_case(
        unit, other_unit, user_factory, contract_case
    )
    client.force_login(planner)
    url = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    data, form = _form_post(client, url)
    assert foreign.pk not in form.fields["contracts"].queryset.values_list("pk", flat=True)
    assert data["contracts"] == [str(own.pk)]

    response = client.post(url, {**data, "title": action.title + " (edited)"})
    assert response.status_code == 302, response.context and response.context["form"].errors
    assert set(action.contracts.all()) == {own, foreign}
    assert list(action.services.all()) == [service]

    # Unselecting a link the planner can read still removes it; the hidden one stays.
    response = client.post(url, {**data, "contracts": []})
    assert response.status_code == 302
    assert list(action.contracts.all()) == [foreign]


def test_api_action_round_trip_keeps_links_the_reader_cannot_read(
    unit, other_unit, user_factory, contract_case, monkeypatch
):
    from governance.services.planning import _clone_row
    from tests.support.unit_scope import indicator_at

    planner, _, action, own, foreign, service = _scoped_planner_case(
        unit, other_unit, user_factory, contract_case
    )
    visible_need = action.needs.get()
    hidden_need = _clone_row(visible_need, code="NEC-HIDDEN")
    hidden_indicator = indicator_at(other_unit, planner)
    action.solution.needs.add(hidden_need)
    action.needs.add(hidden_need)
    action.linked_indicators.add(hidden_indicator)
    real_related = solutions.related
    monkeypatch.setattr(
        solutions,
        "related",
        lambda actor, model: (
            real_related(actor, model).exclude(pk=hidden_need.pk)
            if model is m.PlanningNeed
            else real_related(actor, model)
        ),
    )
    api = APIClient()
    api.force_authenticate(planner)
    url = f"/api/v1/management/planning/actions/{action.pk}/"
    body = api.get(url).json()
    assert body["contracts"] == [str(own.pk)] and body["services"] == []
    assert body["needs"] == [str(visible_need.pk)] and body["linked_indicators"] == []

    response = api.patch(
        url,
        {
            name: body[name]
            for name in (
                "title",
                "contracts",
                "services",
                "processes",
                "governance_risks",
                "needs",
                "linked_indicators",
            )
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    assert set(action.contracts.all()) == {own, foreign}
    assert list(action.services.all()) == [service]
    assert set(action.needs.all()) == {visible_need, hidden_need}
    assert list(action.linked_indicators.all()) == [hidden_indicator]


def test_saving_a_solution_keeps_goals_the_editor_cannot_read(planning_case, monkeypatch):
    actor, _, _, _, _, revision, action = planning_case
    solution = action.solution
    hidden = solution.goals.first()
    from governance.services.planning import _clone_row

    extra = _clone_row(hidden, code="G-EXTRA")
    real_related = solutions.related
    monkeypatch.setattr(
        solutions,
        "related",
        lambda actor, model: (
            real_related(actor, model).exclude(pk=hidden.pk)
            if model is m.PlanningGoal
            else real_related(actor, model)
        ),
    )
    solutions.save_solution(actor, solution, {"goals": [extra]})
    assert set(solution.goals.all()) == {hidden, extra}

    # A description-only edit does not reopen the choice, though the editor never saw the hidden goal.
    m.PlanningSolution.objects.filter(pk=solution.pk).update(state="SELECTED")
    solution.refresh_from_db()
    saved = solutions.save_solution(actor, solution, {"goals": [extra], "description": "Reworded"})
    assert saved.state == "SELECTED" and set(saved.goals.all()) == {hidden, extra}


def test_solution_option_transition_cost_and_multi_year_tco_render(planning_case, client):
    from decimal import Decimal

    actor, *_, action = planning_case
    solution = action.solution
    assessment = solution.assessment
    option = assessment.option
    m.PlanningSolutionOption.objects.filter(pk=option.pk).update(
        initial_cost=Decimal("1000.00"),
        migration_cost=Decimal("250.00"),
        retirement_cost=Decimal("150.00"),
        annual_running_cost=Decimal("500.00"),
    )
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(comparison_years=3)
    option.refresh_from_db()

    assert option.transition_cost == Decimal("400.00")
    assert option.total_cost_for_comparison(3) == Decimal("2900.00")

    client.force_login(actor)
    html = client.get(
        reverse("management:planning-value-detail", args=["solutions", solution.pk])
    ).content.decode()
    assert "Total cost (3 yr)" in html
    assert 'class="ui-table-scroll operational-table"' in html
    assert 'data-label="Migration / retirement"' in html
    assert 'data-label="Total cost (3 yr)"' in html


def test_editing_solution_or_option_in_approved_revision_redirects_with_error(planning_case, client):
    actor, *_, revision, action = planning_case
    solution = action.solution
    option = solution.selected_option
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    client.force_login(actor)

    sol_detail = reverse("management:planning-value-detail", args=["solutions", solution.pk])
    for kind, pk in (("solutions", solution.pk), ("options", option.pk)):
        resp = client.get(reverse("management:planning-value-edit", args=[kind, pk]), follow=True)
        assert [u.split("?")[0] for u, _ in resp.redirect_chain] == [sol_detail]
        assert [str(msg) for msg in resp.context["messages"]] == [
            "Return or revise the plan before editing its technical evidence."
        ]


def test_reopening_selected_solution_clears_selection_and_updates_pending_snapshot(planning_case):
    from governance.services.planning_value import solution_snapshot

    actor, *_, action = planning_case
    solution = action.solution
    option = solution.selected_option
    assert solution.state == "SELECTED"

    reopened = solutions.save_solution(actor, solution, {"high_risk": not solution.high_risk})
    reopened.refresh_from_db()
    assert reopened.state == "DRAFT"
    assert reopened.selected_option_id is None
    assert reopened.decision_reason == ""
    assert reopened.decided_by_id is None
    assert reopened.decided_at is None
    assert solution_snapshot(reopened) == {}

    api = APIClient()
    api.force_authenticate(actor)
    pending = api.get(f"/api/v1/management/planning/value/solutions/{reopened.pk}/pending/")
    assert pending.status_code == 200
    assert pending.json() == {"issues": ["Select an alternative."]}

    edited_opt = solutions.save_option(actor, option, {"description": "Updated after reopen"})
    assert edited_opt.description == "Updated after reopen"
