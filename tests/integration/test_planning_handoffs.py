"""Planning hand-offs: whoever acts next on a demand, project link, collection or improvement is told."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, Role
from governance import models as m
from governance.services import pdca
from governance.services import planning_value as value
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.pdca import approve, commitment_case
from tests.support.planning_value import demand

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _planners(cycle, user_factory):
    """A cycle team planner and an off-team one; both hold planning management everywhere."""
    team, off_team = user_factory(role=Role.GOVERNANCE_MANAGER), user_factory(role=Role.GOVERNANCE_MANAGER)
    planning_cases.add_team_member(cycle, team)
    return team, off_team


def test_referred_demand_is_internal_and_reaches_its_triage(planning_case, user_factory):
    _, _, cycle, _, need, _, _ = planning_case
    team, off_team = _planners(cycle, user_factory)
    referrer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)
    improvement = m.ServiceImprovement.objects.create(
        title="Reduce delays",
        owner=referrer,
        unit=need.unit,
        source_key="handoff-referral",
        expected_result="Timely access",
        due_date=timezone.localdate(),
    )

    item = value.refer_source(referrer, "improvement", improvement.pk)

    assert item.visibility == "INTERNAL"
    # The managers of the cycle covering the unit see the demand and are told it awaits their triage.
    assert value.visible_demands(off_team).filter(pk=item.pk).exists()
    notified = set(
        Notification.objects.filter(
            dedup_key__startswith=f"planning-demand-registered:{item.pk}:"
        ).values_list("recipient", flat=True)
    )
    assert team.pk in notified and off_team.pk not in notified and referrer.pk not in notified


def test_registered_demand_says_since_when_it_awaits_triage(planning_case, client, user_factory):
    manager, _, cycle, _, need, _, _ = planning_case
    team, _ = _planners(cycle, user_factory)
    requester = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)

    item = demand(requester, need.unit, owner=requester)

    assert Notification.objects.filter(
        recipient=team, dedup_key__startswith="planning-demand-registered:"
    ).exists()
    client.force_login(requester)
    html = client.get(reverse("management:planning-value-detail", args=["needs", item.pk])).content.decode()
    assert f"Awaiting triage since {timezone.localtime(item.created_at):%m/%d/%Y}" in html


def test_only_cycle_managers_are_offered_to_propose_a_demand(planning_case, client, user_factory):
    manager, _, cycle, _, need, _, _ = planning_case
    team, off_team = _planners(cycle, user_factory)
    item = demand(manager, need.unit, title="Shared storage")
    m.PlanningDemand.objects.filter(pk=item.pk).update(triage="PLANNING")
    detail = reverse("management:planning-value-detail", args=["needs", item.pk])
    adopt = reverse("management:planning-value-command", args=[item.pk, "adopt"])

    client.force_login(off_team)
    html = client.get(detail).content.decode()
    assert adopt not in html
    # The next step names the cycle coordination, who can actually propose it.
    assert f"Coordination of cycle {cycle.code}" in html

    client.force_login(team)
    assert adopt in client.get(detail).content.decode()
    # No collection open in the managed cycle: the form says so instead of an empty picker.
    html = client.get(adopt).content.decode()
    assert f"No needs collection is open. Ask the coordination of cycle {cycle.code}." in html


def test_close_collection_early_confirms_the_date_and_tells_contributors(client, unit, user_factory):
    from governance.models import (
        PlanningFoundationRevision,
        PlanningFoundationState,
        PlanningNeedCampaign,
        PlanningNeedCampaignState,
        PlanningTeamMember,
    )
    from tests.support.planning import _cycle

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    contributor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="EARLY-CLOSE")
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        state=PlanningFoundationState.DIAGNOSIS_DRAFT,
        ict_mission="Mission",
        ict_vision="Vision",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    ends_on = today + timedelta(days=10)
    PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Early collection",
        instructions="Contribute.",
        starts_on=today,
        ends_on=ends_on,
        state=PlanningNeedCampaignState.OPEN,
        created_by=manager,
    )
    PlanningTeamMember.objects.bulk_create(
        [PlanningTeamMember(cycle=cycle, user=contributor, role="COLLABORATOR", unit=unit)]
    )
    manager.set_unusable_password()  # A password-bearing superuser is sent to set up MFA first.
    manager.save(update_fields=["password"])
    client.force_login(manager)
    needs = (
        reverse("management:planning-cycle-detail", args=[cycle.pk])
        + f"?tab=needs&foundation={foundation.pk}"
    )

    assert f"The collection is planned to run until {ends_on:%m/%d/%Y}. Close it now?" in (
        client.get(needs, follow=True).content.decode()
    )
    response = client.post(
        reverse("management:planning-foundation-action", args=[foundation.pk, "close-campaign"]), follow=True
    )
    assert "Needs collection closed. The contributors were notified." in response.content.decode()
    assert Notification.objects.filter(
        recipient=contributor, dedup_key__startswith="planning-campaign-close:"
    ).exists()


def test_done_improvement_awaits_a_monitor_review_task_settled_on_verification(
    planning_case, catalog_factory, client
):
    from work.models import TERMINAL_TASK_STATUSES, Task
    from work.services import transition_task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    transition_task(actor=manager, task=improvement.task, action="start")
    transition_task(actor=manager, task=improvement.task, action="done")
    review_tasks = Task.objects.filter(
        source_object_id=str(improvement.pk), source_snapshot__model_label="governance.planningimprovement"
    )
    assert not review_tasks.exists()  # Verification needs the approved monitoring first.

    # Approval hands the done improvement to the independent monitor (not its owner) at once.
    period.state = "APPROVED"
    period.save()
    review_task = review_tasks.get()
    assert review_task.assignee_id == approver.pk
    client.force_login(manager)
    pdca_url = reverse("management:planning-pdca", args=[revision.pk]) + f"?period={period.pk}"
    assert "Awaiting verification" in client.get(pdca_url).content.decode()

    pdca.verify_improvement(actor=approver, improvement=improvement, verification="Re-run proved it")
    review_task.refresh_from_db()
    assert review_task.status in TERMINAL_TASK_STATUSES


def test_project_link_contacts_are_cycle_managers_and_the_project_manager_is_told(
    planning_case, user_factory
):
    from core.forms import person_label
    from work.planning import link_project
    from work.project_configuration import planning_contacts
    from work.services import create_project

    manager, _, cycle, _, need, _, action = planning_case
    team, off_team = _planners(cycle, user_factory)
    lead = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)

    # Only who passes the cycle-manager check is named; the off-team capability holder is asked, too.
    names = planning_contacts(lead, {need.unit_id})
    assert person_label(team) in names and person_label(off_team) not in names
    assert planning_contacts(team, {need.unit_id}) is None
    assert planning_contacts(off_team, {need.unit_id}) is not None

    project = create_project(
        actor=manager,
        code="LINK-1",
        title="Portal rebuild",
        description="Test",
        manager=lead,
        unit=need.unit,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert Notification.objects.filter(
        recipient=lead, dedup_key__startswith="planning-project-link:"
    ).exists()
