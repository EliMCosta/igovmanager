"""Planning hand-offs: whoever acts next on a demand, project link, collection or improvement is told."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.forms import person_label
from core.models import Notification, Role
from governance import models as m
from governance.services import pdca
from governance.services import planning_value as value
from governance.services.planning import discard_plan_revision
from governance.services.planning_workspace import cycle_url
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


def test_without_a_covering_cycle_the_unit_planning_managers_triage(planning_case, client, user_factory):
    _, _, cycle, _, need, _, _ = planning_case
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(active=False)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)
    unit_manager.first_name, unit_manager.last_name = "Ursula", "Unit"
    unit_manager.save()
    requester = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)

    item = demand(requester, need.unit, owner=requester)

    # Told and named alike: the unit's planning managers stand in for the missing cycle coordination.
    assert Notification.objects.filter(
        recipient=unit_manager, dedup_key__startswith=f"planning-demand-registered:{item.pk}:"
    ).exists()
    client.force_login(requester)
    html = client.get(reverse("management:planning-value-detail", args=["needs", item.pk])).content.decode()
    assert f"Planning managers of {need.unit}:" in html and "Ursula Unit" in html


def test_result_referral_of_a_restricted_demand_stays_restricted_and_untold(planning_case, user_factory):
    from decimal import Decimal

    from governance.models import (
        IndicatorDirection,
        IndicatorMeasurement,
        IndicatorPeriodicity,
        PerformanceIndicator,
        ReferenceValueKind,
        Service,
        ServiceType,
    )
    from tests.support.governance_oversight import reference

    _, _, cycle, _, need, _, _ = planning_case
    team, _ = _planners(cycle, user_factory)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)
    private = demand(owner, need.unit, owner=owner, visibility="RESTRICTED", title="Private demand")
    indicator = PerformanceIndicator.objects.create(
        code="PRIV",
        name="Private outcome",
        description="Outcome.",
        unit=need.unit,
        owner=owner,
        service=Service.objects.create(
            name="Portal", service_type=ServiceType.BUSINESS, description="Service", unit=need.unit
        ),
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Done over planned.",
    )
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("50"),
        measured_by=owner,
    )
    IndicatorMeasurement.objects.filter(pk=measurement.pk).update(
        state="APPROVED"
    )  # Seed: review is not under test.
    review = m.PlanningResultReview.objects.create(
        demand=private, measurement=measurement, outcome="MISSED", analysis="Not adopted", reviewed_by=owner
    )

    item = value.refer_source(owner, "result", review.pk)

    assert item.visibility == "RESTRICTED"
    told = Notification.objects.filter(dedup_key__startswith="planning-demand-registered:").filter(
        dedup_key__regex=f"^planning-demand-registered:({private.pk}|{item.pk}):"
    )
    assert set(told.values_list("recipient", flat=True)) <= {item.owner_id, item.requester_id}
    assert not told.filter(recipient=team).exists()


def test_only_cycle_managers_are_offered_to_propose_a_demand(planning_case, client, user_factory):
    manager, _, cycle, _, need, revision, _ = planning_case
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
    html = client.get(detail).content.decode()
    assert adopt in html
    # A plan revision in progress first: the demand, the form and the annual review page name it and
    # lead to where it is approved or discarded; the review refuses it by name (R9-PLAN-01).
    pending = (
        f"Revision {revision.revision} of {revision.plan.code} is in progress: "
        "approve or discard it before the annual review."
    )
    approvals = escape(cycle_url(cycle, "plan", revision=revision, section="approvals"))
    annual = reverse("management:planning-clone-annual", args=[cycle.pk])
    for page in (html.replace("</a>", ""), client.get(adopt).content.decode()):
        assert pending in page and f'href="{approvals}' in page and f'href="{annual}' not in page
    # On the demand only the revision is the link, not the rest of the guidance (R10-PLAN-03).
    assert f'">Revision {revision.revision} of {revision.plan.code}</a> is in progress: ' in html
    page = client.get(annual).content.decode()
    assert (
        pending in page
        and f'href="{approvals}' in page
        and 'disabled aria-describedby="planning-gate"' in page
    )
    today = timezone.localdate()
    refused = client.post(annual, {"starts_on": today, "ends_on": today + timedelta(days=30)})
    assert pending in refused.content.decode()
    discard_plan_revision(revision, manager)
    html = client.get(detail).content.decode()
    # No collection open mid-term: the coordinator is told to open one with the annual review, in the
    # demand's next action and on the form (R6-PLAN-03).
    advice = f"No collection is open: start the annual review of {cycle.code} to open a new collection."
    assert f'href="{annual}' in html and f">{advice}</a>" in html
    html = client.get(adopt).content.decode()
    assert advice in html and f'href="{annual}' in html

    # Open in a cycle the off-team planner does not manage: the form names who does.
    m.PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="OPEN")
    client.force_login(off_team)
    html = client.get(adopt).content.decode()
    assert "Only the cycle coordination can propose the demand to the open collection." in html
    assert person_label(team) in html


def test_a_demand_names_only_the_cycles_collecting_needs(planning_case):
    from tests.support.planning import _cycle

    manager, approver, cycle, _, need, _, _ = planning_case
    other = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="NOT-COLLECTING")
    item = demand(manager, need.unit, title="Shared storage")
    # None collects: every covering cycle may take it.
    assert {cycle, other} <= set(value.demand_handlers(item)[0])
    # One collects: the demand goes there, and only its coordination is named (R5-PLAN-05).
    m.PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="OPEN")
    assert value.demand_handlers(item)[0] == [cycle]
    # Its author coordinates the cycle, but is not named as next (R7-PLAN-05).
    assert value.demand_coordination(item) == f"Coordination of cycle {cycle.code}"


def _collecting_cycle(owner, approver):
    """Another cycle covering every unit, with its needs collection open."""
    from tests.support.planning import _cycle

    other = _cycle(mode="CONSOLIDATED", manager=owner, approver=approver, suffix="OTHER")
    today = timezone.localdate()
    foundation = m.PlanningFoundationRevision.objects.create(
        cycle=other,
        revision=1,
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today,
        created_by=owner,
    )
    m.PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Other collection",
        instructions="Instructions",
        starts_on=today,
        ends_on=today,
        state="OPEN",
        created_by=owner,
    )
    return other


def test_own_draft_collection_comes_before_another_cycles_open_one(planning_case, client, user_factory):
    manager, approver, cycle, _, need, _, _ = planning_case
    # As in an annual review under way: the base back in diagnosis, its collection a draft.
    m.PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="DRAFT")
    m.PlanningFoundationRevision.objects.filter(need_campaign=need.campaign_id).update(
        state="DIAGNOSIS_DRAFT"
    )
    # Another cycle covering the unit collects; the demand's author contributes to it.
    other_owner, author = (
        user_factory(role=Role.GOVERNANCE_MANAGER),
        user_factory(role=Role.GOVERNANCE_MANAGER),
    )
    other = _collecting_cycle(other_owner, approver)
    planning_cases.add_team_member(other, author, role="COLLABORATOR")
    item = demand(author, need.unit, title="Shared storage")
    m.PlanningDemand.objects.filter(pk=item.pk).update(triage="PLANNING")
    item.refresh_from_db()

    # The coordination named is the owner, not the contributor who wrote the demand (R7-PLAN-05).
    assert (
        value.demand_coordination(item) == f"Coordination of cycle {other.code}: {person_label(other_owner)}"
    )
    # The reader's own draft collection comes first, the other cycle as the alternative (R7-PLAN-02).
    client.force_login(manager)
    html = client.get(reverse("management:planning-value-command", args=[item.pk, "adopt"])).content.decode()
    assert f"The collection of your cycle {cycle.code} is a draft: open the collection." in html
    assert "Alternatively, the coordination of the open collection can propose it." in html
    step = value.demand_next_action(item, [], actor=manager)
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}:")
    assert "?tab=needs" in step["pending"][0].url


def test_before_the_annual_review_another_cycles_open_collection_is_the_alternative(
    planning_case, client, user_factory
):
    manager, approver, cycle, _, need, revision, _ = planning_case
    # The reader's cycle is in force with its collection closed; another cycle covering the unit collects.
    discard_plan_revision(revision, manager)
    other_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    other = _collecting_cycle(other_owner, approver)
    item = demand(user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit), need.unit, title="Field app")

    # The in-force cycle's coordinator hears of it too: their annual review would collect it (R8-PLAN-01).
    assert {cycle, other} <= set(value.demand_handlers(item)[0])
    # Of the in-force cycles, only the most recent, as the guidance names it (R9-PLAN-05).
    from tests.support.planning import _cycle

    older = _cycle(mode="CONSOLIDATED", manager=other_owner, approver=approver, suffix="OLDER")
    base = m.PlanningFoundationRevision.objects.create(
        cycle=older,
        revision=1,
        state="READY",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=timezone.localdate(),
        work_end=timezone.localdate(),
        created_by=other_owner,
    )
    m.PlanningCycle.objects.filter(pk=older.pk).update(
        current_foundation=base, created_at=cycle.created_at - timedelta(days=1)
    )
    assert value.demand_handlers(item)[0] == [other, cycle]
    assert Notification.objects.filter(
        recipient=manager, dedup_key=f"planning-demand-registered:{item.pk}:{manager.pk}"
    ).exists()
    m.PlanningDemand.objects.filter(pk=item.pk).update(triage="PLANNING")
    item.refresh_from_db()
    # The reader's annual review first, the other cycle as the alternative; no form that cannot succeed.
    client.force_login(manager)
    html = client.get(reverse("management:planning-value-command", args=[item.pk, "adopt"])).content.decode()
    annual = reverse("management:planning-clone-annual", args=[cycle.pk])
    assert (
        f"No collection is open in your cycle {cycle.code}: start its annual review to open a new collection."
        in html
    )
    assert f"Ask: Coordination of cycle {other.code}: {person_label(other_owner)}." in html
    assert f'href="{annual}' in html and 'name="campaign"' not in html
    step = value.demand_next_action(item, [], actor=manager)
    assert step["pending"][0].url == annual
    # The alternative is not part of the link (R10-PLAN-03).
    assert step["pending"][0].link_parts[2].startswith(" Alternatively, the coordination")
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}:")
    # Whoever is sent to the collecting cycle, or coordinates it, sees only it named next (R8 review I1).
    for reader in (user_factory(role=Role.VIEWER, unit=need.unit), other_owner):
        step = value.demand_next_action(item, [], actor=reader)
        assert step["responsible"].startswith(f"Coordination of cycle {other.code}:"), step["responsible"]


def test_an_approved_inventory_leads_to_the_strategic_draft(planning_case, client):
    from governance.services.planning import _diagnosis_hash, decide_inventory
    from tests.support.planning import _decision

    manager, approver, cycle, foundation, _, revision, _ = planning_case
    # Seed: a new base awaiting its inventory decision while the plan's draft is open.
    today = timezone.localdate()
    base = m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=foundation.revision + 1,
        state="INVENTORY_REVIEW",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today,
        created_by=manager,
        submitted_by=manager,
        decision_recorder=approver,
    )
    m.PlanningFoundationRevision.objects.filter(pk=base.pk).update(diagnosis_hash=_diagnosis_hash(base))

    decide_inventory(base, approver, **_decision("ATA-INV-2"))

    # The notice opens the draft to elaborate, and the base on its own points to it too (R9-PLAN-03).
    draft_url = cycle_url(cycle, revision=revision)
    told = Notification.objects.get(dedup_key=f"planning-inventory-decision:{base.decisions.get().pk}")
    assert told.link == draft_url
    client.force_login(manager)
    html = client.get(cycle_url(cycle, foundation=base)).content.decode()
    assert f">Revision {revision.revision} of {revision.plan.code} is in preparation: open it.</a>" in html
    assert f'href="{escape(draft_url)}' in html


def test_close_collection_early_confirms_the_date_and_tells_contributors(client, unit, user_factory):
    from core.models import NotificationSeverity
    from governance.models import (
        PlanningFoundationRevision,
        PlanningFoundationState,
        PlanningNeedCampaign,
        PlanningNeedCampaignState,
        PlanningTeamMember,
    )
    from governance.services.planning import open_need_campaign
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
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Early collection",
        instructions="Contribute.",
        starts_on=today,
        ends_on=ends_on,
        state=PlanningNeedCampaignState.DRAFT,
        created_by=manager,
    )
    PlanningTeamMember.objects.bulk_create(
        [PlanningTeamMember(cycle=cycle, user=contributor, role="COLLABORATOR", unit=unit)]
    )
    open_need_campaign(campaign, manager)
    # Opening asks them to submit: a request, until the collection closes (R5-XCUT-03).
    request = Notification.objects.get(recipient=contributor, dedup_key__startswith="planning-campaign-open:")
    assert request.severity == NotificationSeverity.ACTION and request.read_at is None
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
    # It says how many were told (R4-PLAN-06).
    assert "Needs collection closed. 1 contributor was notified." in response.content.decode()
    assert Notification.objects.filter(
        recipient=contributor, dedup_key__startswith="planning-campaign-close:"
    ).exists()
    request.refresh_from_db()
    assert request.read_at is not None


def test_opening_a_collection_no_one_else_can_contribute_to_says_no_one_was_told(client, user_factory):
    from governance.models import (
        PlanningFoundationRevision,
        PlanningFoundationState,
        PlanningNeedCampaign,
        PlanningNeedCampaignState,
    )
    from tests.support.planning import _cycle

    manager = user_factory(superuser=True)
    cycle = _cycle(
        mode="CONSOLIDATED", manager=manager, approver=user_factory(superuser=True), suffix="ALONE"
    )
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
    PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Lonely collection",
        instructions="Contribute.",
        starts_on=today,
        ends_on=today + timedelta(days=10),
        state=PlanningNeedCampaignState.DRAFT,
        created_by=manager,
    )
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)

    url = reverse("management:planning-foundation-action", args=[foundation.pk, "open-campaign"])
    refused = client.post(url, follow=True)
    assert "explicitly confirm opening with the planning manager only" in refused.text
    foundation.need_campaign.refresh_from_db()
    assert foundation.need_campaign.state == PlanningNeedCampaignState.DRAFT
    response = client.post(url, {"confirm_manager_only": "1"}, follow=True)
    foundation.need_campaign.refresh_from_db()
    assert foundation.need_campaign.state == PlanningNeedCampaignState.OPEN

    # The coordinator is the only contributor: the message no longer claims anyone was told (R4-PLAN-06).
    assert (
        "Needs collection opened. No one else in the planning team can submit needs, so no one was notified."
        in response.content.decode()
    )


def test_the_disabled_open_collection_hint_leads_to_the_work_plan_approval(client, unit, user_factory):
    from tests.support.planning import _cycle

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="OPEN-HINT")
    today = timezone.localdate()
    foundation = m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        state="PREPARATION_DRAFT",
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    m.PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Collection",
        instructions="Contribute.",
        starts_on=today,
        ends_on=today + timedelta(days=10),
        state="DRAFT",
        created_by=manager,
    )

    # A password-bearing superuser is sent to set up MFA first.
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    html = client.get(cycle_url(cycle, "needs", foundation=foundation)).content.decode()
    assert 'disabled aria-describedby="campaign-open-issue"' in html
    hint = html.split('id="campaign-open-issue"', 1)[1].split("</span>", 1)[0]
    assert "tab=preparation" in hint and "#work-plan-approval" in hint
    assert "Submit the work plan and have it approved before opening the collection." in hint
    # The link lands on the approval panel of the preparation tab (R16-PLAN-02).
    preparation = client.get(cycle_url(cycle, "preparation", foundation=foundation)).content.decode()
    assert 'id="work-plan-approval"' in preparation


def test_done_improvement_awaits_a_monitor_review_task_settled_on_verification(
    planning_case, catalog_factory, client, django_capture_on_commit_callbacks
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
    with django_capture_on_commit_callbacks(execute=True):
        period.save()
    review_task = review_tasks.get()
    assert review_task.assignee_id == approver.pk
    client.force_login(manager)
    pdca_url = reverse("management:planning-pdca", args=[revision.pk]) + f"?period={period.pk}"
    assert "Awaiting verification" in client.get(pdca_url).content.decode()

    pdca.verify_improvement(actor=approver, improvement=improvement, verification="Re-run proved it")
    review_task.refresh_from_db()
    assert review_task.status in TERMINAL_TASK_STATUSES


def test_an_improvement_task_reaches_its_owner_as_a_request_its_completion_settles(
    planning_case, catalog_factory
):
    from core.models import NotificationSeverity
    from work.services import transition_task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    review = m.PlanningManagementReview.objects.create(
        period=revision.monitoring_periods.order_by("period_start").first(),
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
        owner=approver,
        due_date=timezone.localdate() + timedelta(days=10),
    )

    # Asked to act, as a service improvement's owner is, not merely informed (R4-PLAN-06).
    (request,) = Notification.objects.filter(recipient=approver, dedup_key__startswith="work:task:")
    assert request.severity == NotificationSeverity.ACTION
    assert request.about == f"governance.planningimprovement:{improvement.pk}"
    assert (
        request.display_title == f"Improvement to treat: {action.code}"
    )  # not "New assigned task" (R5-PLAN-05)
    transition_task(actor=approver, task=improvement.task, action="start")
    transition_task(actor=approver, task=improvement.task, action="done")
    request.refresh_from_db()
    assert request.read_at is not None


def test_project_link_contacts_are_cycle_managers_and_the_project_manager_is_told(
    planning_case, user_factory
):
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


def test_a_proposed_demand_names_who_sends_and_who_accepts_its_need(planning_case):
    from core.forms import person_label
    from governance.services.planning_workspace import cycle_url

    manager, _, cycle, _, need, _, _ = planning_case
    item = need.inventory_item
    campaign = need.campaign
    m.PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="OPEN")
    m.PlanningNeed.objects.filter(pk=need.pk).update(state="DRAFT")
    need.refresh_from_db()
    # Named as the needs list names it: its sender, then the cycle's coordination (R14-PLAN-03).
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Send need {need.code} to the collection"
    assert step["responsible"] == person_label(need.requester)
    assert (
        step["action_url"]
        == cycle_url(cycle, "needs", foundation=campaign.foundation_id) + f"#need-{need.pk}"
    )
    m.PlanningNeed.objects.filter(pk=need.pk).update(state="SUBMITTED")
    need.refresh_from_db()
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Accept or return need {need.code}"
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")
    m.PlanningNeed.objects.filter(pk=need.pk).update(state="ACCEPTED")
    need.refresh_from_db()
    # The draft already answers it: finish and submit it for deliberation (R16-PLAN-01).
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == (
        f"Finish revision {planning_case[5].revision} of {planning_case[5].plan.code} "
        "and submit it for deliberation"
    )
    # Without that solution in the plan being prepared, creating it is next (R15-PLAN-01).
    revision = planning_case[5]
    assert revision.state == "DRAFT" and need.campaign.foundation.state == "READY"
    for solution in m.PlanningSolution.objects.filter(plan_revision=revision, needs=need):
        solution.needs.remove(need)
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Create the solution for need {need.code}"
    create = reverse("management:planning-value-create", args=["solutions"])
    assert step["action_url"] == f"{create}?revision={revision.pk}&need={need.pk}"


def test_an_accepted_need_names_the_inventory_step_it_waits_for(planning_case):
    from governance.services.planning import submit_inventory

    manager, approver, cycle, foundation, need, _, _ = planning_case
    item = need.inventory_item
    needs_tab = cycle_url(cycle, "needs", foundation=foundation.pk) + f"#need-{need.pk}"
    # Still collecting: close the collection before consolidating it (R16-PLAN-01, R17 review).
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    m.PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="OPEN")
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == (
        f"Close the collection of cycle {cycle.code}, then consolidate and submit the needs inventory"
    )
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")
    assert step["action_url"] == needs_tab
    # Collection closed: consolidate and submit the inventory, then deliberate it; its recorder is named.
    m.PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="CONSOLIDATED")
    need.refresh_from_db()
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Consolidate and submit the needs inventory of cycle {cycle.code}"
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")
    assert step["action_url"] == needs_tab
    foundation.refresh_from_db()
    submit_inventory(foundation, manager, approver)
    need.refresh_from_db()
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Deliberate the needs inventory of cycle {cycle.code}"
    assert step["responsible"] == person_label(approver)
    assert step["action_url"] == needs_tab


def _strategic_case(user_factory, unit):
    """A SEPARATE cycle whose approved inventory's need the strategic draft already answers."""
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
    )

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, unit=unit, suffix="STRAT-STEP")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, manager)
    _strategic_content(revision, manager)
    return manager, approver, cycle, need, revision


def test_an_accepted_need_solved_by_the_strategic_draft_asks_to_finish_it(user_factory, unit):
    manager, _, cycle, need, revision = _strategic_case(user_factory, unit)

    step = value.demand_next_action(need.inventory_item, [need], actor=manager)

    assert step["action"] == (
        f"Finish strategic revision {revision.revision} of {revision.plan.code} "
        "and submit it for deliberation"
    )
    assert step["responsible"].startswith(f"Coordination of cycle {cycle.code}")
    assert step["action_url"] == cycle_url(cycle, "overview", revision=revision)


def test_an_accepted_need_solved_by_a_strategic_revision_awaits_its_deliberation(user_factory, unit):
    _, approver, cycle, need, revision = _strategic_case(user_factory, unit)

    # Submitted or in the final review: deliberate it, and the recorder is named (R16-PLAN-01).
    for state in ("APPRAISAL", "REVIEW"):
        m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state=state, decision_recorder=approver)
        step = value.demand_next_action(need.inventory_item, [need], actor=approver)
        assert step["action"] == (
            f"Deliberate strategic revision {revision.revision} of {revision.plan.code}"
        )
        assert step["responsible"] == person_label(approver)
        assert step["action_url"] == cycle_url(cycle, "plan", revision=revision, section="approvals")


def test_an_accepted_need_solved_by_a_consolidated_revision_awaits_its_deliberation(planning_case):
    _, approver, cycle, _, need, revision, _ = planning_case

    # A consolidated revision names no strategy: deliberate it, and the recorder is named (R17 review).
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPRAISAL", decision_recorder=approver)
    step = value.demand_next_action(need.inventory_item, [need], actor=approver)
    assert step["action"] == f"Deliberate revision {revision.revision} of {revision.plan.code}"
    assert step["responsible"] == person_label(approver)
    assert step["action_url"] == cycle_url(cycle, "plan", revision=revision, section="approvals")


def test_the_create_solution_link_only_reaches_who_may_create(planning_case, user_factory):
    from governance.services import planning_workspace

    manager, _, cycle, _, need, revision, _ = planning_case
    item = need.inventory_item
    for solution in m.PlanningSolution.objects.filter(plan_revision=revision, needs=need):
        solution.needs.remove(need)

    # Scoped or not, a reader who cannot create the solution gets no link at all (R15-PLAN-01).
    # The VIEWER reader is really scoped to the cycle yet may not create (R17 review).
    unscoped = user_factory(role=None)
    viewer = user_factory(role=Role.VIEWER, unit=need.unit)
    assert value._scoped(viewer, cycle) is True
    assert planning_workspace.managers(viewer, cycle, action="create") is False
    for reader in (unscoped, viewer):
        step = value.demand_next_action(item, [need], actor=reader)
        assert step["action"] == f"Create the solution for need {need.code}"
        assert "action_url" not in step
    create = reverse("management:planning-value-create", args=["solutions"])
    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action_url"] == f"{create}?revision={revision.pk}&need={need.pk}"


def test_a_consolidated_plan_flags_the_accepted_need_without_a_solution(planning_case, client):
    manager, _, cycle, _, need, revision, _ = planning_case
    item = need.inventory_item
    for solution in m.PlanningSolution.objects.filter(plan_revision=revision, needs=need):
        solution.needs.remove(need)

    step = value.demand_next_action(item, [need], actor=manager)
    assert step["action"] == f"Create the solution for need {need.code}"

    # A consolidated plan flags the unsolved need on its overview, naming no strategy (R17 review).
    client.force_login(manager)
    html = client.get(cycle_url(cycle, "overview", revision=revision)).content.decode()
    assert (
        f"Need {need.code}, accepted in the inventory, has no solution in this plan yet: create one." in html
    )


def test_an_old_deliberation_link_of_a_decided_revision_leads_back_to_the_plan(planning_case, client):
    manager, _, cycle, _, _, revision, _ = planning_case
    client.force_login(manager)
    url = reverse("management:planning-plan-decide", args=[revision.pk])
    approvals = cycle_url(cycle, "plan", revision=revision, section="approvals")
    # Approved or returned already, opened or posted again: the plan's approvals, saying why (R15-PLAN-03).
    for state, method in (("APPROVED", client.get), ("RETURNED", client.get), ("RETURNED", client.post)):
        m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state=state)
        response = method(url, follow=True)
        assert f"Revision {revision.revision} of {revision.plan.code} is not awaiting deliberation." in [
            str(message) for message in response.context["messages"]
        ]
        assert response.redirect_chain[0][0].split("?")[0] == approvals.split("?")[0]
