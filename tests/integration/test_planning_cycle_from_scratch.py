import re
from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.models import Role, RoleAssignment
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    PerformanceIndicator,
    PlanningAction,
    PlanningDemand,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGuidingDocument,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeedCampaign,
    PlanningPrinciple,
    PlanningSolution,
    PlanningSolutionAssessment,
    PlanningSolutionOption,
)
from governance.services.planning import (
    decide_plan_revision,
    decide_work_plan,
    submit_plan_revision,
    submit_work_plan,
)
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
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
    # A plan not yet approved is registered elsewhere: the picker says where (R5-PLAN-04).
    link = f'<a href="{reverse("management:guiding-document-create")}">Guiding documents</a>'
    assert f"Not listed? Register and approve it in {link}." in picker.content.decode()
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
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    html = client.get(edit).content.decode()
    assert "Pending items for submission" in html
    issue = f"Define monitoring and evaluation for action {action.code}."
    assert re.search(rf'<a href="{re.escape(edit)}[^"]*">{re.escape(issue)}</a>', html)


def _build_alternative(solution):
    return PlanningSolutionOption.objects.create(
        solution=solution,
        title="Build in house",
        approach="BUILD",
        description="New component",
        expected_benefit="Availability",
        risks="Delivery risk",
        person_days=5,
        assumptions="Team available",
    )


@pytest.mark.django_db
def test_solution_form_requires_complete_analysis_when_lowering_the_depth(client, planning_case):
    manager, *_, action = planning_case
    solution = action.solution
    _build_alternative(solution)
    PlanningSolution.objects.filter(pk=solution.pk).update(
        analysis_level="COMPLETE", state="DRAFT", selected_option=None
    )
    client.force_login(manager)
    url = reverse("management:planning-value-edit", args=["solutions", solution.pk])
    payload = _payload(client.get(url).context["form"]) | {"analysis_level": "SIMPLIFIED"}
    response = client.post(url, payload)
    assert response.status_code == 200
    assert "require complete analysis" in " ".join(response.context["form"].errors["analysis_level"])


@pytest.mark.django_db
def test_selected_simplified_solution_that_compared_a_build_alternative_still_saves(client, planning_case):
    manager, *_, action = planning_case
    solution = action.solution
    _build_alternative(solution)
    assert (solution.state, solution.analysis_level, solution.selected_option.approach) == (
        "SELECTED",
        "SIMPLIFIED",
        "NO_CHANGE",
    )
    client.force_login(manager)
    url = reverse("management:planning-value-edit", args=["solutions", solution.pk])
    payload = _payload(client.get(url).context["form"]) | {"reconciliation": "Budgets now include support."}
    assert client.post(url, payload).status_code == 302
    solution.refresh_from_db()
    assert (solution.reconciliation, solution.state) == ("Budgets now include support.", "SELECTED")


@pytest.mark.django_db
def test_consolidation_refusal_links_to_creating_the_target_scenario(client, planning_case):
    manager, *_, action = planning_case
    solution = action.solution
    option = _build_alternative(solution)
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
    scenario = reverse("management:architecture-create", args=["scenarios"])
    assert re.search(
        rf'<a href="{re.escape(scenario)}\?plan_revision=[^"]+">Create the target scenario</a>', html
    )


@pytest.mark.django_db
def test_empty_goal_and_indicator_pickers_explain_the_filter(client, tactical_case, unit):
    manager, _strategic, tactical = tactical_case
    # Other worlds of this module may hold tactical indicators: none of the catalog fits here.
    PerformanceIndicator.objects.update(active=False)
    _login(client, manager)
    goal = client.get(reverse("management:planning-content-create", args=["goal", tactical.pk]))
    html = goal.content.decode()
    assert "Only tactical objectives of this revision are offered, and it has none yet." in html
    create = reverse("management:planning-content-create", args=["tactical-objective", tactical.pk])
    assert f'<a href="{create}">Add tactical objective</a>' in html
    indicator = client.get(reverse("management:planning-content-create", args=["indicator", tactical.pk]))
    html = indicator.content.decode()
    assert "No catalog indicator fits this plan" in html
    # The commitment's empty objective pickers say why, as the goal's does (PLAN-04).
    assert "Only tactical objectives of this revision are offered, and it has none yet." in html
    assert "Only operational objectives of this revision are offered" in html
    create = reverse("management:planning-content-create", args=["operational-objective", tactical.pk])
    assert f'<a href="{create}">Add operational objective</a>' in html
    create = reverse("management:indicator-create")
    assert re.search(
        rf'<a href="{re.escape(create)}\?unit={unit.pk}&amp;management_level=TACTICAL">'
        rf"Create a tactical indicator for {re.escape(unit.name)}</a>",
        html,
    )


@pytest.mark.django_db
def test_indicator_without_a_scope_link_reports_a_field_error():
    indicator = PerformanceIndicator(code="NO-SCOPE", name="Without scope")
    with pytest.raises(ValidationError) as refused:
        indicator.full_clean()
    assert "Link the indicator to exactly one" in " ".join(refused.value.message_dict["objective"])
    assert "indicator_exactly_one_scope" not in str(refused.value)


@pytest.mark.django_db
def test_analysis_waits_for_an_open_period_and_the_closing_says_so(client, planning_case):
    manager, *_, revision, _action = planning_case
    today = timezone.localdate()
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state=ICTPlanRevisionState.APPROVED, start_date=today - timedelta(days=90)
    )
    revision.refresh_from_db()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today - timedelta(days=60),
        period_end=today - timedelta(days=1),
        due_date=today + timedelta(days=15),
    )
    client.force_login(manager)
    page = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).content.decode()
    assert "Record the PDCA analysis before submitting; it cannot be changed afterwards." in page
    assert reverse("management:planning-pdca", args=[revision.pk]) + f"?period={period.pk}" in page
    # Once the analysis is recorded, the reminder goes (R3-PLAN-10).
    from governance.models import PlanningManagementReview

    PlanningManagementReview.objects.create(
        period=period,
        action=_action,
        analysis="On track",
        has_deviation=False,
        disposition="KEEP",
        rationale="Results as planned",
        updated_by=manager,
    )
    page = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).content.decode()
    assert "Record the PDCA analysis before submitting" not in page

    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    response = client.get(reverse("management:planning-review-create", args=[revision.pk, period.pk]))
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("management:planning-pdca", args=[revision.pk]))
    assert "The analysis of this period is unchangeable." in [
        str(m) for m in get_messages(response.wsgi_request)
    ]


@pytest.mark.django_db
def test_returned_plan_shows_its_reason_in_the_overview_and_review(client, planning_case):
    manager, approver, cycle, _foundation, _need, revision, _action = planning_case
    submit_plan_revision(revision, manager, approver)
    revision.refresh_from_db()
    decide_plan_revision(
        revision,
        approver,
        **(_decision("RET-PLAN") | {"outcome": "RETURNED", "opinion": "Detail the cost of the action."}),
        expected_state=revision.state,
    )
    client.force_login(manager)
    url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    overview = client.get(url, {"tab": "overview", "revision": str(revision.pk)}).content.decode()
    assert "Last return:" in overview and "Detail the cost of the action." in overview
    review = client.get(url, {"tab": "plan", "section": "approvals", "revision": str(revision.pk)})
    html = review.content.decode()
    assert html.index("Last return:") < html.index(
        reverse("management:planning-plan-submit", args=[revision.pk])
    )


@pytest.mark.django_db
def test_returned_work_plan_tells_readers_who_submits_it_again(client, user_factory):
    manager = user_factory(superuser=True, username="return.manager")
    approver = user_factory(superuser=True, username="return.approver")
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="RET")
    foundation = _draft_foundation(cycle, manager)
    _institutional_context(foundation, manager, approver)
    submit_work_plan(foundation, manager, approver)
    decide_work_plan(
        foundation,
        approver,
        **(_decision("RET-WORK") | {"outcome": "RETURNED", "opinion": "Detail the schedule."}),
    )
    _login(client, user_factory(role=Role.VIEWER))
    url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    html = client.get(url, {"tab": "preparation"}).content.decode()
    assert "Returned for adjustment — waiting for a new submission by return.manager." in html
    assert "Approval completed or reused." not in html
    assert "Detail the schedule." in client.get(url, {"tab": "overview"}).content.decode()


@pytest.mark.django_db
def test_coordinator_proposing_to_a_draft_campaign_is_told_to_open_it(client, planning_case):
    from tests.support.planning_value import demand

    manager, _, cycle, foundation, need, _, _ = planning_case
    item = demand(manager, need.unit, title="Shared storage")
    PlanningDemand.objects.filter(pk=item.pk).update(triage="PLANNING")
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="DRAFT")
    client.force_login(manager)
    html = client.get(reverse("management:planning-value-command", args=[item.pk, "adopt"])).content.decode()
    assert f"The collection of your cycle {cycle.code} is a draft: open the collection." in html
    assert "Ask the coordination" not in html
    assert reverse("management:planning-cycle-detail", args=[cycle.pk]) + "?tab=needs" in html


@pytest.mark.locale("pt-br")
def test_time_limit_and_titles_mid_sentence_render_in_portuguese():
    from django.template import Context, Template

    html = Template(
        '{% load i18n igovmanager %}{{ 40 }}{% translate "% · time limit" %} · {% translate "Add" %} {{ swot|lowerfirst }}'
    ).render(Context({"swot": gettext("SWOT analysis")}))
    assert html == "40% · prazo · Adicionar análise SWOT"


@pytest.mark.django_db
def test_organizational_plan_draft_says_it_needs_an_objective(client, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.owner")
    today = timezone.localdate()
    document = GuidingDocument.objects.create(
        code="PEI-NEXT",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=owner,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Institutional plan",
        summary="Institutional direction.",
        issuer="Senior management",
        reference="PEI-NEXT-R1",
        jurisdiction="Institutional",
        approval_body=GovernanceBody.objects.create(code="PEI-BOARD", name="Board", mandate="Approve plans."),
        published_on=today,
        effective_from=today,
        effective_to=today + timedelta(days=1000),
        next_review=today + timedelta(days=365),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-next",
        created_by=owner,
    )
    _login(client, owner)
    html = client.get(reverse("management:guiding-document-detail", args=[document.pk])).content.decode()
    assert "List at least one organizational goal before submitting the organizational plan." in html
    assert reverse("management:institutional-objective-create", args=[revision.pk]) in html


@pytest.mark.django_db
def test_tactical_plan_details_the_solution_chosen_in_the_strategic_plan(client, tactical_case):
    from core.models import AuditEvent
    from governance.services import planning_solutions
    from governance.services.audit_presentation import action_label

    manager, strategic, tactical = tactical_case
    chosen = PlanningSolution.objects.get(plan_revision=strategic)
    _login(client, manager)
    page = client.get(reverse("management:planning-value-detail", args=["solutions", chosen.pk]))
    assert "Detail in the tactical plan" in page.content.decode()

    response = client.post(
        reverse("management:planning-solution-derive", args=[chosen.pk]), {"revision": str(tactical.pk)}
    )
    derived = PlanningSolution.objects.get(plan_revision=tactical)
    assert response["Location"].startswith(
        reverse("management:planning-value-detail", args=["solutions", derived.pk])
    )
    # Unchanged content keeps the consolidated assessment and the choice, as a revision copy does.
    assert (derived.plan_revision_id, derived.state) == (tactical.pk, "SELECTED")
    assert derived.selected_option.title == chosen.selected_option.title
    assert set(derived.needs.all()) == set(chosen.needs.all())
    assert PlanningSolutionAssessment.objects.get(solution=derived).state == "COMPLETE"
    event = AuditEvent.objects.get(object_id=str(derived.pk), action="WORKFLOW_SOLUTION_DERIVED")
    assert event.metadata == {"from_solution": str(chosen.pk), "from_revision": strategic.revision}
    assert action_label(event.action) == "Solution detailed from the strategic plan"
    with pytest.raises(ValidationError):
        planning_solutions.derive_from_strategic(manager, chosen, tactical)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_detailing_a_strategic_solution_takes_its_locks_in_canonical_order(tactical_case):
    from governance.services import planning_solutions
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # The autouse canonical_lock_order guard fails on an advisory lock taken out of order; the
    # revision row comes after the graph lock its audit event needs, as plan decisions take them.
    manager, strategic, tactical = tactical_case
    chosen = PlanningSolution.objects.get(plan_revision=strategic)
    with advisory_lock_before_rows("governance_ictplanrevision", GRAPH_LOCK):
        derived = planning_solutions.derive_from_strategic(manager, chosen, tactical)
    assert derived.state == "SELECTED"


@pytest.mark.django_db
def test_cycle_form_asks_for_the_appraisal_committee_when_the_cycle_is_created(planning_case):
    from governance.forms import PlanningCycleForm

    cycle = planning_case[2]
    assert PlanningCycleForm().fields["appraisal_body"].required
    # Editing an older cycle does not force it: the plan submission says when it is missing.
    assert not PlanningCycleForm(instance=cycle).fields["appraisal_body"].required


@pytest.mark.django_db
def test_first_draft_is_no_revision_and_a_later_one_asks_for_confirmation(client, planning_case):
    manager, approver, *_, revision, _action = planning_case
    plan = revision.plan
    client.force_login(manager)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.DISCARDED)
    later = client.get(reverse("management:planning-plan-revision-create", args=[plan.pk])).text
    assert f'data-confirm="Open a new revision of {plan.code}?"' in later
    assert "While it is open no other revision of the plan can be started" in later
    assert "with a copy of all of its content" not in later

    # The plan's first draft (PLAN-12): no revision wording, no confirmation.
    plan = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="FD").plans.get()
    first = client.get(reverse("management:planning-plan-revision-create", args=[plan.pk])).text
    assert f"First draft of {plan.code}" in first
    # The breadcrumb names the page as its title does (R4-PLAN-07).
    assert "New revision of the plan" not in first
    assert "data-confirm" not in first.split('class="panel form-panel"')[1].split("</form>")[0]
    assert "no other revision of the plan" not in first


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_plan_content_and_submission_lock_the_task_graph_before_the_revision(planning_case):
    from governance.services.planning_solutions import save_action
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    manager, approver, *_, revision, action = planning_case
    # The plan revision is a task source whose save takes the graph lock: content edits and the
    # submission take it before the revision row, as plan decisions do.
    with (
        advisory_lock_before_rows("governance_ictplanrevision", GRAPH_LOCK),
        advisory_lock_before_rows("governance_planningaction", GRAPH_LOCK),
    ):
        save_action(manager, action, {"execution_scope": "Deliver the service catalog to every unit."})
        submit_plan_revision(revision, manager, approver)


@pytest.mark.django_db
def test_tactical_solutions_offer_the_strategic_choices_to_detail_here(client, tactical_case):
    from governance.services.planning_workspace import cycle_url

    manager, strategic, tactical = tactical_case
    chosen = PlanningSolution.objects.get(plan_revision=strategic)
    _login(client, manager)
    solutions = cycle_url(tactical.plan.cycle, "plan", revision=tactical, section="solutions")
    html = client.get(solutions).content.decode()
    assert "Solutions chosen in the strategic plan" in html
    derive = reverse("management:planning-solution-derive", args=[chosen.pk])
    assert re.search(rf'action="{re.escape(derive)}[^"]*">.*?value="{tactical.pk}"', html, re.S)
    # The action's empty solution picker points to that list.
    action = client.get(reverse("management:planning-content-create", args=["action", tactical.pk]))
    (hint,) = re.findall(r'id="id_solution_helptext">(.*?)</div>', action.content.decode(), re.S)
    # The explanation goes beside the submission mark, not instead of it.
    assert "Required to submit the plan." in hint and "detail here one the strategic plan chose" in hint
    assert f'<a href="{solutions}">Solutions and goals</a>' in action.content.decode().replace("&amp;", "&")

    # Its needs are included by detailing it here, so their pending destination leads there (R7-PLAN-05).
    from governance.services.planning import plan_content_issues

    def destinations():
        codes = {need.code for need in chosen.needs.all()}
        return {
            (issue.section, issue.anchor)
            for issue in plan_content_issues(tactical)
            if issue.startswith("Define the destination of the need") and any(code in issue for code in codes)
        }

    assert destinations() == {("solutions", "strategic-solutions")}

    client.post(derive, {"revision": str(tactical.pk)})

    assert "Solutions chosen in the strategic plan" not in client.get(solutions).content.decode()
    assert destinations() <= {("actions", None)}
    # Breaking the detail down: its single strategic macro-action comes chosen (R7-PLAN-05).
    (macro,) = PlanningAction.objects.filter(plan_revision=strategic, solution=chosen)
    derived = PlanningSolution.objects.get(plan_revision=tactical)
    form = client.get(
        reverse("management:planning-content-create", args=["action", tactical.pk]), {"solution": derived.pk}
    ).context["form"]
    assert form.initial["strategic_action"] == macro.pk
    # ...and the objective of its goals, with its single goal (R9-PLAN-05).
    (goal,) = derived.goals.all()
    assert form.initial["alignment_objective"] == f"STRATEGIC:{goal.strategic_objective_id}"
    assert form.initial["goal"] == goal.pk

    # Its suggested dates fall inside the macro-action's window, and dates outside it are refused on
    # the field (R10-PLAN-01).
    from core.localization import localized_date

    PlanningAction.objects.filter(pk=macro.pk).update(
        planned_start=tactical.start_date + timedelta(days=30),
        planned_end=tactical.end_date - timedelta(days=30),
    )
    macro.refresh_from_db()
    create = reverse("management:planning-content-create", args=["action", tactical.pk])
    form = client.get(create, {"solution": derived.pk}).context["form"]
    assert (form.initial["planned_start"], form.initial["planned_end"]) == (
        macro.planned_start,
        macro.planned_end,
    )
    assert f"Within the window of strategic action {macro.code}." in str(
        form.fields["planned_start"].help_text
    )
    response = client.post(
        f"{create}?solution={derived.pk}",
        _payload(form)
        | {"code": "AT-01", "title": "Detail", "description": "Detail", "planned_start": tactical.start_date},
    )
    window = f"Strategic action {macro.code} runs from {localized_date(macro.planned_start)} to "
    assert response.context["form"].errors["planned_start"] == [
        f"{window}{localized_date(macro.planned_end)}."
    ]
    assert "planned_end" not in response.context["form"].errors


@pytest.mark.django_db
def test_forms_mark_what_the_plan_submission_requires_before_saving(client, planning_case):
    from governance.models import RiskPolicy

    manager, *_, revision, _action = planning_case
    client.force_login(manager)

    def page(kind):
        return client.get(reverse("management:planning-content-create", args=[kind, revision.pk]))

    action = page("action").context["form"]
    for name in ("solution", "goal", "execution_scope"):
        assert "Required to submit the plan." in str(action.fields[name].help_text)
    from governance.models import LEVELS, level_rank

    policy = RiskPolicy.current()
    floor = min(level_rank(policy.escalation_level), level_rank(policy.capacity_level) + 1)
    risk = page("risk")
    assert (
        f"Required to submit the plan when the risk level reaches {LEVELS[floor].label}."
        == risk.context["form"].fields["linked_risk"].help_text
    )
    # The corporate risk is no longer tucked in the collapsed optional section.
    main = risk.context["form_sections"][0]["fields"]
    assert "linked_risk" in [field.name for field in main]
    budget = page("budget").context["form"]
    assert "Required to submit the plan." in str(budget.fields["expense_nature"].help_text)
    objective = page("objective")
    assert [str(issue) for issue in objective.context["submission_issues"]] == [
        "Required to submit the plan: derive the objective from at least one organizational objective "
        "(Link organizational goal, once saved).",
        "Required to submit the plan: commit at least one indicator to the objective "
        "(New indicator in Strategy, once saved).",
    ]


@pytest.mark.django_db
def test_approved_strategy_leads_to_its_tactical_drafts(client, tactical_case):
    from governance.models import ICTPlan

    manager, strategic, tactical = tactical_case
    ICTPlan.objects.filter(pk=strategic.plan_id).update(current_revision=strategic)
    _login(client, manager)
    overview = client.get(
        reverse("management:planning-strategy-detail", args=[strategic.plan_id]),
        {"tab": "overview", "revision": str(strategic.pk)},
    ).content.decode()
    assert "The strategic plan is approved: continue with the tactical plans that detail it." in overview
    target = reverse("management:planning-tactical-detail", args=[tactical.plan_id])
    assert re.search(rf'href="{re.escape(target)}[^"]*">Open the draft of {tactical.plan.code}</a>', overview)

    # Without a draft, the button opens one instead of a plan tab with nothing to show (R4-PLAN-07).
    ICTPlanRevision.objects.filter(pk=tactical.pk).update(state=ICTPlanRevisionState.DISCARDED)
    overview = client.get(
        reverse("management:planning-strategy-detail", args=[strategic.plan_id]),
        {"tab": "overview", "revision": str(strategic.pk)},
    ).content.decode()
    create = reverse("management:planning-plan-revision-create", args=[tactical.plan_id])
    assert re.search(rf'href="{re.escape(create)}[^"]*">Draft {tactical.plan.code}</a>', overview)


@pytest.mark.django_db
def test_forms_give_one_help_per_field_and_name_each_solution_copy_by_revision(client, tactical_case):
    from governance.models import PlanningSolution

    manager, strategic, tactical = tactical_case
    _login(client, manager)
    objective = client.get(
        reverse("management:planning-content-create", args=["objective", strategic.pk]), {"mode": "new"}
    ).context["form"]
    # One help each (R4-PLAN-07).
    assert (objective.fields["new_unit"].description, objective.fields["target_description"].help_text) == (
        "",
        "",
    )
    ICTPlanRevision.objects.filter(pk=strategic.pk).update(state=ICTPlanRevisionState.DRAFT)
    solution = PlanningSolution.objects.get(plan_revision=strategic)
    options = client.get(
        reverse("management:planning-value-create", args=["options"]), {"solution": solution.pk}
    ).context["form"]
    assert [label for value, label in options.fields["solution"].choices if value] == [
        f"{solution} · {strategic}"
    ]


@pytest.mark.django_db
def test_demand_form_names_organizational_objectives_by_title(client, planning_case):
    from governance.models import InstitutionalObjectiveVersion

    manager, *_ = planning_case
    client.force_login(manager)
    form = client.get(reverse("management:planning-value-create", args=["needs"])).context["form"]
    field = form.fields["institutional_objective"]
    version = InstitutionalObjectiveVersion.objects.filter(objective__in=field.queryset).first()
    assert field.label_from_instance(version.objective) == f"{version.objective.code} — {version.title}"


@pytest.mark.django_db
def test_annual_review_refuses_while_any_plan_revision_is_in_progress(client, tactical_case):
    manager, _strategic, tactical = tactical_case
    cycle = tactical.plan.cycle
    foundations = cycle.foundation_revisions.count()
    _login(client, manager)
    annual = reverse("management:planning-clone-annual", args=[cycle.pk])
    today = timezone.localdate()
    # Save is disabled while the tactical draft is open; a POST anyway is refused with the same message,
    # even when the review would not open that plan's draft (R10-PLAN-03).
    page = client.post(annual, {"starts_on": today, "ends_on": today + timedelta(days=30)}).content.decode()
    assert (
        f"Revision {tactical.revision} of {tactical.plan.code} is in progress: "
        "approve or discard it before the annual review."
    ) in page
    assert cycle.foundation_revisions.count() == foundations
