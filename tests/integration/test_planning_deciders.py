"""Planning deciders see what they decide, and planning rules show before the final step."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services.planning import create_plan_revision
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.frontend import has_control
from tests.support.pdca import approve

planning_case = planning_cases.planning_case
catalog_factory = compliance_cases.catalog_factory

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _revised(planning_case):
    """An approved plan with a PDCA improvement, and the draft revision that inherits it."""
    manager, approver, _, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    review = m.PlanningManagementReview.objects.create(
        period=revision.monitoring_periods.order_by("period_start").first(),
        action=action,
        analysis="Backlog grows every month",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Add capacity",
        updated_by=manager,
    )
    m.PlanningImprovement.objects.create(
        review=review,
        description="Automate the intake triage",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=20),
    )
    successor = create_plan_revision(revision.plan, manager)
    return manager, approver, need, revision, action, successor


def test_plan_deliberation_lists_differences_from_the_version_in_force(planning_case, client):
    _, approver, _, revision, action, successor = _revised(planning_case)
    m.PlanningAction.objects.filter(plan_revision=successor, predecessor_action=action).update(
        title="Reworked delivery", planned_start=action.planned_start + timedelta(days=7)
    )
    envelope = m.PlanningResourceEnvelope.objects.filter(plan_revision=successor).first()
    m.PlanningResourceEnvelope.objects.filter(pk=envelope.pk).update(
        available_person_days=envelope.available_person_days + 40
    )

    m.ICTPlanRevision.objects.filter(pk=successor.pk).update(state="APPRAISAL")  # submitted for deliberation
    client.force_login(approver)
    html = client.get(reverse("management:planning-plan-decide", args=[successor.pk])).content.decode()

    assert "What you are approving" in html
    assert f"Differences from revision {revision.revision} in force" in html
    # What changed in the action, old → new (R11-PLAN-03).
    from core.localization import format_date

    assert (
        f'<td data-label="Change">Changed</td><td data-label="Type">Action</td>'
        f'<td data-label="Item">{action.code} — Reworked delivery</td>'
        f'<td data-label="Details">Title: {action.title} → '
        f"Reworked delivery<br>Planned start: {format_date(action.planned_start)} → "
        f"{format_date(action.planned_start + timedelta(days=7))}</td>"
    ) in html
    assert (
        f'<td data-label="Change">Changed</td><td data-label="Type">Capacity</td>'
        f'<td data-label="Item">{envelope}</td>'
    ) in html
    assert f"revision={successor.pk}" in html
    assert "('facts'" not in html and "<lazy" not in html
    # Out of force, the compared version is no longer called in force.
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=None)
    html = client.get(reverse("management:planning-plan-decide", args=[successor.pk])).content.decode()
    assert f"Differences from revision {revision.revision}</h3>" in html


def test_inventory_deliberation_shows_the_needs_and_returns_to_its_version(planning_case, client):
    _, approver, _, foundation, need, _, _ = planning_case

    client.force_login(approver)
    response = client.get(reverse("management:planning-foundation-decide", args=[foundation.pk, "inventory"]))

    html = response.content.decode()
    assert "Accepted needs by position" in html
    assert ("Needs accepted", 1) in response.context["decision_summary"]["facts"]
    assert f"{need} · {need.unit.code} · score {need.weighted_score} · position 1" in html
    assert f"foundation={foundation.pk}" in response.context["cancel_url"]
    work_response = client.get(reverse("management:planning-foundation-decide", args=[foundation.pk, "work"]))
    work = work_response.content.decode()
    assert "What you are approving" in work and "('facts'" not in work and "<lazy" not in work
    facts = dict(work_response.context["decision_summary"]["facts"])
    assert facts["Start of work plan"] and facts["Planning team"]
    assert "Planning principles" in work


def test_improvement_proposal_decision_shows_the_proposal(planning_case, client):
    manager, _, _, _, _, successor = _revised(planning_case)
    proposal = m.PlanningImprovementProposal.objects.get(plan_revision=successor)

    client.force_login(manager)
    response = client.get(
        reverse("management:planning-content-edit", args=["improvement-proposal", successor.pk, proposal.pk])
    )

    html = response.content.decode()
    assert "What you are deciding" in html
    assert "Automate the intake triage" in html and "Backlog grows every month" in html
    assert response.context["form"].fields["action"].label == "Plan action that addresses the improvement"
    assert "('facts'" not in html and "<lazy" not in html


def test_a_decided_improvement_proposal_stays_decided_in_the_next_revision(planning_case, client):
    from governance.services import pdca

    manager, approver, _, _, action, successor = _revised(planning_case)
    clone = m.PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    proposal = m.PlanningImprovementProposal.objects.get(plan_revision=successor)
    proposal.disposition, proposal.rationale, proposal.action = "INCLUDE", "Capacity planned", clone
    proposal.save()
    approve(successor, manager, approver)

    third = create_plan_revision(successor.plan, manager)

    carried = m.PlanningImprovementProposal.objects.get(plan_revision=third)
    assert (carried.disposition, carried.rationale) == ("INCLUDE", "Capacity planned")
    assert carried.action == m.PlanningAction.objects.get(plan_revision=third, predecessor_action=clone)
    assert not any("Review the improvement" in str(issue) for issue in pdca.planning_issues(third))
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-content-edit", args=["improvement-proposal", third.pk, carried.pk])
    )
    facts = dict(response.context["decision_summary"]["facts"])
    assert facts[f"Decided in revision {successor.revision}"] == f"Include in plan · {clone.code}"


def test_open_collection_is_disabled_with_its_reason_before_the_work_plan_is_approved(planning_case, client):
    from governance.services.planning_workspace import cycle_url

    manager, _, cycle, foundation, _, _, _ = planning_case
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="PREPARATION_DRAFT")
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="DRAFT")

    client.force_login(manager)
    html = client.get(cycle_url(cycle, "needs", foundation=foundation)).content.decode()

    assert has_control(
        html, "Open collection", tag="button", disabled=None, **{"aria-describedby": "campaign-open-issue"}
    )
    assert "Submit the work plan and have it approved before opening the collection." in html


def test_procured_alternative_warns_that_the_solution_needs_complete_analysis(planning_case, client):
    manager, *_, action = planning_case
    create = reverse("management:planning-value-create", args=["options"]) + f"?solution={action.solution_id}"

    client.force_login(manager)
    form = client.get(create).context["form"]
    response = client.post(
        create,
        {
            **{name: form[name].value() or "" for name in form.fields},
            "title": "Buy a platform",
            "approach": "BUY",
            "description": "Market product",
            "expected_benefit": "Faster delivery",
            "risks": "Vendor lock-in",
            "initial_cost": "10",
            "annual_running_cost": "1",
            "migration_cost": "0",
            "retirement_cost": "0",
            "person_days": "5",
            "assumptions": "Quotes",
        },
        follow=True,
    )

    assert "Building, procuring or partnering requires a complete analysis" in str(form["approach"].help_text)
    assert "This approach requires a complete analysis" in response.content.decode()


def test_action_form_says_which_fields_the_submission_requires(planning_case, client):
    manager, *_, revision, action = planning_case

    client.force_login(manager)
    form = client.get(
        reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    ).context["form"]

    for name in ("execution_scope", "monitoring_method", "handover_requirements"):
        assert "Required to submit the plan." in str(form.fields[name].help_text)


def test_capacity_overcommitment_links_to_the_resource_table(planning_case, client):
    from governance.services.planning_workspace import cycle_url

    manager, _, cycle, _, _, revision, _ = planning_case
    m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).update(available_budget=0)

    client.force_login(manager)
    html = client.get(cycle_url(cycle, "plan", revision=revision, section="approvals")).content.decode()

    assert '#resource-position">Resolve budget or capacity overcommitments' in html
    assert (
        'id="resource-position"'
        in client.get(cycle_url(cycle, "plan", revision=revision, section="resources")).content.decode()
    )


def test_closing_the_period_lists_the_missing_pdca_analyses(
    planning_case, catalog_factory, client, user_factory
):
    from core.models import Role
    from tests.support.pdca import commitment_case

    manager, approver, revision, action, *_ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()

    client.force_login(manager)
    html = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).content.decode()
    link = (
        reverse("management:planning-review-create", args=[revision.pk, period.pk]) + f"?action={action.pk}"
    )

    assert "PDCA analyses still missing to close the period:" in html and link in html
    assert client.get(link).context["form"]["action"].value() == str(action.pk)

    # A reader outside the monitoring team sees what is missing, without links its review refuses.
    client.force_login(user_factory(role=Role.VIEWER))
    html = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).content.decode()
    assert "PDCA analyses still missing to close the period:" in html and action.title in html
    assert link not in html and client.get(link).status_code == 403


def test_owner_help_says_who_may_own_an_action(planning_case, client):
    manager, *_, revision, action = planning_case

    client.force_login(manager)
    form = client.get(
        reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    ).context["form"]

    assert "Only people who contribute to planning in the units of this cycle" in str(
        form.fields["owner"].help_text
    )


def test_solution_and_assessment_forms_offer_only_the_draft_revision(planning_case, client):
    manager, _, _, revision, action, successor = _revised(planning_case)
    solution = m.PlanningSolution.objects.get(plan_revision=successor, predecessor=action.solution)

    client.force_login(manager)
    solution_form = client.get(reverse("management:planning-value-create", args=["solutions"])).context[
        "form"
    ]
    assessment = client.get(
        reverse("management:planning-assessment-create", args=[successor.pk]) + f"?solution={solution.pk}"
    )
    blank = client.get(reverse("management:planning-assessment-create", args=[successor.pk])).context["form"]

    assert revision not in solution_form.fields["plan_revision"].queryset
    assert successor in solution_form.fields["plan_revision"].queryset
    # One help, about the solution (the generic one speaks of an action).
    assert solution_form.fields["needs"].description == "Select the accepted needs this solution answers."
    assert not solution_form.fields["needs"].help_text
    assert list(blank.fields["solution"].queryset) == [solution]
    assert assessment.context["cancel_url"] == reverse(
        "management:planning-value-detail", args=["solutions", solution.pk]
    )


def test_consolidated_plan_revision_hides_the_strategic_plan_field(planning_case, client):
    manager, *_, successor = _revised(planning_case)

    client.force_login(manager)
    form = client.get(
        reverse("management:planning-plan-revision-edit", args=[successor.plan_id, successor.pk])
    ).context["form"]

    assert form.fields["strategic_plan_revision"].widget.is_hidden


def test_approved_plan_overview_names_late_reports_and_explains_both_revision_paths(planning_case, client):
    import re

    from governance.services.planning_workspace import cycle_url

    manager, approver, cycle, _, _, revision, _ = planning_case
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
        period_start=timezone.localdate() - timedelta(days=60),
        due_date=timezone.localdate() - timedelta(days=1),
    )
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(code=cycle.code)

    client.force_login(manager)
    html = client.get(cycle_url(cycle, "overview", revision=revision)).content.decode()

    assert "monitoring report is late:" in html or "monitoring reports are late:" in html
    detail = reverse("management:planning-monitoring-detail", args=[period.pk])
    assert html.count(f'href="{detail}?') == 1
    # The first report is already visible, without a second "next actions" panel pointing at it.
    assert 'id="planning-open-monitoring"' in html
    assert 'href="#planning-open-monitoring"' not in html
    # The overdue period shows its dates, state, deadline and the link to its monitoring.
    row = re.search(r'<div class="version-row version-row-danger">(.*?)\n\s*</div>', html, re.S)
    assert row is not None
    assert "<strong>Late</strong>" in row[1] and "deadline" in row[1]
    assert f'href="{detail}?' in row[1] and "Open monitoring" in row[1]
    assert "only the plan content goes back to deliberation" in html
    assert "a new needs collection and then the plans" in html
    trail = html.split('class="management-breadcrumbs"')[1].split("</nav>")[0]
    assert trail.count(cycle.code) == 1
    assert f"{cycle.code} · " not in html.split('class="page-header-eyebrow">')[1].split("</span>")[0]


def test_revision_differences_list_added_and_removed_items_and_a_first_version(planning_case):
    from governance.services.planning_workspace import revision_differences

    manager, _, _, revision, action, successor = _revised(planning_case)
    envelope = m.PlanningResourceEnvelope.objects.get(plan_revision=successor)
    # Moving the envelope to another year removes the old capacity and adds a new one.
    m.PlanningResourceEnvelope.objects.filter(pk=envelope.pk).update(fiscal_year=envelope.fiscal_year + 1)
    envelope.refresh_from_db()
    previous = m.PlanningResourceEnvelope.objects.get(plan_revision=revision)

    rows = [row[:3] for row in revision_differences(successor, manager)]
    first = [row[:3] for row in revision_differences(revision, manager)]

    assert ("Added", "Capacity", str(envelope)) in rows
    assert ("Removed", "Capacity", str(previous)) in rows
    assert not any(kind in {"Action", "Goal", "Budget item"} for _, kind, _ in rows)
    # Goals and budget items too (R10-PLAN-03).
    goal = m.PlanningGoal.objects.filter(plan_revision=successor).first()
    m.PlanningGoal.objects.filter(pk=goal.pk).update(title="Reworked goal")
    goal.refresh_from_db()
    item = m.PlanningBudgetItem.objects.filter(plan_revision=successor).first()
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(fiscal_year=item.fiscal_year + 1)
    item.refresh_from_db()
    rows = [row[:3] for row in revision_differences(successor, manager)]
    assert ("Changed", "Goal", str(goal)) in rows
    assert ("Added", "Budget item", str(item)) in rows
    assert sum(kind == "Budget item" for _, kind, _ in rows) == 2
    assert ("Added", "Action", str(action)) in first
    assert {change for change, _, _ in first} == {"Added"}


def test_breadcrumb_keeps_a_same_label_parent_that_links_elsewhere(planning_case):
    from types import SimpleNamespace

    from governance.templatetags.igovmanager import management_breadcrumbs

    _, _, cycle, *_ = planning_case
    parent = {
        "label": "Cycle",
        "label_source": "cycle.code",
        "skip_if_missing": True,
        "url_name": "management:planning-cycle-detail",
        "url_arg_sources": ("cycle.pk",),
    }
    current = {"label": "Plan", "label_source": "plan.code", "current": True}
    context = {
        "management_navigation": {"breadcrumbs": [parent, current]},
        "cycle": cycle,
        "plan": SimpleNamespace(code=cycle.code),
        "request": SimpleNamespace(path="/manage/management/strategy/plans/other/"),
    }

    linked = management_breadcrumbs(context)["breadcrumbs"]
    context["management_navigation"]["breadcrumbs"] = [
        {key: value for key, value in parent.items() if not key.startswith("url")},
        current,
    ]
    unlinked = management_breadcrumbs(context)["breadcrumbs"]

    assert [str(item["label"]) for item in linked] == [cycle.code, cycle.code]
    assert [str(item["label"]) for item in unlinked] == [cycle.code]


def test_pending_improvement_inherited_by_the_revision_shows_its_deadline(planning_case, client):
    from django.utils.formats import date_format

    manager, _, _, _, _, successor = _revised(planning_case)
    improvement = m.PlanningImprovementProposal.objects.get(plan_revision=successor).improvement

    client.force_login(manager)
    html = client.get(reverse("management:planning-pdca", args=[successor.pk])).content.decode()

    assert improvement.due_date
    assert f"· deadline {date_format(improvement.due_date, 'SHORT_DATE_FORMAT')}" in html
    # Once decided it is no longer listed to re-evaluate (R8-PLAN-04).
    heading = "Pending of the previous review to re-evaluate"
    assert heading in html
    m.PlanningImprovementProposal.objects.filter(plan_revision=successor).update(disposition="DISMISS")
    html = client.get(reverse("management:planning-pdca", args=[successor.pk])).content.decode()
    assert heading not in html


def test_a_revised_action_and_its_predecessor_explain_the_gate_once(planning_case):
    from django.core.exceptions import ValidationError

    from governance.services.pdca import require_actions

    manager, approver, *_ = planning_case
    _, _, _, _, action, successor = _revised(planning_case)
    clone = m.PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    both = m.PlanningAction.objects.filter(pk__in=[action.pk, clone.pk])
    early = action.planned_start - timedelta(days=1)

    def reasons():
        with pytest.raises(ValidationError) as refused:
            require_actions(both, on_date=early)
        return refused.value.messages

    # A draft revision's copy is not in force: the approved action's reason is the one shown.
    drafted = reasons()
    assert len(drafted) == 1 and "starts on" in drafted[0]
    m.PlanningImprovementProposal.objects.filter(plan_revision=successor).update(
        disposition="DEFER", rationale="Next cycle"
    )
    approve(successor, manager, approver)
    successor.refresh_from_db()
    assert successor.state == "APPROVED"
    approved = reasons()
    assert len(approved) == 1 and "starts on" in approved[0]


def test_activity_start_names_the_window_once_when_linked_to_an_action_and_its_draft_copy(
    planning_case, unit
):
    from datetime import timedelta

    from django.core.exceptions import ValidationError
    from django.utils import timezone

    from work.execution import require_task_start
    from work.models import PlanningActionTaskLink
    from work.services import create_task

    manager, approver, *_ = planning_case
    _, _, _, _, action, successor = _revised(planning_case)
    clone = m.PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    ahead = timezone.localdate() + timedelta(days=30)
    both = m.PlanningAction.objects.filter(pk__in=[action.pk, clone.pk])
    both.update(planned_start=ahead, planned_end=ahead + timedelta(days=30))
    task = create_task(actor=manager, title="Ahead", assignee=manager, unit=unit)
    for linked in (action, clone):
        PlanningActionTaskLink.objects.create(action=linked, task=task, kind="EXECUTION", created_by=manager)
    with pytest.raises(ValidationError) as refused:
        require_task_start(task)
    assert len(refused.value.messages) == 1
    assert "starts on" in refused.value.messages[0] or "outside its planned" in refused.value.messages[0]


@pytest.mark.parametrize("changed", [False, True])
def test_revision_inherits_a_solution_choice_only_while_its_content_is_unchanged(planning_case, changed):
    from core.models import AuditEvent
    from governance.services.planning_solutions import plan_issues

    manager, approver, _, _, need, revision, action = planning_case
    approve(revision, manager, approver)
    if changed:
        m.PlanningNeed.objects.filter(pk=need.pk).update(description="A different need since the choice")

    successor = create_plan_revision(revision.plan, manager)

    clone = m.PlanningSolution.objects.get(plan_revision=successor, predecessor=action.solution)
    inherited = AuditEvent.objects.filter(
        object_id=str(clone.pk), action="WORKFLOW_SOLUTION_SELECTION_INHERITED"
    ).exists()
    pending = " ".join(str(issue) for issue in plan_issues(successor))
    if changed:
        assert clone.state == "DRAFT" and clone.assessment.state == "DRAFT" and not inherited
        assert f"Select solution {clone.code} with a documented decision." in pending
    else:
        assert clone.state == "SELECTED" and clone.assessment.state == "COMPLETE" and inherited
        assert clone.selected_option.solution_id == clone.pk
        assert "Select solution" not in pending


def test_revision_differences_name_the_links_an_action_gains_and_loses(planning_case, user_factory):
    from governance.services.planning_workspace import revision_differences

    action = planning_case[6]
    supplier = m.Supplier.objects.create(legal_name="Link supplier")
    kept, dropped, gained = (
        m.Contract.objects.create(
            number=number, year=2026, object="o", supplier=supplier, unit=action.execution_unit
        )
        for number in ("LNK-KEPT", "LNK-OLD", "LNK-NEW")
    )
    action.contracts.add(kept, dropped)
    manager, _, _, revision, action, successor = _revised(planning_case)
    copy = m.PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    copy.contracts.set([kept, gained])

    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=action.execution_unit)
    RoleAssignment.objects.create(user=reader, role=Role.CONTRACT_MANAGER, unit=action.execution_unit)
    planning_cases.add_team_member(revision.plan.cycle, reader)
    rows = revision_differences(successor, reader)

    row = next(row for row in rows if row[1] == "Action" and row[2] == str(copy))
    assert row[0] == "Changed"
    assert row[3] == [f"Contracts: added {gained}; removed {dropped}"]
    # Links the reader may not read are not named.
    planner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=action.execution_unit)
    planning_cases.add_team_member(revision.plan.cycle, planner)
    assert not any(row[1] == "Action" for row in revision_differences(successor, planner))


@pytest.mark.parametrize("case", ["first", "added", "removed"])
def test_revision_project_differences_respect_action_visibility(
    planning_case, user_factory, other_unit, case
):
    from governance.services.planning_access import can_view_cycle
    from governance.services.planning_workspace import revision_differences
    from work.models import PlanningActionProjectLink, Project
    from work.permissions import project_queryset_for_user

    manager, _, cycle, _, _, revision, action = planning_case
    compared = revision
    if case != "first":
        manager, _, _, revision, action, compared = _revised(planning_case)
        if case == "added":
            action = m.PlanningAction.objects.get(plan_revision=compared, predecessor_action=action)
    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=action.execution_unit)
    project = Project(
        code="VISIBLE-PROJECT",
        title="Visible project",
        unit=action.execution_unit,
        manager=reader,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        created_by=manager,
        updated_by=manager,
    )
    Project.objects.bulk_create([project])
    PlanningActionProjectLink.objects.bulk_create(
        [PlanningActionProjectLink(action=action, project=project, created_by=manager)]
    )
    assert not can_view_cycle(reader, cycle, restricted=True)
    assert project_queryset_for_user(reader).filter(pk=project.pk).exists()
    expected = ("Removed" if case == "removed" else "Added", "Project", f"{action.code} · {project}", [])

    # Ordinary links remain visible to a reader of both records.
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="INTERNAL")
    assert expected in revision_differences(compared, reader)

    # Project access alone must not expose the restricted action or its association.
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    assert not any(row[1] == "Project" for row in revision_differences(compared, reader))

    planning_cases.add_team_member(cycle, reader)
    assert can_view_cycle(reader, cycle, restricted=True)
    assert expected in revision_differences(compared, reader)

    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    planning_cases.add_team_member(cycle, outsider)
    assert can_view_cycle(outsider, cycle, restricted=True)
    assert not project_queryset_for_user(outsider).filter(pk=project.pk).exists()
    assert not any(row[1] == "Project" for row in revision_differences(compared, outsider))
