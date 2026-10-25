from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role
from governance.acquisition_forms import ReversalForm
from governance.forms import ContractPerformanceReviewForm
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractPerformanceReview,
    FinancialEntry,
    FinancialEntryType,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    PerformanceIndicator,
    ReferenceValueKind,
    Supplier,
)
from governance.services.oversight import (
    approve_contract_review,
    approve_measurement,
    return_contract_review,
    submit_contract_review,
    submit_measurement,
)
from tests.support import releases as release_fixtures
from tests.support.contract_integrity import month_period
from tests.support.financial_permissions import grant_financial_operator
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup

pytestmark = pytest.mark.django_db


def _contract_case(unit, user_factory, *, missed_percent=Decimal("5.00")):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Cloud supplier")
    contract = Contract.objects.create(number="21", year=2026, object="Cloud", supplier=supplier, unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="SLA-BAND",
        name="Availability",
        description="Consolidated SLA",
        unit=unit,
        owner=inspector,
        contract=contract,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.90"),
        warning_value=Decimal("99.50"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Monthly GLPI availability.",
        warning_deduction_percent=Decimal("2.00"),
        missed_deduction_percent=missed_percent,
    )
    plan_execution(indicator=indicator)
    return inspector, approver, contract, indicator


def _approved_measurement(indicator, inspector, approver, *, value, deduction=Decimal("0")):
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=value,
        deduction_amount=deduction,
        measured_by=inspector,
    )
    submit_measurement(measurement, inspector, approver)
    approve_measurement(measurement, approver)
    return measurement


def _review(contract, inspector, measurement, **values):
    values = {
        "gross_amount": Decimal("1000.00"),
        "recommendation": AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        **values,
    }
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Below the SLA.",
        **values,
    )
    review.measurements.add(measurement)
    return review


def test_met_measurement_cannot_carry_a_deduction(unit, user_factory):
    inspector, _approver, _contract, indicator = _contract_case(unit, user_factory)
    with pytest.raises(ValidationError, match="deduction_amount"):
        IndicatorMeasurement.objects.create(
            indicator=indicator,
            period_start=timezone.localdate().replace(day=1),
            period_end=timezone.localdate(),
            actual_value=Decimal("99.95"),
            deduction_amount=Decimal("10"),
            measured_by=inspector,
        )


def test_band_computes_the_deduction_from_the_gross_value(unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(contract, inspector, measurement)

    assert review.calculated_deduction_amount == Decimal("50.00")
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("50.00")
    assert review.accepted_amount == Decimal("950.00")
    [row] = review.evidence_snapshot["measurements"]
    assert row["deduction_percent"] == "5.00" and row["deduction_amount"] == "50.00"


def test_typed_amount_that_differs_from_the_band_needs_a_justification(unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(
        indicator, inspector, approver, value=Decimal("99.00"), deduction=Decimal("80.00")
    )
    review = _review(contract, inspector, measurement)
    with pytest.raises(ValidationError, match="SLA-BAND"):
        submit_contract_review(review, inspector, approver)

    review.refresh_from_db()
    review.deduction_override_reason = "Clause 9.2 doubles the deduction for repeated outages."
    review.save()
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("80.00")


def test_approved_review_prefills_a_settlement_with_consistency_warnings(client, unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(contract, inspector, measurement)
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)

    client.force_login(inspector)
    detail = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    settle_url = reverse("management:financial-create", args=[contract.pk])
    assert f"{settle_url}?review={review.pk}" not in detail
    assert client.get(settle_url).status_code == 403
    executor = user_factory(role=Role.VIEWER, unit=unit)
    grant_financial_operator(executor, unit)
    client.force_login(executor)
    detail = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert f"{settle_url}?review={review.pk}" in detail

    form = client.get(settle_url, {"review": review.pk}).context["form"]
    assert form.initial["entry_type"] == FinancialEntryType.SETTLEMENT
    assert form.initial["amount"] == Decimal("950.00")
    # The reference is the number of the settlement document: left for the person who has it.
    assert not form.initial.get("reference")
    assert client.get(settle_url, {"review": "not-a-uuid"}).status_code == 200

    today = timezone.localdate()
    response = client.post(
        settle_url,
        {
            "entry_type": FinancialEntryType.SETTLEMENT,
            "budget_exception_reason": "Test fixture: monitoring settlement without a budget allocation.",
            "reference": "NL-2026-0001",
            "amount": "950.00",
            "occurred_on": today.isoformat(),
            "fiscal_year": "",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    entry = FinancialEntry.objects.get(contract=contract)
    assert entry.fiscal_year == today.year
    warnings = [str(m) for m in get_messages(response.wsgi_request) if m.level_tag == "warning"]
    # Recorded without the monitoring, the obligation is also told that monitoring is still to recognize.
    assert len(warnings) == 2 and "still has" in warnings[1]


def test_bands_are_frozen_at_submission(unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(contract, inspector, measurement)
    submit_contract_review(review, inspector, approver)

    indicator.refresh_from_db()
    indicator.missed_deduction_percent = Decimal("50.00")
    indicator.save()
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("50.00")
    assert review.evidence_snapshot["bands"] == {str(measurement.pk): "5.00"}


def test_band_deduction_follows_the_currency_precision(unit, user_factory):
    from core.models import GovernanceSettings

    profile = GovernanceSettings.load()
    profile.currency = "JPY"
    profile.save()
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(contract, inspector, measurement, gross_amount=Decimal("1001"))
    submit_contract_review(review, inspector, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("50")


def test_total_deduction_can_be_waived_with_a_justification(unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(
        contract,
        inspector,
        measurement,
        deduction_override_amount=Decimal("0"),
    )
    review.recommendation = AcceptanceRecommendation.ACCEPT
    review.save()
    with pytest.raises(ValidationError, match="total deduction"):
        submit_contract_review(review, inspector, approver)

    review.refresh_from_db()
    review.deduction_override_reason = "Outage caused by the agency's own network."
    review.save()
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("0")
    assert review.accepted_amount == Decimal("1000.00")


def test_met_guard_reports_bad_values_and_spares_legacy_drafts(unit, user_factory):
    inspector, approver, _contract, indicator = _contract_case(unit, user_factory)
    broken = IndicatorMeasurement(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value="abc",
        deduction_amount=Decimal("10"),
        measured_by=inspector,
    )
    with pytest.raises(ValidationError):
        broken.full_clean()

    legacy = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.95"),
        measured_by=inspector,
    )
    IndicatorMeasurement.objects.filter(pk=legacy.pk).update(deduction_amount=Decimal("10"))
    legacy.refresh_from_db()
    submit_measurement(legacy, inspector, approver)
    legacy.refresh_from_db()
    assert legacy.state == "REVIEW"


def test_editing_a_missed_draft_to_a_met_value_cannot_keep_its_deduction(unit, user_factory):
    inspector, _approver, _contract, indicator = _contract_case(unit, user_factory)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("90.00"),
        deduction_amount=Decimal("200.00"),
        measured_by=inspector,
    )
    measurement.actual_value = Decimal("99.95")
    with pytest.raises(ValidationError, match="deduction_amount"):
        measurement.save()
    measurement.deduction_amount = Decimal("0")
    measurement.save()


def test_overlapping_periods_of_one_periodic_indicator_are_refused(client, unit, user_factory):
    inspector, _approver, _contract, indicator = _contract_case(unit, user_factory)

    def measure(start, end, **extra):
        return IndicatorMeasurement(
            indicator=indicator,
            period_start=start,
            period_end=end,
            actual_value=Decimal("90.00"),
            measured_by=inspector,
            **extra,
        )

    first = measure(date(2026, 8, 1), date(2026, 8, 31))
    first.save()
    with pytest.raises(ValidationError, match="overlaps"):
        measure(date(2026, 8, 15), date(2026, 9, 14)).save()
    # The web form keys it to the start of the period.
    client.force_login(inspector)
    response = client.post(
        reverse("management:measurement-create", args=[indicator.pk]),
        {
            "period_start": "2026-08-15",
            "period_end": "2026-09-14",
            "actual_value": "90.00",
            "deduction_amount": "0",
        },
    )
    assert response.status_code == 200
    assert "overlaps" in " ".join(response.context["form"].errors["period_start"])
    # The record itself, the adjacent period and a cancelled record's period are not overlaps.
    first.notes = "Edited"
    first.save()
    measure(date(2026, 9, 1), date(2026, 9, 30)).save()
    IndicatorMeasurement.objects.filter(pk=first.pk).update(state="CANCELLED")
    measure(date(2026, 8, 10), date(2026, 8, 20)).save()


def test_rejected_review_hides_the_recognized_label_and_the_deduction(client, unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("99.00"))
    review = _review(contract, inspector, measurement, recommendation=AcceptanceRecommendation.REJECT)
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("50.00") and review.accepted_amount == 0
    client.force_login(inspector)
    detail = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    listing = client.get(reverse("management:contract-review-list")).content.decode()
    assert "Accepted amount recognized" not in detail
    assert "50.00" not in detail and "50.00" not in listing and "50,00" not in detail

    ContractPerformanceReview.objects.filter(pk=review.pk).update(
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION
    )
    assert "50.00" in client.get(reverse("management:contract-review-list")).content.decode()
    assert "50.00" in client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()


def test_indicator_weight_total_is_none_only_without_indicators(unit, user_factory):
    contract = Contract.objects.create(
        number="22", year=2026, object="No SLA", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    assert contract.active_indicator_weight_total is None
    *_, indicator = _contract_case(unit, user_factory)
    assert indicator.contract.active_indicator_weight_total == indicator.weight
    indicator.active = False
    indicator.save(update_fields=["active"])
    assert indicator.contract.active_indicator_weight_total == 0


def test_indicator_cannot_be_deleted_through_the_api_and_keeps_approved_measurements(
    client, unit, user_factory
):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("90.00"))
    review = _review(contract, inspector, measurement)
    client.force_login(approver)

    response = client.delete(f"/api/v1/management/indicators/{indicator.pk}/")

    assert response.status_code == 405
    assert PerformanceIndicator.objects.filter(pk=indicator.pk).exists()
    assert IndicatorMeasurement.objects.filter(pk=measurement.pk).exists()
    assert review.measurements.count() == 1


def test_measurements_are_protected_from_the_cascade_of_their_indicator(unit, user_factory):
    from django.db.models import ProtectedError

    inspector, approver, _, indicator = _contract_case(unit, user_factory)
    draft = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.95"),
        measured_by=inspector,
    )

    with pytest.raises(ProtectedError):
        indicator.delete()
    assert IndicatorMeasurement.objects.filter(pk=draft.pk).exists()


def test_api_does_not_delete_contract_instruments_assignments_obligations_or_appropriations(
    client, unit, user_factory
):
    from datetime import date

    from core.models import RoleAssignment
    from governance.models import (
        BudgetAppropriation,
        ContractAssignment,
        ContractInstrument,
        ContractObligation,
    )

    contract = Contract.objects.create(
        number="23", year=2026, object="Kept", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    instrument = ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(2026, 1, 1),
        end_date=date(2027, 1, 1),
        value=Decimal("1000"),
    )
    assignment = ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Manager")
    obligation = ContractObligation.objects.create(contract=contract, title="t", description="d")
    appropriation = BudgetAppropriation.objects.create(
        fiscal_year=2026, unit=unit, code="DEL-01", name="IT", initial_amount=Decimal("1000")
    )
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)

    kept = {
        f"/api/v1/portfolio/contracts/instruments/{instrument.pk}/": ContractInstrument,
        f"/api/v1/portfolio/contracts/responsible-people/{assignment.pk}/": ContractAssignment,
        f"/api/v1/portfolio/contracts/obligations/{obligation.pk}/": ContractObligation,
        f"/api/v1/management/finance/appropriations/{appropriation.pk}/": BudgetAppropriation,
    }
    for url, model in kept.items():
        assert client.delete(url).status_code == 405, url
        assert model.objects.count() == 1, url
    contract.refresh_from_db()
    assert contract.current_value == Decimal("1000.0000")


def test_api_still_deletes_a_draft_contract_review_in_an_open_contract(client, unit, user_factory):
    inspector, _, contract, _ = _contract_case(unit, user_factory)
    draft = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Draft.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    client.force_login(inspector)

    assert client.delete(f"/api/v1/portfolio/contracts/performance-reviews/{draft.pk}/").status_code == 204
    assert not ContractPerformanceReview.objects.filter(pk=draft.pk).exists()


def _review_post(measurement, **extra):
    return {
        "kind": "PERIODIC",
        **{
            key: value.isoformat() for key, value in month_period(timezone.localdate().replace(day=1)).items()
        },
        "summary": "Corrected analysis",
        "gross_amount": "1000",
        "recommendation": AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        "measurements": [str(measurement.pk)],
        **extra,
    }


@pytest.mark.parametrize("gross", ["", "abc", "-5"])
def test_unusable_gross_value_is_a_form_error_not_a_server_error(client, unit, user_factory, gross):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("90.00"))
    client.force_login(inspector)
    response = client.post(
        reverse("management:contract-review-create", args=[contract.pk]),
        _review_post(measurement, gross_amount=gross),
    )
    assert response.status_code == 200
    assert "gross_amount" in response.context["form"].errors
    assert not contract.performance_reviews.exists()


@pytest.mark.locale("pt-br")
def test_dot_decimal_gross_value_in_portuguese_is_a_form_error(client, unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("90.00"))
    client.force_login(inspector)
    response = client.post(
        reverse("management:contract-review-create", args=[contract.pk]),
        _review_post(measurement, gross_amount="1000.50"),
    )
    assert response.status_code == 200
    assert "gross_amount" in response.context["form"].errors


def test_negative_gross_value_through_the_api_names_the_field(client, unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("90.00"))
    client.force_login(inspector)
    response = client.post(
        "/api/v1/portfolio/contracts/performance-reviews/",
        {**_review_post(measurement, gross_amount="-5"), "contract": str(contract.pk)},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "gross_amount" in response.json()["error"]["detail"]
    assert "review_gross_nonnegative" not in response.content.decode()


def test_returned_review_can_lower_its_gross_value_below_the_old_deduction(client, unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(
        unit, user_factory, missed_percent=Decimal("30.00")
    )
    measurement = _approved_measurement(indicator, inspector, approver, value=Decimal("90.00"))
    review = _review(contract, inspector, measurement)
    submit_contract_review(review, inspector, approver)
    review.refresh_from_db()
    assert review.deduction_amount > Decimal("200")
    return_contract_review(review, approver, reason="The gross value is 200")
    client.force_login(inspector)
    response = client.post(
        reverse("management:contract-review-edit", args=[contract.pk, review.pk]),
        _review_post(measurement, gross_amount="200"),
    )
    assert response.status_code == 302
    review.refresh_from_db()
    assert review.gross_amount == Decimal("200")


def test_submitting_a_deduction_above_the_gross_value_is_still_refused(unit, user_factory):
    inspector, approver, contract, indicator = _contract_case(unit, user_factory)
    measurement = _approved_measurement(
        indicator, inspector, approver, value=Decimal("99.00"), deduction=Decimal("80.00")
    )
    review = _review(contract, inspector, measurement, gross_amount=Decimal("60.00"))
    review.deduction_override_reason = "Clause 9.2 doubles the deduction for repeated outages."
    review.save()
    with pytest.raises(ValidationError, match="cannot exceed the gross value"):
        submit_contract_review(review, inspector, approver)


@pytest.mark.parametrize(
    ("form_class", "absent", "present"),
    [
        (ContractPerformanceReviewForm, "deduction_amount", "summary"),
        (ReversalForm, "quantity", "reason"),
    ],
)
def test_error_keyed_to_a_field_the_form_lacks_becomes_a_form_error(form_class, absent, present):
    form = form_class({})
    assert form.errors and absent not in form.fields
    form.add_error(
        None,
        ValidationError({absent: "Not on this form.", present: "Stays here.", "__all__": "Whole form."}),
    )
    assert (form.non_field_errors()[-2], form.non_field_errors()[-1]) == ("Not on this form.", "Whole form.")
    assert form.errors[present][-1] == "Stays here."
    assert absent not in form.errors


@pytest.mark.locale("en")
def test_service_agreement_cannot_prepare_monitoring_on_a_closed_contract(release_setup, unit):
    from governance.services import service_management as services
    from governance.services.oversight import approve_measurement, submit_measurement
    from tests.support.releases import make_agreement, observation_values

    s = release_setup
    supplier = Supplier.objects.create(legal_name="Service supplier")
    contract = Contract.objects.create(
        number="SERVICE-9", year=2026, object="Service provision", supplier=supplier, unit=unit
    )
    agreement = make_agreement(s, unit, contract=contract)
    values = observation_values(s, unit, agreement, availability=Decimal("99.90"), resolution_minutes=80)
    values["quality"], values["response_minutes"] = "COMPLETE", 10
    record = services.ingest_observation(actor=s["actor"], values=values)
    plan_execution(indicator=agreement.indicator)
    submit_measurement(record.measurement, s["actor"], s["reviewer"])
    approve_measurement(record.measurement, s["reviewer"])
    Contract.objects.filter(pk=contract.pk).update(status="CLOSED", active=False)
    agreement.refresh_from_db()
    with pytest.raises(ValidationError, match="A closed contract is read-only"):
        services.prepare_contract_review(
            actor=s["actor"],
            agreement=agreement,
            reference_month=timezone.localdate().replace(day=1),
            gross_amount=Decimal("100"),
            recommendation="ACCEPT",
            notes="Review imported service evidence",
        )
    assert not ContractPerformanceReview.objects.filter(contract=contract).exists()


def _draft(contract, preparer, **values):
    return ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=preparer,
        summary="Draft.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
        **values,
    )


def _open_review_tasks(user):
    from work.models import TERMINAL_TASK_STATUSES, Task

    return Task.objects.filter(assignee=user, title__startswith="Monitoring record").exclude(
        status__in=TERMINAL_TASK_STATUSES
    )


@pytest.mark.locale("en")
@pytest.mark.parametrize("through", ["page", "api"])
def test_deleting_a_draft_review_closes_the_preparer_task(
    client, unit, user_factory, through, django_capture_on_commit_callbacks
):
    inspector, _, contract, _ = _contract_case(unit, user_factory)
    review = _draft(contract, inspector)
    assert _open_review_tasks(inspector).count() == 1
    client.force_login(inspector)
    # The task is settled once the delete commits.
    with django_capture_on_commit_callbacks(execute=True):
        if through == "page":
            client.post(reverse("management:contract-review-delete", args=[review.pk]))
        else:
            client.delete(f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/")
    assert not ContractPerformanceReview.objects.filter(pk=review.pk).exists()
    assert not _open_review_tasks(inspector).exists()


@pytest.mark.locale("en")
@pytest.mark.parametrize("state", ["DRAFT", "RETURNED"])
def test_preparer_can_be_reassigned_and_takes_the_task(unit, user_factory, state):
    from governance.services.oversight import reassign_contract_preparer

    inspector, approver, contract, _ = _contract_case(unit, user_factory)
    successor = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    review = _draft(contract, inspector, state=state)
    reassign_contract_preparer(review, approver, successor, reason="The preparer left the team.")
    review.refresh_from_db()
    assert review.prepared_by_id == successor.pk
    assert not _open_review_tasks(inspector).exists()
    assert _open_review_tasks(successor).count() == 1


@pytest.mark.locale("en")
def test_preparer_reassignment_refuses_the_wrong_state_actor_or_successor(unit, other_unit, user_factory):
    from governance.services.oversight import reassign_contract_preparer

    inspector, approver, contract, _ = _contract_case(unit, user_factory)
    successor = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    outsider = user_factory(role=Role.CONTRACT_INSPECTOR, unit=other_unit)
    inactive = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    inactive.is_active = False
    inactive.save()
    review = _draft(contract, inspector)
    reason = "The preparer left the team."
    with pytest.raises(ValidationError, match="permission to reassign"):
        reassign_contract_preparer(review, user_factory(role=None), successor, reason=reason)
    review_only_role = AccessRole.objects.create(code="REVIEW_ONLY_TEST", name="Review only")
    review_only_role.capabilities.set(
        Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.CONTRACTS_INSPECT_REVIEW)
        )
    )
    review_only = user_factory(role=review_only_role, unit=unit)
    for bad in (outsider, inactive, review_only):
        with pytest.raises(ValidationError, match="not eligible"):
            reassign_contract_preparer(review, approver, bad, reason=reason)
    with pytest.raises(ValidationError, match="different"):
        reassign_contract_preparer(review, approver, inspector, reason=reason)
    with pytest.raises(ValidationError, match="reason"):
        reassign_contract_preparer(review, approver, successor, reason=" ")
    ContractPerformanceReview.objects.filter(pk=review.pk).update(state="REVIEW", reviewer=approver)
    with pytest.raises(ValidationError, match="draft or returned"):
        reassign_contract_preparer(review, approver, successor, reason=reason)


@pytest.mark.locale("en")
def test_preparer_reassignment_through_the_page_and_the_api(client, unit, user_factory):
    inspector, approver, contract, _ = _contract_case(unit, user_factory)
    first, second = (user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit) for _ in range(2))
    review = _draft(contract, inspector)
    client.force_login(approver)
    page = reverse("management:contract-review-reassign-preparer", args=[review.pk])
    assert client.post(page, {"preparer": first.pk, "reason": "Left the team."}).status_code == 302
    review.refresh_from_db()
    assert review.prepared_by_id == first.pk
    api = f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/reassign-preparer/"
    response = client.post(
        api, {"preparer": second.pk, "reason": "On leave."}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    review.refresh_from_db()
    assert review.prepared_by_id == second.pk
    client.force_login(user_factory(role=None))
    assert client.post(
        api, {"preparer": first.pk, "reason": "No."}, content_type="application/json"
    ).status_code in {403, 404}
    assert client.post(page, {"preparer": first.pk, "reason": "No."}).status_code == 403
    client.force_login(approver)
    detail = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert (
        reverse("management:contract-review-reassign-preparer", args=[review.pk]).encode() in detail.content
    )


def test_admin_bulk_delete_keeps_an_approved_measurement(client, unit, user_factory):
    from tests.support.client import staff_user

    inspector, approver, _contract, indicator = _contract_case(unit, user_factory)
    approved = _approved_measurement(indicator, inspector, approver, value=Decimal("100.00"))
    previous_end = approved.period_start - timedelta(days=1)
    draft = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=previous_end.replace(day=1),
        period_end=previous_end,
        actual_value=Decimal("100.00"),
        measured_by=inspector,
    )
    client.force_login(staff_user(user_factory, unit, "GOVERNANCE_MANAGER"))

    def bulk_delete(measurement):
        return client.post(
            reverse("admin:governance_indicatormeasurement_changelist"),
            {"action": "delete_selected", "_selected_action": [str(measurement.pk)], "post": "yes"},
        )

    # The same admin deletes a draft, so the refusal below is the approved-measurement guard.
    assert bulk_delete(draft).status_code == 302
    assert not IndicatorMeasurement.objects.filter(pk=draft.pk).exists()
    assert bulk_delete(approved).status_code == 403
    assert IndicatorMeasurement.objects.filter(pk=approved.pk).exists()


def test_admin_keeps_measurements_and_evaluations_in_review_or_approved_read_only(rf, unit, user_factory):
    from types import SimpleNamespace

    from django.contrib import admin

    from governance.models import MeasurementState, SupplierEvaluation
    from tests.support.client import staff_user

    inspector, approver, _contract, indicator = _contract_case(unit, user_factory)
    approved = _approved_measurement(indicator, inspector, approver, value=Decimal("100.00"))
    request = rf.get("/")
    request.user = staff_user(user_factory, unit, "GOVERNANCE_MANAGER")
    measurements = admin.site._registry[IndicatorMeasurement]
    for state, editable in (
        (MeasurementState.DRAFT, True),
        (MeasurementState.RETURNED, True),
        (MeasurementState.REVIEW, False),
        (MeasurementState.APPROVED, False),
    ):
        approved.state = state
        assert measurements.has_change_permission(request, approved) is editable, state
        assert measurements.has_delete_permission(request, approved) is editable, state
        assert measurements.has_view_permission(request, approved)
    evaluations = admin.site._registry[SupplierEvaluation]
    for state, editable in ((MeasurementState.DRAFT, True), (MeasurementState.REVIEW, False)):
        evaluation = SimpleNamespace(unit_id=unit.pk, state=state)
        assert evaluations.has_change_permission(request, evaluation) is editable, state
        assert evaluations.has_delete_permission(request, evaluation) is editable, state
