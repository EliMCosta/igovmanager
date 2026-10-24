"""Regression coverage for the adoption review's ambiguous states and hand-offs."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone, translation

from core.models import Role
from governance.forms import FinancialEntryForm
from governance.models import Contract, ContractPerformanceReview, FinancialEntry, Supplier

pytestmark = pytest.mark.django_db


def test_same_period_reviews_have_distinct_financial_choices(unit, user_factory):
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    contract = Contract.objects.create(
        number="DUP",
        year=2026,
        object="Support",
        unit=unit,
        supplier=Supplier.objects.create(legal_name="Supplier"),
    )
    reviews = [
        ContractPerformanceReview(
            contract=contract,
            period_start=timezone.localdate(),
            period_end=timezone.localdate(),
            prepared_by=actor,
            summary="Delivery",
            gross_amount=value,
            deduction_amount=deduction,
            recommendation="ACCEPT",
            state="APPROVED",
        )
        for value, deduction in [(Decimal("10000"), Decimal("0")), (Decimal("2000"), Decimal("100"))]
    ]
    ContractPerformanceReview.objects.bulk_create(reviews)
    with translation.override("pt-br"):
        field = FinancialEntryForm(instance=FinancialEntry(contract=contract), user=actor).fields[
            "performance_review"
        ]
        labels = [field.label_from_instance(review) for review in reviews]
    assert labels[0] != labels[1]
    assert "1.900,00" in labels[1] and "100,00" in labels[1]
    assert all(str(review.pk) in label for review, label in zip(reviews, labels, strict=True))


def test_indicator_gate_names_planner_not_measurement_owner(client, planning_case, unit):
    manager, _, _, _, _, revision, _ = planning_case
    from tests.integration.test_indicator_continuity_clarity import _indicator

    indicator = _indicator(unit, manager)
    client.force_login(manager)
    page = client.get(reverse("management:indicator-detail", args=[indicator.pk]))
    assert page.status_code == 200
    assert page.context["planning_gate"]
    assert page.context["next_action"]["step"] == 0
    assert "planning coverage" in page.context["next_action"]["action"]
    assert b"{# A gate" not in page.content


def test_collection_without_recipients_needs_explicit_ui_confirmation(client, planning_case):
    manager, _, _, foundation, need, _, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    campaign = need.campaign
    type(campaign).objects.filter(pk=campaign.pk).update(
        state="DRAFT", starts_on=timezone.localdate(), ends_on=timezone.localdate() + timedelta(days=5)
    )
    campaign.foundation.cycle.team_memberships.filter(role__in=["COORDINATOR", "COLLABORATOR"]).delete()
    client.force_login(manager)
    url = reverse("management:planning-foundation-action", args=[foundation.pk, "open-campaign"])
    rejected = client.post(url, follow=True)
    campaign.refresh_from_db()
    assert campaign.state == "DRAFT"
    assert b"explicitly confirm" in rejected.content
    accepted = client.post(url, {"confirm_manager_only": "1"}, follow=True)
    campaign.refresh_from_db()
    assert campaign.state == "OPEN" and accepted.status_code == 200


def test_risk_preflight_includes_window_and_approval_together(planning_case):
    from governance.services.pdca import authorization_reason
    from governance.services.risk_planning import _pending

    _, _, _, _, _, revision, action = planning_case
    action.planned_start = timezone.localdate() + timedelta(days=10)
    action.planned_end = action.planned_start + timedelta(days=20)
    pending = " ".join(map(str, _pending(action, authorization_reason(action))))
    assert "Execution window:" in pending
    assert "required deliberations" in pending
