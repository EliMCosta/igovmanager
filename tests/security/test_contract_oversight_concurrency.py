from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import Role
from governance.models import (
    Contract,
    ContractObligation,
    ContractPerformanceReview,
    ReferenceValue,
    Supplier,
)
from governance.services.oversight import approve_contract_review
from tests.support.contract_integrity import concurrently
from tests.support.planning_helpers import month_period

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgres]


@pytest.fixture
def contract(unit):
    supplier = Supplier.objects.create(legal_name="Oversight concurrency supplier")
    return Contract.objects.create(number="OC-1", year=2026, object="Service", supplier=supplier, unit=unit)


def test_concurrent_approvals_of_one_monitoring_record_approve_it_once(contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        reviewer=approver,
        summary="Monitoring",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT",
        **month_period(timezone.localdate()),
    )
    ContractPerformanceReview.objects.filter(pk=review.pk).update(state="REVIEW")

    def approve(_index):
        try:
            approve_contract_review(ContractPerformanceReview.objects.get(pk=review.pk), approver)
        except ValidationError:
            return False
        return True

    assert sorted(concurrently(2, approve)) == [False, True]
    review.refresh_from_db()
    assert review.state == "APPROVED" and review.approved_by_id == approver.pk


def test_concurrent_fulfilments_of_one_obligation_schedule_its_next_occurrence_once(contract, user_factory):
    monthly, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code="MONTHLY", defaults={"label": "Monthly"}
    )
    obligation = ContractObligation.objects.create(
        contract=contract,
        title="Monthly report",
        description="Details",
        frequency=monthly,
        due_date=date(2026, 1, 30),
    )

    def fulfil(_index):
        current = ContractObligation.objects.get(pk=obligation.pk)
        current.status = "COMPLIANT"
        current.evidence_url = "https://example.org/evidence"
        current.save()

    concurrently(2, fulfil)

    assert ContractObligation.objects.filter(previous_occurrence=obligation).count() == 1
    assert ContractObligation.objects.filter(contract=contract).count() == 2


def test_a_save_racing_a_fulfilment_reads_the_status_it_replaces(contract):
    """The status is read under the row lock: a concurrent save (a stale edit) that leaves the obligation pending
    withdraws the occurrence the fulfilment generated, rather than leaving an orphan one."""
    monthly, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code="MONTHLY", defaults={"label": "Monthly"}
    )
    # Several rounds: without the lock, a round fails whenever the edit reads before the fulfilment commits.
    for attempt in range(5):
        obligation = ContractObligation.objects.create(
            contract=contract,
            title=f"Report {attempt}",
            description="Details",
            frequency=monthly,
            due_date=date(2026, 1, 30),
        )

        def save(index, pk=obligation.pk):
            current = ContractObligation.objects.get(pk=pk)
            if index == 0:
                current.status = "COMPLIANT"
                current.evidence_url = "https://example.org/evidence"
            else:
                current.status = "PENDING"
                current.penalty_terms = "Edited while it was fulfilled"
            current.save()

        concurrently(2, save)
        obligation.refresh_from_db()
        generated = ContractObligation.objects.filter(previous_occurrence=obligation).exists()
        assert generated == (obligation.status == "COMPLIANT"), attempt
