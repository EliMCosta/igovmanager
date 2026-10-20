from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import (
    Application,
    ChangeAssessment,
    ChangeStatus,
    DecisionStatus,
    GovernanceBody,
    ReferenceValueKind,
)
from governance.services.oversight import assess_change, decide_change, return_change
from tests.support.governance_oversight import join_change_board, reference

pytestmark = pytest.mark.django_db


def _change(unit, owner, **values):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        title="Rotate the message bus certificate",
        description="Certificate rotation.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, values.get("operational_class", "NORMAL")),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
        **values,
    )
    change.target_nodes.add(
        Application.objects.create(name="Bus", description="Bus", unit=unit).topology_node
    )
    return change


def _people(unit, user_factory):
    return (
        user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit),
        user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit),
    )


def test_normal_change_needs_a_board_and_a_member_to_decide(unit, user_factory):
    owner, decider = _people(unit, user_factory)
    GovernanceBody.objects.update(change_authority=False)
    change = _change(unit, owner)
    with pytest.raises(ValidationError, match="change advisory board"):
        assess_change(change, owner, decider)

    board = join_change_board(unit, owner)
    with pytest.raises(ValidationError, match="member of"):
        assess_change(change, owner, decider)
    board.members.add(decider)
    assert assess_change(change, owner, decider).status == ChangeStatus.ASSESSED
    board.members.remove(decider)
    with pytest.raises(ValidationError, match="member of"):
        decide_change(change, decider, approve=True, notes="Approved")


def test_deliberation_is_kept_as_the_boards_governance_decision(unit, user_factory):
    owner, decider = _people(unit, user_factory)
    board = join_change_board(unit, decider)
    change = assess_change(_change(unit, owner), owner, decider)
    with pytest.raises(ValidationError, match="future"):
        decide_change(
            change,
            decider,
            approve=True,
            notes="Approved",
            meeting_date=timezone.localdate() + timedelta(days=1),
        )
    meeting = timezone.localdate() - timedelta(days=2)
    change = decide_change(
        change,
        decider,
        approve=False,
        notes="Window clashes with payroll.",
        meeting_date=meeting,
        minutes_url="https://minutes.example/cab-12",
    )
    first = change.committee_decision
    assert (first.decision_body, first.decided_on, first.unit_id) == (board, meeting, unit.pk)
    assert first.rationale == "Window clashes with payroll."
    assert first.evidence_url == "https://minutes.example/cab-12"
    assert first.status == DecisionStatus.IMPLEMENTED
    assert first.reference == f"{change.external_reference}-1"


def test_a_redecision_numbers_its_deliberation(unit, user_factory):
    owner, decider = _people(unit, user_factory)
    join_change_board(unit, decider)
    change = assess_change(_change(unit, owner), owner, decider)
    return_change(change, decider, reason="Add the rollback plan.")
    change = assess_change(change, owner, decider)
    change = decide_change(change, decider, approve=True, notes="Approved")
    assert change.committee_decision.reference == f"{change.external_reference}-1"
    assert change.committee_decision.decided_on == timezone.localdate()


def test_emergency_change_keeps_its_single_decider(unit, user_factory):
    owner, decider = _people(unit, user_factory)
    change = _change(
        unit,
        owner,
        operational_class="EMERGENCY",
        emergency_reason="Bus down.",
        review_due=timezone.localdate() + timedelta(days=3),
    )
    change = decide_change(assess_change(change, owner, decider), decider, approve=True, notes="Go")
    assert change.status == ChangeStatus.APPROVED
    assert change.committee_decision is None


def test_decision_page_records_the_meeting(client, unit, user_factory):
    owner, decider = _people(unit, user_factory)
    join_change_board(unit, decider)
    change = assess_change(_change(unit, owner), owner, decider)
    client.force_login(decider)
    page = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert 'name="meeting_date"' in page
    client.post(
        reverse("management:change-decide", args=[change.pk, "approve"]),
        {"notes": "Approved", "meeting_date": "2026-01-05", "minutes_url": "https://minutes.example/1"},
    )
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED
    assert str(change.committee_decision.decided_on) == "2026-01-05"
    page = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert "Deliberated by Change advisory board" in page


def test_a_deliberation_skips_a_reference_already_taken(unit, user_factory):
    from governance.models import GovernanceDecision

    owner, decider = _people(unit, user_factory)
    board = join_change_board(unit, decider)
    change = assess_change(_change(unit, owner), owner, decider)
    GovernanceDecision.objects.create(
        reference=f"{change.external_reference}-2",
        title="Manual decision",
        unit=unit,
        decision_body=board,
        decided_on=timezone.localdate(),
        decision="Existing",
        rationale="Existing",
        owner=owner,
    )
    change = decide_change(change, decider, approve=True, notes="Approved")
    assert change.status == ChangeStatus.APPROVED
    assert change.committee_decision.reference == f"{change.external_reference}-3".upper()
