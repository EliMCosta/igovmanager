from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from core.models import AuditEvent, Notification, Role
from governance.models import PlanningNeed, PlanningNeedAlignment, PlanningNeedCampaign
from governance.services.planning import extend_need_campaign, schedule_planning_alerts, submit_need
from tests.support.planning_workspace import add_team_member
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _open(need, days_left=10):
    today = timezone.localdate()
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(
        state="OPEN", starts_on=today - timedelta(days=1), ends_on=today + timedelta(days=days_left)
    )
    return PlanningNeedCampaign.objects.get(pk=need.campaign_id)


def test_open_campaign_is_extended_with_a_reason(planning_case):
    manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open(need)
    new_end = campaign.ends_on + timedelta(days=7)
    with pytest.raises(ValidationError):
        extend_need_campaign(campaign, manager, ends_on=new_end, reason=" ")
    with pytest.raises(ValidationError):
        extend_need_campaign(campaign, manager, ends_on=campaign.ends_on, reason="More time")
    extend_need_campaign(campaign, manager, ends_on=new_end, reason="Units asked for more time")
    campaign.refresh_from_db()
    assert campaign.ends_on == new_end
    event = AuditEvent.objects.get(action="WORKFLOW_PLANNING_NEEDS_EXTEND", object_id=str(campaign.pk))
    assert event.metadata["reason"] == "Units asked for more time"


def test_contributors_are_reminded_before_the_campaign_closes(planning_case, user_factory):
    _manager, _approver, cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open(need, days_left=2)
    collaborator = user_factory(role=Role.GOVERNANCE_MANAGER)
    add_team_member(cycle, collaborator, role="COLLABORATOR")
    schedule_planning_alerts()
    schedule_planning_alerts()
    reminders = Notification.objects.filter(
        recipient=collaborator, dedup_key__startswith=f"planning-campaign-closing:{campaign.pk}:"
    )
    assert reminders.count() == 1


def test_coordinator_submits_a_need_on_behalf_of_its_requester(planning_case, user_factory):
    manager, _approver, cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open(need)
    requester = need.requester
    draft = PlanningNeed.objects.create(
        campaign=campaign,
        unit=need.unit,
        requester=requester,
        code="BEHALF-1",
        category="SERVICE",
        title="Portal",
        description="D",
        justification="J",
        expected_outcome="O",
    )
    # bulk_create: the fixture's inventory is consolidated; the alignment is recorded as if before it.
    PlanningNeedAlignment.objects.bulk_create(
        [
            PlanningNeedAlignment(
                need=draft,
                institutional_objective_version=need.institutional_alignments.first().institutional_objective_version,
                rationale="Institutional contribution",
            )
        ]
    )
    outsider = user_factory(role=Role.VIEWER)
    with pytest.raises((PermissionDenied, ValidationError)):
        submit_need(draft, outsider)
    coordinator = manager if manager.pk != requester.pk else user_factory(role=Role.GOVERNANCE_MANAGER)
    if not cycle.team_memberships.filter(user=coordinator, role="COORDINATOR", active=True).exists():
        add_team_member(cycle, coordinator, role="COORDINATOR")
    if coordinator.pk == requester.pk:
        pytest.skip("fixture requester is the only coordinator")
    submit_need(draft, coordinator)
    draft.refresh_from_db()
    assert draft.state == "SUBMITTED" and draft.requester_id == requester.pk
    # Its submitter is not told of it, and the titles name the cycle: needs are coded alike per cycle
    # (R4-PLAN-06).
    from django.utils import translation

    assert not Notification.objects.filter(
        recipient=coordinator, dedup_key__startswith=f"planning-need-submitted:{draft.pk}:"
    ).exists()
    told = Notification.objects.get(
        recipient=requester, dedup_key__startswith=f"planning-need-submitted-for:{draft.pk}:"
    )
    with translation.override("en"):
        assert told.display_title == f"Your need was submitted: BEHALF-1 · {cycle.code}"


def test_extending_manager_is_not_notified_of_their_own_action(planning_case):
    manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open(need)
    extend_need_campaign(campaign, manager, ends_on=campaign.ends_on + timedelta(days=3), reason="Time")
    assert not Notification.objects.filter(
        recipient=manager, dedup_key__startswith=f"planning-campaign-extended:{campaign.pk}:"
    ).exists()
    campaign.ends_on += timedelta(days=5)
    with pytest.raises(ValidationError):
        campaign.save()
