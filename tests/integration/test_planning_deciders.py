"""Planning deciders see what they decide, and planning rules show before the final step."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from governance import models as m
from governance.services.planning import create_plan_revision
from tests.support import planning_workspace as planning_cases
from tests.support.pdca import approve

planning_case = planning_cases.planning_case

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
        title="Reworked delivery"
    )
    envelope = m.PlanningResourceEnvelope.objects.filter(plan_revision=successor).first()
    m.PlanningResourceEnvelope.objects.filter(pk=envelope.pk).update(
        available_person_days=envelope.available_person_days + 40
    )

    client.force_login(approver)
    html = client.get(reverse("management:planning-plan-decide", args=[successor.pk])).content.decode()

    assert "What you are approving" in html
    assert f"Differences from version {revision.revision} in force" in html
    assert f"<td>Changed</td><td>Action</td><td>{action.code} — Reworked delivery</td>" in html
    assert f"<td>Changed</td><td>Capacity</td><td>{envelope}</td>" in html
    assert f"revision={successor.pk}" in html


def test_inventory_deliberation_shows_the_needs_and_returns_to_its_version(planning_case, client):
    _, approver, _, foundation, need, _, _ = planning_case

    client.force_login(approver)
    response = client.get(reverse("management:planning-foundation-decide", args=[foundation.pk, "inventory"]))

    html = response.content.decode()
    assert "Accepted needs by position" in html and need.code in html
    assert f"foundation={foundation.pk}" in response.context["cancel_url"]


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
