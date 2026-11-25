from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import BackgroundJob, Notification, Role
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractPerformanceReview,
    ContractStatus,
    GovernanceSettings,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    InstrumentType,
    MeasurementState,
    PerformanceIndicator,
    ReferenceValueKind,
    RenewalState,
)
from governance.models import (
    ContractRenewalDecision as Decision,
)
from governance.services.contracts import schedule_renewal_alerts
from governance.services.oversight import approve_contract_review, submit_contract_review
from tests.support.contract_integrity import month_period
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as _fixture_supplier
from tests.support.financial_permissions import grant_financial_operator
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution

contract = _fixture_contract
supplier = _fixture_supplier


def _imr_indicator(unit, owner, contract, *, code, weight, active=True):
    return PerformanceIndicator.objects.create(
        code=code,
        name=code,
        description="Test indicator",
        unit=unit,
        owner=owner,
        contract=contract,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Monthly calculation.",
        weight=Decimal(weight),
        active=active,
    )


def _approved_measurement(indicator, owner, actual):
    plan_execution(indicator=indicator)
    return IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal(actual),
        measured_by=owner,
        state=MeasurementState.APPROVED,
        approved_by=owner,
    )


@pytest.mark.django_db
def test_current_value_uses_latest_instrument_and_validity_uses_latest_addendum(contract):
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today - timedelta(days=365),
        end_date=today + timedelta(days=30),
        value=Decimal("100.00"),
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=4,
        start_date=today - timedelta(days=60),
        end_date=today + timedelta(days=500),
        value=Decimal("200.00"),
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.APOSTILLE,
        sequence=1,
        start_date=today - timedelta(days=10),
        value=Decimal("250.00"),
    )
    contract.refresh_from_db()
    assert contract.current_value == Decimal("250.00")
    assert contract.current_end_date == today + timedelta(days=500)
    # Without the addendum the term falls back to the original.
    contract.instruments.get(instrument_type=InstrumentType.ADDENDUM).delete()
    contract.refresh_from_db()
    assert contract.current_end_date == today + timedelta(days=30)


@pytest.mark.django_db
def test_an_undated_addendum_sets_both_the_term_and_the_value(contract):
    today = timezone.localdate()
    for sequence, start, value in (
        (0, today, "1000.00"),
        (1, today + timedelta(days=30), "1200.00"),
        (2, None, "1500.00"),
    ):
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL if sequence == 0 else InstrumentType.ADDENDUM,
            sequence=sequence,
            start_date=start,
            end_date=today + timedelta(days=365 * (sequence + 1)),
            value=Decimal(value),
        )
    contract.refresh_from_db()
    # The addenda follow their numbering for the value as for the term, signed or not.
    assert contract.current_end_date == today + timedelta(days=365 * 3)
    assert contract.current_value == Decimal("1500.00")


@pytest.mark.django_db
def test_an_undated_administrative_change_follows_every_dated_instrument(contract):
    """G22: an undated apostille sorted as the earliest date, so a dated addendum kept setting the value."""
    today = timezone.localdate()
    for kind, sequence, signed, value in (
        (InstrumentType.ORIGINAL, 0, today, "1000.00"),
        (InstrumentType.ADDENDUM, 1, today + timedelta(days=30), "1200.00"),
        (InstrumentType.APOSTILLE, 1, None, "1300.00"),
    ):
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=kind,
            sequence=sequence,
            signed_at=signed,
            start_date=today if kind == InstrumentType.ORIGINAL else None,
            end_date=today + timedelta(days=365 * (sequence + 1))
            if kind != InstrumentType.APOSTILLE
            else None,
            value=Decimal(value),
        )
    contract.refresh_from_db()
    assert contract.current_value == Decimal("1300.00")


@pytest.mark.django_db
def test_administrative_change_has_no_end_date(contract):
    from django.core.exceptions import ValidationError
    from django.db import IntegrityError, transaction

    apostille = ContractInstrument(
        contract=contract,
        instrument_type=InstrumentType.APOSTILLE,
        sequence=1,
        start_date=timezone.localdate(),
        end_date=timezone.localdate() + timedelta(days=365),
        value=Decimal("250.00"),
    )
    with pytest.raises(ValidationError) as error:
        apostille.full_clean()
    assert list(error.value.message_dict) == ["end_date"]
    with pytest.raises(IntegrityError), transaction.atomic():
        apostille.save()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("days", "status", "decision", "started", "expected"),
    [
        (-1, ContractStatus.NORMAL, Decision.UNDECIDED, False, RenewalState.EXPIRED),
        (30, ContractStatus.NORMAL, Decision.UNDECIDED, False, RenewalState.URGENT),
        (150, ContractStatus.NORMAL, Decision.UNDECIDED, False, RenewalState.START),
        (300, ContractStatus.NORMAL, Decision.UNDECIDED, False, RenewalState.ON_TRACK),
        (30, ContractStatus.NORMAL, Decision.RENEW, False, RenewalState.RENEWING),
        (30, ContractStatus.NORMAL, Decision.UNDECIDED, True, RenewalState.RENEWING),
        (30, ContractStatus.SUSPENDED, Decision.RENEW, False, RenewalState.RENEWING),
        (30, ContractStatus.NORMAL, Decision.NEW_PROCUREMENT, False, RenewalState.NEW_PROCUREMENT),
        (300, ContractStatus.NORMAL, Decision.NEW_PROCUREMENT, False, RenewalState.NEW_PROCUREMENT),
        (30, ContractStatus.NORMAL, Decision.NEW_PROCUREMENT, True, RenewalState.NEW_PROCUREMENT),
        (-1, ContractStatus.NORMAL, Decision.NEW_PROCUREMENT, True, RenewalState.EXPIRED),
        (None, ContractStatus.NORMAL, Decision.NEW_PROCUREMENT, True, RenewalState.NO_DATE),
        (30, ContractStatus.NORMAL, Decision.WILL_NOT_RENEW, True, RenewalState.NO_RENEWAL),
        # Not renewing still leaves an expired contract to close.
        (-1, ContractStatus.NORMAL, Decision.WILL_NOT_RENEW, False, RenewalState.EXPIRED),
        (None, ContractStatus.NORMAL, Decision.WILL_NOT_RENEW, False, RenewalState.NO_RENEWAL),
        (-1, ContractStatus.CLOSED, Decision.WILL_NOT_RENEW, False, RenewalState.NO_RENEWAL),
        (30, ContractStatus.CLOSED, Decision.RENEW, True, RenewalState.NO_RENEWAL),
    ],
)
def test_renewal_rules(contract, days, status, decision, started, expected):
    from governance.services.attention import _with_contract_renewal_state

    GovernanceSettings.objects.update_or_create(
        singleton=1, defaults={"start_renewal_days": 180, "urgent_renewal_days": 120}
    )
    today = timezone.localdate()
    contract.current_end_date = today + timedelta(days=days) if days is not None else None
    contract.status = status
    contract.renewal_decision = decision
    contract.renewal_started_at = today if started else None
    contract.save(
        update_fields=["current_end_date", "status", "renewal_decision", "renewal_started_at", "updated_at"]
    )
    assert contract.renewal_state == expected
    annotated = _with_contract_renewal_state(
        Contract.objects.filter(pk=contract.pk), today=today, settings=GovernanceSettings.load()
    ).get()
    assert annotated._dashboard_renewal_state == expected


@pytest.mark.django_db
def test_alerts_are_deduplicated_and_enqueued(contract, user_factory, unit):
    manager = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    manager.email = "manager@example.gov.br"
    manager.save()
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Manager",
        user=manager,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=90)
    contract.current_value = Decimal("500.00")
    contract.save(update_fields=["current_end_date", "current_value", "updated_at"])
    assert schedule_renewal_alerts()["created"] == 1
    assert schedule_renewal_alerts()["created"] == 0
    assert BackgroundJob.objects.filter(job_type="notification.email").count() == 1


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
@pytest.mark.parametrize(
    ("decision", "state", "label"),
    [
        (Decision.UNDECIDED, RenewalState.ON_TRACK, "Fora da janela de renovação"),
        (Decision.RENEW, RenewalState.RENEWING, "Em renovação"),
        (Decision.NEW_PROCUREMENT, RenewalState.NEW_PROCUREMENT, "Não renovar – nova contratação"),
    ],
)
def test_contract_term_state_in_list_detail_and_export(
    client, contract, user_factory, decision, state, label
):
    import csv
    import io

    from core.localization import organization_locale
    from governance.models import ExportRequest
    from governance.services.exports import generate_export

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    contract.renewal_decision = decision
    contract.current_end_date = timezone.localdate() + timedelta(days=400)
    contract.save(update_fields=["current_end_date", "renewal_decision", "updated_at"])
    client.force_login(actor)
    # Any renewal situation stays under the default "Active" lifecycle tab.
    response = client.get(reverse("management:contract-list"), {"state": state})
    assert response.status_code == 200
    assert list(response.context["page"].object_list) == [contract]
    assert '<th scope="col">Prazo e renovação</th>' in response.content.decode()
    assert f">{label}</span>" in response.content.decode()
    assert "<th>Em renovação</th>" not in response.content.decode()
    detail = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert detail.status_code == 200
    assert f"<dt>Prazo e renovação</dt><dd>{label}</dd>" in detail.text
    with organization_locale(language="pt-br"):
        export = ExportRequest.objects.create(requested_by=actor, format="CSV")
    generate_export(export)
    rows = list(csv.reader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";"))
    assert rows[0][11] == "Prazo e renovação"
    assert rows[1][11] == label


@pytest.mark.django_db
def test_contract_list_cards_label_term_and_value_on_phones(client, contract, user_factory):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit))
    html = client.get(reverse("management:contract-list")).content.decode()
    assert 'class="panel ui-table-scroll operational-table"' in html
    for label in ("Supplier", "End of validity", "Term and renewal", "Current value"):
        assert f'data-label="{label}"' in html


@pytest.mark.django_db
def test_close_contract_requires_reason_warns_and_derives_active_and_phase(contract, unit, user_factory):
    from django.core.exceptions import ValidationError

    from governance.models import ContractObligation
    from governance.services.contracts import close_contract, close_contract_warnings, reopen_contract

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    ContractObligation.objects.create(
        contract=contract, title="Monthly report", description="Monthly delivery."
    )

    warnings = close_contract_warnings(contract)
    assert any("pending obligation" in str(issue) for issue in warnings)

    with pytest.raises(ValidationError, match="reason for"):
        close_contract(
            actor=manager, contract=contract, reason="", objectives="Delivered.", lessons_learned="None."
        )
    with pytest.raises(ValidationError, match="final report"):
        close_contract(
            actor=manager, contract=contract, reason="Done.", objectives=" ", lessons_learned="None."
        )

    closed = close_contract(
        actor=manager,
        contract=contract,
        reason="Deliverable delivered and accepted.",
        objectives="Delivered.",
        lessons_learned="None.",
    )
    assert (closed.status, closed.active, closed.phase) == (ContractStatus.CLOSED, False, "CLOSED")

    with pytest.raises(ValidationError, match="is already closed"):
        close_contract(
            actor=manager, contract=closed, reason="Again.", objectives="Delivered.", lessons_learned="None."
        )

    with pytest.raises(ValidationError, match="reason for"):
        reopen_contract(actor=manager, contract=closed, reason="")

    reopened = reopen_contract(actor=manager, contract=closed, reason="Execution resumed.")
    assert (reopened.status, reopened.active) == (ContractStatus.NORMAL, True)
    assert reopened.phase != "CLOSED"


@pytest.mark.django_db
def test_reopen_contract_restores_the_phase_it_had_before_closing(contract, unit, user_factory):
    from governance.models import ContractPhase
    from governance.services.contracts import close_contract, reopen_contract

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    contract.phase = ContractPhase.PROCUREMENT
    contract.save(update_fields=["phase", "updated_at"])

    closed = close_contract(
        actor=manager,
        contract=contract,
        reason="Deliverable delivered and accepted.",
        objectives="Delivered.",
        lessons_learned="None.",
    )
    assert closed.phase == ContractPhase.CLOSED

    reopened = reopen_contract(actor=manager, contract=closed, reason="Execution resumed.")
    assert reopened.phase == ContractPhase.PROCUREMENT


@pytest.mark.django_db
def test_contract_api_rejects_status_bypass_and_close_reopen_actions_require_reason(
    client, contract, unit, user_factory
):
    from core.models import AuditEvent

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(manager)
    detail_url = f"/api/v1/portfolio/contracts/{contract.pk}/"
    close_url = f"{detail_url}close/"
    reopen_url = f"{detail_url}reopen/"

    bypass_close = client.patch(
        detail_url, {"status": ContractStatus.CLOSED}, content_type="application/json"
    )
    assert bypass_close.status_code == 400
    contract.refresh_from_db()
    assert contract.status == ContractStatus.NORMAL

    missing_reason = client.post(close_url, {}, content_type="application/json")
    assert missing_reason.status_code == 400

    without_report = client.post(close_url, {"reason": "Delivered."}, content_type="application/json")
    assert without_report.status_code == 400
    closed = client.post(
        close_url,
        {
            "reason": "Deliverable delivered and accepted.",
            "final_objectives": "All services delivered.",
            "final_lessons_learned": "Plan the transition earlier.",
            "final_report_url": "https://docs.example.invalid/final-report",
        },
        content_type="application/json",
    )
    assert closed.status_code == 200, closed.content
    body = closed.json()
    assert (body["status"], body["active"]) == (ContractStatus.CLOSED, False)
    assert (body["final_objectives"], body["final_report_url"]) == (
        "All services delivered.",
        "https://docs.example.invalid/final-report",
    )
    from governance.serializers import ContractSerializer

    assert all(
        ContractSerializer().fields[name].read_only for name in ("final_objectives", "final_report_url")
    )
    assert "warnings" in body
    contract.refresh_from_db()
    assert contract.status == ContractStatus.CLOSED
    assert AuditEvent.objects.filter(
        object_type="governance.contract", object_id=str(contract.pk), action="WORKFLOW_CLOSE"
    ).exists()

    bypass_reopen = client.patch(
        detail_url, {"status": ContractStatus.NORMAL}, content_type="application/json"
    )
    assert bypass_reopen.status_code == 400

    reopened = client.post(reopen_url, {"reason": "Execution resumed."}, content_type="application/json")
    assert reopened.status_code == 200, reopened.content
    assert reopened.json()["status"] == ContractStatus.NORMAL
    assert AuditEvent.objects.filter(
        object_type="governance.contract", object_id=str(contract.pk), action="WORKFLOW_REOPEN"
    ).exists()


@pytest.mark.django_db
def test_alerts_reach_substitute_inspector(contract, user_factory):
    substitute = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    substitute.email = "substitute@example.gov.br"
    substitute.save()
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
        name="Substitute inspector",
        user=substitute,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=90)
    contract.current_value = Decimal("500.00")
    contract.save(update_fields=["current_end_date", "current_value", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 1
    assert Notification.objects.filter(recipient=substitute).exists()


@pytest.mark.django_db
def test_assignment_form_derives_name_from_user_and_warns_when_no_user(client, contract, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    person = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    person.first_name, person.last_name = "Maria", "Souza"
    person.save()
    outsider, reader = user_factory(role=None), user_factory(role=Role.VIEWER, unit=contract.unit)
    client.force_login(inspector)
    create_url = reverse("management:assignment-create", args=[contract.pk])

    # Only people who can record the inspection in the contract unit are offered.
    users = client.get(create_url).context["form"].fields["user"].queryset
    assert person in users and outsider not in users and reader not in users
    response = client.post(create_url, {"role": "MANAGER", "name": "", "user": outsider.pk, "active": "on"})
    assert response.status_code == 200 and "user" in response.context["form"].errors

    # A selected user derives the name automatically; the name field is not required.
    response = client.post(create_url, {"role": "MANAGER", "name": "", "user": person.pk, "active": "on"})
    assert response.status_code == 302
    managed = ContractAssignment.objects.get(role="MANAGER")
    assert managed.name == "Maria Souza"
    # The designated person learns where the contract is.
    notice = Notification.objects.get(recipient=person)
    assert notice.link == reverse("management:contract-detail", args=[contract.pk])
    assert contract.display_number in notice.title

    # Without a user, the name is required for the external person responsible.
    response = client.post(
        create_url,
        {"role": "INSPECTOR", "name": "", "active": "on", "starts_on": "2026-02-01", "ends_on": "2026-01-01"},
    )
    assert response.status_code == 200
    assert "name" in response.context["form"].errors
    assert "ends_on" in response.context["form"].errors

    response = client.post(
        create_url,
        {
            "role": "INSPECTOR",
            "name": "External inspector",
            "active": "on",
            "act_reference": "Ordinance 12/2026",
            "starts_on": "2026-01-01",
            "ends_on": "2026-12-31",
        },
    )
    assert response.status_code == 302
    external = ContractAssignment.objects.get(role="INSPECTOR")
    assert external.name == "External inspector"
    assert external.act_reference == "Ordinance 12/2026"

    detail = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert "ui-tone-warning" in detail.content.decode()


@pytest.mark.django_db
def test_alerts_catch_up_after_a_missed_milestone(contract, user_factory):
    manager = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Manager",
        user=manager,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=88)
    contract.save(update_fields=["current_end_date", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 1
    assert schedule_renewal_alerts()["created"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "decision"),
    [(ContractStatus.CLOSED, Decision.UNDECIDED), (ContractStatus.NORMAL, Decision.WILL_NOT_RENEW)],
)
def test_alerts_skip_contracts_without_renewal(contract, user_factory, status, decision):
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Manager",
        user=user_factory(role=None),
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=30)
    contract.status = status
    contract.renewal_decision = decision
    contract.save(update_fields=["current_end_date", "status", "renewal_decision", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 0


@pytest.mark.django_db
def test_moving_instrument_recalculates_previous_contract(contract):
    other = Contract.objects.create(
        number="11", year=2026, object="Other", supplier=contract.supplier, unit=contract.unit
    )
    end_date = timezone.localdate() + timedelta(days=30)
    instrument = ContractInstrument.objects.create(
        contract=contract, instrument_type=InstrumentType.ORIGINAL, value=Decimal("100.00"), end_date=end_date
    )
    instrument.contract = other
    instrument.save()

    contract.refresh_from_db()
    other.refresh_from_db()
    assert (contract.current_value, contract.current_end_date) == (None, None)
    assert (other.current_value, other.current_end_date) == (Decimal("100.00"), end_date)


@pytest.mark.django_db
def test_weighted_attainment_math_and_zero_weight_case(contract, unit, user_factory):
    owner = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    met_indicator = _imr_indicator(unit, owner, contract, code="SLA-MET", weight="60.00")
    missed_indicator = _imr_indicator(unit, owner, contract, code="SLA-MISS", weight="40.00")
    inactive_indicator = _imr_indicator(unit, owner, contract, code="SLA-OFF", weight="50.00", active=False)

    met_measurement = _approved_measurement(met_indicator, owner, "99.50")
    missed_measurement = _approved_measurement(missed_indicator, owner, "10.00")
    _approved_measurement(inactive_indicator, owner, "99.50")

    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=owner,
        summary="Test review.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
    )
    review.measurements.set([met_measurement, missed_measurement])

    # 60% of the active weight (the MET indicator) out of 100% active weight total.
    assert review.weighted_attainment == Decimal("60.00")

    met_indicator.active = False
    met_indicator.save()
    missed_indicator.active = False
    missed_indicator.save()

    # No active indicators left on the contract: attainment is undefined, not zero.
    assert review.weighted_attainment is None


@pytest.mark.django_db
def test_weighted_attainment_frozen_on_approval(contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    indicator = _imr_indicator(unit, inspector, contract, code="SLA-FROZEN", weight="100.00")
    measurement = _approved_measurement(indicator, inspector, "99.50")

    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Test review.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    review.measurements.add(measurement)
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()

    assert review.weighted_attainment == Decimal("100.00")
    assert review.evidence_snapshot["weighted_attainment"] == "100.00"

    # Deactivating the indicator afterwards must not move the frozen, historical figure.
    indicator.active = False
    indicator.save()
    review.refresh_from_db()
    assert review.weighted_attainment == Decimal("100.00")


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_detail_warns_when_active_indicator_weights_not_100(client, contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    _imr_indicator(unit, inspector, contract, code="SLA-PARTIAL", weight="60.00")

    client.force_login(inspector)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))

    assert response.status_code == 200
    assert "not 100%" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_child_form_title_is_a_full_sentence(client, contract, unit, user_factory):
    # The title used to be built as gettext("Edit") + " " + label, which cannot be
    # reordered or agree in gender/number when translated.
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    client.force_login(inspector)

    create_response = client.get(reverse("management:instrument-create", args=[contract.pk]))
    assert create_response.status_code == 200
    assert "<h1>Add instrument</h1>" in create_response.content.decode()

    instrument = ContractInstrument.objects.create(
        contract=contract, instrument_type=InstrumentType.ORIGINAL, value=Decimal("100.00")
    )
    edit_response = client.get(reverse("management:instrument-edit", args=[contract.pk, instrument.pk]))
    assert edit_response.status_code == 200
    assert "<h1>Edit instrument</h1>" in edit_response.content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_heading_shows_number_and_subject(client, contract, unit, user_factory):
    # The heading used to be the supplier's legal name; it must lead with the
    # contract number and subject matter instead, with the supplier as a chip.
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    client.force_login(inspector)

    response = client.get(reverse("management:contract-detail", args=[contract.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    assert contract.display_number in content
    assert contract.object in content
    assert f"<h1>{contract.supplier.legal_name}</h1>" not in content


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("entry_type", "amount", "valid"),
    [
        ("COMMITMENT", "-100", False),
        ("PAYMENT", "0", False),
        ("SETTLEMENT", "10", True),
        ("ADJUSTMENT", "-50", True),
        ("ADJUSTMENT", "0", False),
    ],
)
def test_financial_entries_only_go_negative_as_adjustments(contract, entry_type, amount, valid):
    from django.core.exceptions import ValidationError

    from governance.models import FinancialEntry

    entry = FinancialEntry(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type=entry_type,
        reference="NE-1",
        occurred_on=timezone.localdate(),
        amount=Decimal(amount),
        fiscal_year=2026,
    )
    if valid:
        entry.full_clean()
    else:
        with pytest.raises(ValidationError, match="amount|adjustment"):
            entry.full_clean()


def _ledger_entry(contract, entry_type, amount, **extra):
    from governance.models import FinancialEntry

    return FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type=entry_type,
        reference=f"{entry_type}-{FinancialEntry.objects.count()}",
        occurred_on=timezone.localdate(),
        amount=Decimal(amount),
        fiscal_year=timezone.localdate().year,
        **extra,
    )


@pytest.mark.django_db
def test_close_warnings_separate_unrecognized_from_unpaid_amounts(contract):
    from core.localization import format_money
    from governance.services.contracts import close_contract_warnings

    for entry_type, amount in (("COMMITMENT", "500"), ("SETTLEMENT", "300"), ("PAYMENT", "100")):
        _ledger_entry(contract, entry_type, amount)
    warnings = [str(issue) for issue in close_contract_warnings(contract)]
    assert f"A committed amount of {format_money(Decimal('200'))} is not yet recognized." in warnings
    assert f"There is a recognized amount not yet paid of {format_money(Decimal('200'))}." in warnings


@pytest.mark.django_db
def test_payment_above_recognized_obligations_is_rejected_on_any_contract_entry(contract):
    from django.core.exceptions import ValidationError

    _ledger_entry(contract, "COMMITMENT", "500")
    _ledger_entry(contract, "SETTLEMENT", "100")
    with pytest.raises(ValidationError, match="payment exceeds what this contract has recognized"):
        _ledger_entry(contract, "PAYMENT", "150")
    payment = _ledger_entry(contract, "PAYMENT", "100")
    _ledger_entry(contract, "REVERSAL", "100", reversal_of=payment)
    _ledger_entry(contract, "ADJUSTMENT", "-50")


@pytest.mark.django_db
def test_commitment_above_contract_value_is_flagged(contract):
    from governance.management_views.contracts import financial_consistency_warnings
    from governance.models import FinancialEntry

    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today,
        end_date=today + timedelta(days=365),
        value=Decimal("100.00"),
    )
    FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        reference="NE-1",
        occurred_on=today,
        amount=Decimal("150.00"),
        fiscal_year=today.year,
    )
    contract.refresh_from_db()
    assert "Commitments exceed the contract value." in financial_consistency_warnings(contract)


@pytest.mark.django_db
def test_renewal_decision_needs_window_and_recent_approved_evaluation(contract, user_factory):
    from django.core.exceptions import ValidationError

    from governance.models import SupplierEvaluation

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(  # ends in 90 days: the decision is overdue
        contract=contract, instrument_type=InstrumentType.ORIGINAL, end_date=today + timedelta(days=90)
    )
    contract.refresh_from_db()

    def evaluation(ends, state="APPROVED"):
        return SupplierEvaluation.objects.create(
            supplier=contract.supplier,
            unit=contract.unit,
            contract=contract,
            evaluator=actor,
            period_start=ends - timedelta(days=180),
            period_end=ends,
            quality_score=4,
            timeliness_score=4,
            support_score=4,
            compliance_score=4,
            state=state,
            approved_by=actor if state == "APPROVED" else None,
        )

    contract.renewal_decision = Decision.RENEW
    for basis in (None, evaluation(today - timedelta(days=400)), evaluation(today, state="DRAFT")):
        contract.renewal_evaluation = basis
        with pytest.raises(ValidationError) as error:
            contract.full_clean()
        assert "renewal_evaluation" in error.value.message_dict
    contract.renewal_evaluation = evaluation(today - timedelta(days=10))
    contract.full_clean()  # a late decision is allowed; the missing one was flagged as overdue
    contract.save()

    # Extending the term opens a new cycle, and it is too early to decide on it.
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        end_date=today + timedelta(days=400),
    )
    contract.refresh_from_db()
    assert (contract.renewal_decision, contract.renewal_evaluation) == (Decision.UNDECIDED, None)
    assert contract.renewal_state == RenewalState.ON_TRACK
    contract.renewal_decision = Decision.WILL_NOT_RENEW
    contract.renewal_evaluation = SupplierEvaluation.objects.get(period_end=today - timedelta(days=10))
    with pytest.raises(ValidationError) as error:
        contract.full_clean()
    assert list(error.value.message_dict) == ["renewal_decision"]

    # An ended term cannot be renewed, though not renewing can still be recorded.
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today - timedelta(days=1))
    contract.refresh_from_db()
    contract.renewal_evaluation = SupplierEvaluation.objects.get(period_end=today - timedelta(days=10))
    contract.renewal_decision = Decision.RENEW
    with pytest.raises(ValidationError, match="expired contract cannot be renewed"):
        contract.full_clean()
    contract.renewal_decision = Decision.NEW_PROCUREMENT
    contract.full_clean()


@pytest.mark.django_db
def test_new_contract_page_links_its_gaps_and_closes_in_a_dialog(client, contract, user_factory):
    from governance.models import ContractObligation

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    ContractObligation.objects.create(
        contract=contract, title="Monthly report", description="Monthly delivery."
    )
    client.force_login(manager)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    html = response.content.decode()
    action = response.context["next_action"]
    assert action["step"] == 1
    assert {issue.url for issue in action["pending"]} == {
        reverse("management:instrument-create", args=[contract.pk]),
        reverse("management:assignment-create", args=[contract.pk]),
    }
    assert 'aria-label="Add instrument"' in html
    match = re.search(r'<dialog\b[^>]*id="contract-close-dialog"[^>]*>(.*?)</dialog>', html, re.S)
    assert match is not None
    dialog = match[1]
    # The only target is implied, and the warnings sit where the closing is confirmed.
    assert '<input type="hidden" name="target" value="CLOSED">' in dialog and 'type="radio"' not in dialog
    assert "Before closing:" in dialog and "#contract-obligations" in dialog
    assert "Before closing:" not in html[: match.start()] + html[match.end() :]


@pytest.mark.django_db
def test_closed_contract_page_names_no_next_responsible_and_only_offers_settlement(
    client, contract, user_factory
):
    from governance.services.contracts import close_contract

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    close_contract(
        actor=manager, contract=contract, reason="Delivered.", objectives="Done.", lessons_learned="None."
    )
    client.force_login(manager)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert "Contract closed" in html and "Next in charge:" not in html
    assert "Add entry" not in html
    grant_financial_operator(manager, contract.unit)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert 'aria-label="Add financial entry"' not in html and "Add entry" in html


@pytest.mark.django_db
def test_editing_a_closed_contract_lands_on_its_readonly_record(client, contract, user_factory):
    from django.contrib.messages import get_messages

    from governance.services.contracts import close_contract

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    close_contract(
        actor=manager, contract=contract, reason="Delivered.", objectives="Done.", lessons_learned="None."
    )
    client.force_login(manager)
    response = client.get(reverse("management:contract-edit", args=[contract.pk]))
    assert response.status_code == 302
    assert response.url.split("?")[0] == reverse("management:contract-detail", args=[contract.pk])
    assert any("read-only; reopen" in str(item) for item in get_messages(response.wsgi_request))
    html = client.get(response.url).content.decode()
    assert "Reopen contract" in html


@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
@pytest.mark.django_db
def test_closed_contract_denial_keeps_its_lifecycle_reason_in_each_language(
    client, contract, user_factory, language
):
    from core.models import UserIdentity
    from governance.services.contracts import close_contract

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    UserIdentity.objects.filter(user=manager).update(preferred_language=language)
    close_contract(
        actor=manager, contract=contract, reason="Delivered.", objectives="Done.", lessons_learned="None."
    )
    client.force_login(manager)
    response = client.get(reverse("management:instrument-create", args=[contract.pk]))
    assert response.status_code == 403
    assert response.context["denied_kind"] == "lifecycle"
    assert response.context["related_url"] == reverse("management:contract-detail", args=[contract.pk])


@pytest.mark.parametrize(
    "original_days,addendum_days,renewed",
    [
        (None, None, False),
        (365, None, False),
        (365, 365, False),
        (365, 180, False),
        (None, 730, False),
        (365, 730, True),
    ],
)
@pytest.mark.django_db
def test_renewal_notice_requires_an_actual_term_extension(
    client, contract, user_factory, original_days, addendum_days, renewed
):
    today = timezone.localdate()
    if original_days is not None:
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL,
            sequence=0,
            end_date=today + timedelta(days=original_days),
        )
    addendum = ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        end_date=today + timedelta(days=addendum_days) if addendum_days is not None else None,
        value=Decimal("1000.00"),
    )
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(manager)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert response.status_code == 200
    assert response.context["previous_renewal_addendum"] == (addendum if renewed else None)
    assert ("Previous renewal cycle completed" in response.content.decode()) == renewed


@pytest.mark.django_db
def test_renewal_notice_names_the_extension_before_a_value_only_addendum(client, contract, user_factory):
    today = timezone.localdate()
    for sequence, end in [(0, 365), (1, 730), (2, 730)]:
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL if sequence == 0 else InstrumentType.ADDENDUM,
            sequence=sequence,
            end_date=today + timedelta(days=end),
            value=Decimal("1000.00") + sequence,
        )
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(manager)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert response.context["previous_renewal_addendum"].sequence == 1


@pytest.mark.django_db
def test_renewal_form_offers_the_assessment_plain_decisions_and_a_localized_score(
    client, contract, user_factory
):
    from django.utils import translation

    from governance.forms import ContractForm
    from governance.models import SupplierEvaluation

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    today = timezone.localdate()
    evaluation = SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=contract.unit,
        contract=contract,
        evaluator=actor,
        period_start=today - timedelta(days=180),
        period_end=today,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        state="APPROVED",
        approved_by=actor,
    )
    with translation.override("pt-br"):
        form = ContractForm(instance=contract, user=actor)
        assert "4,0" in form.fields["renewal_evaluation"].label_from_instance(evaluation)
    assert f"{reverse('management:supplier-evaluation-create')}?contract={contract.pk}" in str(
        form.fields["renewal_evaluation"].help_text
    )
    from tests.support.client import without_analysis

    client.force_login(actor)
    link = without_analysis(str(form.fields["renewal_evaluation"].help_text).split('"')[1]).replace(
        "&amp;", "&"
    )
    # The link opens the evaluation form already pointing at this contract.
    assert client.get(link).context["form"]["contract"].value() == str(contract.pk)
    assert [value for value, _label in form.fields["renewal_decision"].choices] == [
        Decision.UNDECIDED,
        Decision.RENEW,
        Decision.NEW_PROCUREMENT,
        Decision.WILL_NOT_RENEW,
    ]


@pytest.mark.django_db
def test_instrument_list_shows_what_each_instrument_changed_in_the_global_value(
    client, contract, user_factory
):
    today = timezone.localdate()
    for sequence, value in ((0, "100.00"), (1, "150.00")):
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ADDENDUM if sequence else InstrumentType.ORIGINAL,
            sequence=sequence,
            start_date=today + timedelta(days=sequence),
            end_date=today + timedelta(days=365),
            value=Decimal(value),
        )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit))
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    addendum = next(item for item in response.context["contract"].instruments.all() if item.sequence)
    assert (addendum.previous_value, addendum.value_delta) == (Decimal("100.00"), Decimal("50.00"))
    assert " → " in response.content.decode()


@pytest.mark.django_db
def test_people_pickers_leave_out_the_technical_superuser(user_factory):
    from governance.forms import ContractObligationForm

    person, technical = user_factory(role=Role.CONTRACT_MANAGER), user_factory(superuser=True)
    people = set(ContractObligationForm().fields["owner"].queryset)
    assert person in people and technical not in people


@pytest.mark.django_db
def test_original_instrument_asks_for_period_and_value_up_front(client, contract, unit, user_factory):
    from core.form_presentation import field_presentation, form_layout

    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    client.force_login(inspector)
    url = reverse("management:instrument-create", args=[contract.pk])
    form = client.get(url).context["form"]
    # A contract with no instrument starts from the original; its period and value lead the form.
    assert form.initial["instrument_type"] == InstrumentType.ORIGINAL
    first = [field.name for field in form_layout(form)["sections"][0]["fields"]]
    assert {"start_date", "end_date", "value"} <= set(first)
    for name in ("start_date", "end_date", "value"):
        assert field_presentation(form[name])["required_when"] == "instrument_type=ORIGINAL"
    data = {"instrument_type": "ORIGINAL", "sequence": "0"}
    refused = client.post(url, data)
    assert refused.status_code == 200
    assert set(refused.context["form"].errors) == {"start_date", "end_date", "value"}
    today = timezone.localdate()
    created = client.post(
        url,
        {
            **data,
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=365)).isoformat(),
            "value": "1000.00",
        },
    )
    assert created.status_code == 302
    contract.refresh_from_db()
    assert contract.current_value == Decimal("1000.00")
    # Later instruments keep their optional fields, and the type is not preset once an original exists.
    assert client.get(url).context["form"].initial.get("instrument_type") != InstrumentType.ORIGINAL
    addendum = client.post(url, {"instrument_type": "ADDENDUM", "sequence": "1"})
    assert addendum.status_code == 302


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_the_renewal_evaluation_choice_shows_the_average_only_to_evaluation_readers(
    client, contract, user_factory
):
    from django.utils.formats import date_format

    from core.models import AccessRole, Capability, RoleAssignment
    from governance.models import SupplierEvaluation

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    today = timezone.localdate()
    SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=contract.unit,
        contract=contract,
        evaluator=actor,
        period_start=today - timedelta(days=90),
        period_end=today - timedelta(days=1),
        quality_score=1,
        timeliness_score=2,
        support_score=1,
        compliance_score=2,
        state="APPROVED",
        approved_by=actor,
    )
    role = AccessRole.objects.create(code="CONTRACT_RECORDS_ONLY", name="Contract records only")
    role.capabilities.add(*Capability.objects.filter(code__startswith="contracts.records."))
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=role, unit=contract.unit)
    edit = reverse("management:contract-edit", args=[contract.pk])
    client.force_login(editor)
    assert client.get(reverse("management:supplier-evaluation-list")).status_code in {302, 403}
    page = client.get(edit).content.decode()
    assert date_format(today - timedelta(days=1), "SHORT_DATE_FORMAT") in page and "average" not in page
    client.force_login(actor)
    assert "average 1.50" in client.get(edit).content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_pending_obligations_of_a_closed_contract_stay_pending_but_leave_tasks_and_the_overview(
    contract, user_factory
):
    """Closing does not waive them (D6): they drop out of the lists until the contract is reopened."""
    from governance.models import ContractObligation, ObligationStatus
    from governance.services.contracts import close_contract, reopen_contract
    from governance.services.dashboard import build_management_dashboard
    from governance.services.responsibilities import collect_open_responsibilities

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    today = timezone.localdate()
    dormant = ContractObligation.objects.create(
        contract=contract,
        title="Release the guarantee",
        description="d",
        owner=manager,
        due_date=today - timedelta(days=10),
    )
    live = Contract.objects.create(
        number="LIVE", year=2026, object="o", supplier=contract.supplier, unit=contract.unit
    )
    ContractObligation.objects.create(
        contract=live,
        title="Renew the guarantee",
        description="d",
        owner=manager,
        due_date=today - timedelta(days=3),
    )

    def listed():
        overview = build_management_dashboard(manager, "", section="portfolio")["priorities"]
        tasks = collect_open_responsibilities(manager)["tasks"]
        return (
            {item["title"] for item in overview if item["domain_key"] == "obrigacoes"},
            {item["title"] for item in tasks if item["domain_key"] == "obrigacoes"},
        )

    closed = close_contract(
        actor=manager, contract=contract, reason="done", objectives="o", lessons_learned="l"
    )
    assert listed() == ({"Renew the guarantee"}, {"Renew the guarantee"})
    dormant.refresh_from_db()
    assert dormant.status == ObligationStatus.PENDING
    reopen_contract(actor=manager, contract=closed, reason="Resumed.")
    both = {"Release the guarantee", "Renew the guarantee"}
    assert listed() == (both, both)


@pytest.mark.django_db
@pytest.mark.locale("en")
@pytest.mark.parametrize("channel", ["service", "api", "mcp"])
def test_closing_a_contract_settles_its_planning_request_and_leaves_the_new_monitoring_menu(
    client, contract, unit, user_factory, channel
):
    from core.models import AccessRole, Capability, RoleAssignment
    from core.review import request_subject
    from governance.services.contracts import close_contract, request_renewal_planning

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    planner = user_factory(role=None)
    planner_role = AccessRole.objects.create(code="PLANNER_TEST", name="Planner")
    planner_role.capabilities.set(
        Capability.objects.filter(code__startswith="governance.planning.")
        | Capability.objects.filter(code__startswith="contracts.records.")
    )
    RoleAssignment.objects.create(user=planner, role=planner_role, unit=unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today - timedelta(days=265),
        end_date=today + timedelta(days=100),
        value=Decimal("1000.00"),
    )
    Contract.objects.filter(pk=contract.pk).update(renewal_decision=Decision.NEW_PROCUREMENT)
    contract.refresh_from_db()
    if channel == "service":
        assert request_renewal_planning(contract, manager) == [planner]
    else:
        path = f"portfolio/contracts/{contract.pk}/request-renewal-planning/"
        if channel == "api":
            client.force_login(manager)
            response = client.post("/api/v1/" + path, {}, content_type="application/json")
            assert response.status_code == 200, response.content
            assert client.post("/api/v1/" + path, {}, content_type="application/json").status_code == 400
        else:
            from tests.support.access_tokens import mcp_key, tool_request

            _, raw = mcp_key(manager, allow_write=True)
            assert tool_request(client, raw, "POST", path)[0] == 200
            assert tool_request(client, raw, "POST", path)[0] == 400
    live = Contract.objects.create(
        number="LIVE", year=2026, object="o", supplier=contract.supplier, unit=unit
    )
    close_contract(actor=manager, contract=contract, reason="Done", objectives="Done", lessons_learned="None")
    assert not Notification.objects.filter(
        recipient=planner, about=request_subject(contract), read_at=None
    ).exists()

    client.force_login(manager)
    page = client.get(reverse("management:contract-review-list")).content.decode()
    assert reverse("management:contract-review-create", args=[live.pk]) in page
    assert reverse("management:contract-review-create", args=[contract.pk]) not in page


ASSIGNMENTS_API = "/api/v1/portfolio/contracts/responsible-people/"


def _deactivate(user):
    # Past the task-pool guard: the test is about a designation whose user already left.
    type(user).objects.filter(pk=user.pk).update(is_active=False)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_api_assignment_takes_only_people_who_record_inspection_derives_the_name_and_notifies(
    client, contract, other_unit, user_factory
):
    """S11-03, S01-07, S10-05: the API applies the page's rule for the designated person."""
    inspector = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    roleless = user_factory(role=None)
    gone = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    _deactivate(gone)
    target = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    target.first_name, target.last_name = "Real", "Person"
    target.save()
    client.force_login(inspector)

    def post(user, name="Somebody Else", role="MANAGER"):
        payload = {"contract": str(contract.pk), "role": role, "name": name}
        if user is not None:
            payload["user"] = user.pk
        return client.post(ASSIGNMENTS_API, payload, content_type="application/json")

    for refused in (outsider, roleless, gone):
        response = post(refused)
        assert response.status_code == 400, refused
        assert "user" in response.json()["error"]["detail"]
    assert not ContractAssignment.objects.exists()

    response = post(target)
    assert response.status_code == 201, response.content
    assignment = ContractAssignment.objects.get()
    assert (assignment.user, assignment.name) == (target, "Real Person")
    notice = Notification.objects.get(recipient=target)
    assert str(notice.title).startswith(f"Designation on contract {contract.display_number}")

    # A person known only by name stays a supported designation (imported managers).
    response = post(None, name="Imported Manager", role="INSPECTOR")
    assert response.status_code == 201, response.content
    named = ContractAssignment.objects.get(role="INSPECTOR")
    assert named.user is None and named.name == "Imported Manager"

    # Linking the name to a user later tells that user and takes the user's name.
    other = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    response = client.patch(
        f"{ASSIGNMENTS_API}{named.pk}/", {"user": other.pk}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    named.refresh_from_db()
    assert named.name == other.username
    assert Notification.objects.filter(recipient=other, dedup_key__startswith="contract-assignment:").exists()


@pytest.mark.django_db
def test_an_assignment_keeps_working_after_its_user_is_deactivated(contract, user_factory):
    person = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    assignment = ContractAssignment(contract=contract, role="MANAGER", name="Person", user=person)
    assignment.full_clean()
    assignment.save()
    _deactivate(person)
    assignment = ContractAssignment.objects.select_related("user").get(pk=assignment.pk)
    # Ending the designation of someone who left still works; only a new or changed user is checked.
    assignment.ends_on = timezone.localdate()
    assignment.full_clean()


def _renewal_contract(contract, days=20):
    contract.current_end_date = timezone.localdate() + timedelta(days=days)
    contract.save(update_fields=["current_end_date", "updated_at"])
    return contract


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_alerts_reach_current_designations_who_can_read_the_contract(
    contract, other_unit, user_factory
):
    """S01-10, S11-08, S11-20, S01-28, S09-16: one set of recipients, every designated role."""
    from governance.services.contracts import current_renewal_recipients

    contract = _renewal_contract(contract)
    today = timezone.localdate()

    def designate(role, username, user_role=Role.CONTRACT_INSPECTOR, unit=None, **dates):
        user = user_factory(role=user_role, unit=unit or contract.unit, username=username)
        ContractAssignment.objects.create(contract=contract, role=role, user=user, name=username, **dates)
        return user

    current = designate("MANAGER", "current")
    administrative = designate("ADMINISTRATIVE_INSPECTOR", "administrative")
    designate("INSPECTOR", "expired", ends_on=today - timedelta(days=5))
    designate("INSPECTOR", "future", starts_on=today + timedelta(days=5))
    designate("SUBSTITUTE_INSPECTOR", "moved", unit=other_unit)
    gone = designate("SUBSTITUTE_INSPECTOR", "gone")
    _deactivate(gone)

    assert current_renewal_recipients(contract) == {current, administrative}
    schedule_renewal_alerts()
    alerted = set(
        Notification.objects.filter(dedup_key__startswith="renewal:").values_list(
            "recipient__username", flat=True
        )
    )
    assert alerted == {"current", "administrative"}


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_alerts_fall_back_to_the_unit_contract_managers(contract, other_unit, user_factory):
    """S01-11: a contract whose designations reach nobody alerts the unit's contract managers."""
    from governance.services.contracts import current_renewal_recipients

    contract = _renewal_contract(contract)
    unit_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit, username="unit-manager")
    user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit, username="elsewhere")
    user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit, username="inspector")
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Imported Manager")
    gone = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit, username="gone")
    ContractAssignment.objects.create(contract=contract, role="INSPECTOR", name="Gone", user=gone)
    _deactivate(gone)

    assert current_renewal_recipients(contract) == {unit_manager}
    assert schedule_renewal_alerts()["created"] == 1
    assert Notification.objects.get(dedup_key__startswith="renewal:").recipient == unit_manager


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_task_follows_the_renewal_recipients(contract, other_unit, user_factory):
    from governance.services.responsibilities import collect_open_responsibilities

    contract = _renewal_contract(contract)
    unit_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    moved = user_factory(role=Role.CONTRACT_INSPECTOR, unit=other_unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Moved", user=moved)
    title = f"Contract {contract.display_number}"

    def renewal_tasks(user):
        return [
            item
            for item in collect_open_responsibilities(user)["tasks"]
            if item["domain_key"] == "contratos" and str(item["title"]) == title
        ]

    # The designated person who no longer reads the contract gets nothing; the unit's manager takes it.
    assert renewal_tasks(moved) == []
    assert len(renewal_tasks(unit_manager)) == 1
    designated = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    ContractAssignment.objects.create(
        contract=contract, role="ADMINISTRATIVE_INSPECTOR", name="Designated", user=designated
    )
    assert len(renewal_tasks(designated)) == 1
    assert renewal_tasks(unit_manager) == []


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_page_flags_a_deactivated_designated_user(client, contract, user_factory):
    viewer = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    gone = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Gone", user=gone)
    client.force_login(viewer)
    url = reverse("management:contract-detail", args=[contract.pk])
    assert "Will not receive alerts" not in client.get(url).content.decode()
    _deactivate(gone)
    assert "Will not receive alerts" in client.get(url).content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_designation_changes_hand_the_renewal_task_to_and_from_the_unit_managers(
    contract, user_factory, django_capture_on_commit_callbacks
):
    """Saving a designation syncs the unit's contract managers too, not only the people on the row."""
    from work.models import TERMINAL_TASK_STATUSES, Task

    unit_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    contract = _renewal_contract(contract)
    first = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    second = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)

    def participants():
        task = (
            Task.objects.filter(source_snapshot__responsibility_key=f"contratos:{contract.pk}")
            .exclude(status__in=TERMINAL_TASK_STATUSES)
            .get()
        )
        return set(task.source_snapshot["participant_ids"])

    designation = ContractAssignment.objects.create(
        contract=contract, role="MANAGER", name="First", user=first
    )
    assert participants() == {first.pk}
    # Ending the last reachable designation hands the renewal task to the unit's manager at once.
    designation.ends_on = timezone.localdate() - timedelta(days=1)
    designation.save()
    assert participants() == {unit_manager.pk}
    # The first reachable designation takes it back from the manager.
    ContractAssignment.objects.create(contract=contract, role="INSPECTOR", name="Second", user=second)
    assert participants() == {second.pk}
    # Deleting it hands the task back to the manager once the delete commits.
    with django_capture_on_commit_callbacks(execute=True):
        ContractAssignment.objects.filter(role="INSPECTOR").delete()
    assert participants() == {unit_manager.pk}


@pytest.mark.django_db
def test_a_name_only_designation_does_not_sync_the_unit_managers(contract, user_factory, monkeypatch):
    """A designation without a user, before or after, cannot change who gets the renewal (the import saves many)."""
    from work import reconciliation

    unit_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    synced = []
    monkeypatch.setattr(
        reconciliation,
        "reconcile_responsibilities",
        lambda user_ids=None: synced.append(set(user_ids or ())) or {"failures": 0},
    )
    ContractAssignment.objects.update_or_create(
        contract=contract, role="MANAGER", name="Imported Manager", defaults={"registration": "1"}
    )
    ContractAssignment.objects.update_or_create(
        contract=contract, role="MANAGER", name="Imported Manager", defaults={"registration": "2"}
    )
    ContractAssignment.objects.filter(name="Imported Manager").delete()
    assert not any(unit_manager.pk in user_ids for user_ids in synced)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_instrument_global_value_cannot_be_negative(client, contract, user_factory):
    from django.core.exceptions import ValidationError

    instrument = ContractInstrument(
        contract=contract, instrument_type=InstrumentType.ORIGINAL, value=Decimal("-100.00")
    )
    with pytest.raises(ValidationError) as error:
        instrument.full_clean()
    assert "value" in error.value.message_dict
    client.force_login(user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit))
    today = timezone.localdate()
    response = client.post(
        "/api/v1/portfolio/contracts/instruments/",
        {
            "contract": str(contract.pk),
            "instrument_type": "ORIGINAL",
            "sequence": 0,
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=30)).isoformat(),
            "value": "-500.00",
        },
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    contract.refresh_from_db()
    assert contract.current_value is None


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_hand_typed_renewal_start_waits_for_the_window_and_the_term(client, contract, user_factory):
    from django.core.exceptions import ValidationError

    from governance.forms import ContractForm

    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        start_date=today - timedelta(days=400),
        end_date=today + timedelta(days=700),
        value=Decimal("1000.00"),
    )
    contract.refresh_from_db()
    data = {
        "number": contract.number,
        "year": contract.year,
        "object": contract.object,
        "supplier": contract.supplier_id,
        "unit": contract.unit_id,
        "status": contract.status,
        "phase": contract.phase,
        "renewal_decision": contract.renewal_decision,
        "renewal_started_at": today.isoformat(),
    }
    form = ContractForm(data, instance=contract)
    assert not form.is_valid()
    assert form.errors["renewal_started_at"] == [
        "The renewal can only start from 360 days before the end of the term."
    ]
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit))
    response = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/",
        {"renewal_started_at": today.isoformat()},
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    contract.refresh_from_db()
    assert contract.renewal_started_at is None and contract.renewal_state == RenewalState.ON_TRACK
    # An ended term cannot start a renewal; one in the window can.
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today - timedelta(days=10))
    contract.refresh_from_db()
    contract.renewal_started_at = today
    with pytest.raises(ValidationError, match="expired contract cannot be renewed"):
        contract.full_clean()
    Contract.objects.filter(pk=contract.pk).update(current_end_date=today + timedelta(days=100))
    contract.refresh_from_db()
    contract.renewal_started_at = today
    contract.full_clean()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_api_clearing_the_renewal_decision_clears_its_evaluation(client, contract, user_factory):
    from governance.models import SupplierEvaluation

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=60),
        value=Decimal("1000.00"),
    )
    evaluation = SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=contract.unit,
        contract=contract,
        evaluator=manager,
        approved_by=manager,
        state="APPROVED",
        period_start=today - timedelta(days=90),
        period_end=today - timedelta(days=1),
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
    )
    Contract.objects.filter(pk=contract.pk).update(
        renewal_decision=Decision.RENEW, renewal_evaluation=evaluation
    )
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/",
        {"renewal_decision": Decision.UNDECIDED},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    contract.refresh_from_db()
    assert contract.renewal_decision == Decision.UNDECIDED and contract.renewal_evaluation_id is None


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_api_keeps_a_review_and_an_obligation_on_their_contract(client, contract, unit, user_factory):
    from governance.models import ContractObligation

    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    other = Contract.objects.create(
        number="99", year=2026, object="Other", supplier=contract.supplier, unit=unit
    )
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Draft review.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    obligation = ContractObligation.objects.create(
        contract=contract, title="Report", description="d", due_date=timezone.localdate() + timedelta(days=30)
    )
    client.force_login(inspector)
    for path, item in (("performance-reviews", review), ("obligations", obligation)):
        response = client.patch(
            f"/api/v1/portfolio/contracts/{path}/{item.pk}/",
            {"contract": str(other.pk)},
            content_type="application/json",
        )
        assert response.status_code == 400, response.content
        assert response.json()["error"]["detail"]["contract"] == ["This link cannot be changed."]
        item.refresh_from_db()
        assert item.contract_id == contract.pk


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_entry_does_not_charge_the_appropriation_with_finance_off(
    client, contract, unit, user_factory
):
    from core.models import ModuleConfiguration
    from governance.models import BudgetAppropriation, FinancialEntry

    today = timezone.localdate()
    appropriation = BudgetAppropriation.objects.create(
        fiscal_year=today.year, unit=unit, code="FIN-OFF", name="IT", initial_amount=Decimal("1000")
    )
    ModuleConfiguration.objects.create(pk=1, disabled_keys=["finance"])
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)
    response = client.post(
        "/api/v1/portfolio/contracts/financial-entries/",
        {
            "contract": str(contract.pk),
            "entry_type": "COMMITMENT",
            "amount": "100",
            "reference": "NE-FIN-OFF",
            "occurred_on": today.isoformat(),
            "fiscal_year": today.year,
            "appropriation": str(appropriation.pk),
            "budget_exception_reason": "Test fixture: finance is disabled; no appropriation is charged.",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert FinancialEntry.objects.get(reference="NE-FIN-OFF").appropriation_id is None
    # Any other path is refused the charge by the model as well.
    entry = FinancialEntry(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        amount=Decimal("50"),
        reference="NE-MODEL",
        occurred_on=today,
        fiscal_year=today.year,
        appropriation=appropriation,
    )
    entry.full_clean()
    entry.save()
    assert entry.appropriation_id is None
    assert appropriation.committed() == 0


def _draft_evaluation(evaluator, contract, **kwargs):
    from governance.models import SupplierEvaluation

    today = timezone.localdate()
    return SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=contract.unit,
        period_start=today - timedelta(days=60),
        period_end=today - timedelta(days=30),
        evaluator=evaluator,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Draft findings.",
        **kwargs,
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_api_hands_an_evaluation_over_only_through_the_reassign_action(client, contract, unit, user_factory):
    from core.models import AuditEvent

    first = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    second = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    evaluation = _draft_evaluation(first, contract)
    base = f"/api/v1/management/suppliers/assessments/{evaluation.pk}/"
    client.force_login(manager)
    patched = client.patch(base, {"evaluator": second.pk}, content_type="application/json")
    assert patched.status_code == 400, patched.content
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == first.pk
    missing = client.post(
        f"{base}reassign-evaluator/", {"evaluator": second.pk}, content_type="application/json"
    )
    assert missing.status_code == 400
    assert "reason" in missing.json()["error"]["detail"]
    handed = client.post(
        f"{base}reassign-evaluator/",
        {"evaluator": second.pk, "reason": "Evaluator on leave."},
        content_type="application/json",
    )
    assert handed.status_code == 200, handed.content
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == second.pk
    assert Notification.objects.filter(recipient=second, message="Evaluator on leave.").exists()
    assert AuditEvent.objects.filter(action="WORKFLOW_REASSIGN", object_id=str(evaluation.pk)).exists()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_an_evaluator_without_reassign_cannot_hand_the_evaluation_over_by_api(
    client, contract, unit, user_factory
):
    from core.models import AccessRole, RoleAssignment

    role = AccessRole.objects.create(code="EVAL_NO_REASSIGN", name="Evaluator without reassign")
    role.capabilities.add(
        "governance.supplier-evaluations.read",
        "governance.supplier-evaluations.create",
        "governance.supplier-evaluations.update",
        "contracts.suppliers.read",
    )
    evaluator = user_factory(role=None)
    RoleAssignment.objects.create(user=evaluator, role=role, unit=unit)
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    evaluation = _draft_evaluation(evaluator, contract)
    client.force_login(evaluator)
    # The evaluator still edits the draft, but cannot hand it over.
    edited = client.patch(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {"findings": "Edited."},
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    response = client.post(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/reassign-evaluator/",
        {"evaluator": colleague.pk, "reason": "Away."},
        content_type="application/json",
    )
    assert response.status_code == 403
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == evaluator.pk


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_evaluation_api_derives_the_unit_from_the_contract(client, contract, other_unit, user_factory):
    from governance.models import SupplierEvaluation

    user = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(user)
    today = timezone.localdate()
    response = client.post(
        "/api/v1/management/suppliers/assessments/",
        {
            "supplier": str(contract.supplier_id),
            "contract": str(contract.pk),
            "period_start": str(today - timedelta(days=400)),
            "period_end": str(today - timedelta(days=370)),
            "evaluator": user.pk,
            "quality_score": 3,
            "timeliness_score": 3,
            "support_score": 3,
            "compliance_score": 3,
            "findings": "f",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert SupplierEvaluation.objects.get(contract=contract).unit_id == contract.unit_id


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_approval_refusals_use_the_common_error_envelope_and_the_page_checks_approve(
    client, contract, unit, user_factory
):
    from core.models import AccessRole, RoleAssignment
    from core.permissions import has_action_capability
    from governance.management_views.contracts import _attach_contract_review_workflows

    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    indicator = _imr_indicator(unit, inspector, contract, code="SLA-ENVELOPE", weight="100.00")
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Test review.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    review.measurements.add(_approved_measurement(indicator, inspector, "99.50"))
    submit_contract_review(review, inspector, approver)
    client.force_login(inspector)
    response = client.post(
        f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/approve/",
        {},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["detail"] == ["Only the designated reviewer can decide this item."]

    role = AccessRole.objects.create(code="REVIEW_NO_APPROVE", name="Reviewer without approve")
    role.capabilities.add("contracts.inspection.read", "contracts.inspection.review")
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
    assert not has_action_capability(reviewer, "contracts.inspection.review", "approve", unit_id=str(unit.pk))
    review.refresh_from_db()
    review.reviewer = reviewer
    review.save(update_fields=["reviewer"])
    _attach_contract_review_workflows(reviewer, [review])
    assert review.workflow["can_decide"] is True and review.workflow["can_approve"] is False


def _dated_contract(contract, days):
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=timezone.localdate() - timedelta(days=300),
        end_date=timezone.localdate() + timedelta(days=days),
        value=Decimal("1000.00"),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.django_db
@pytest.mark.locale("en")
@pytest.mark.parametrize("filters", [{"state": "EXPIRED"}, {"horizon": "expired-recent"}])
def test_expired_filters_list_the_expired_contract_under_the_default_tab(
    client, contract, unit, user_factory, filters
):
    """S01-18: the expired filters are not emptied by the default 'Active' tab."""
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _dated_contract(contract, -5)
    client.force_login(manager)
    url = reverse("management:contract-list")
    assert len(client.get(url).context["page"].object_list) == 0
    assert len(client.get(url, filters).context["page"].object_list) == 1
    # An explicit tab still narrows the list.
    assert len(client.get(url, {**filters, "status": "SUSPENDED"}).context["page"].object_list) == 0


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_decision_needs_an_evaluation_whose_period_has_ended(contract, unit, user_factory):
    """S01-20, S05-12: an evaluation of a period still running cannot back a renewal decision."""
    from django.core.exceptions import ValidationError

    from governance.models import SupplierEvaluation
    from governance.services.contracts import contract_next_action

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _dated_contract(contract, 100)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mgr", user=actor)
    today = timezone.localdate()
    evaluation = SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=unit,
        contract=contract,
        evaluator=actor,
        period_start=today - timedelta(days=10),
        period_end=today + timedelta(days=350),
        quality_score=5,
        timeliness_score=5,
        support_score=5,
        compliance_score=5,
        state="APPROVED",
        approved_by=actor,
        findings="Fine",
    )
    contract.renewal_decision = Decision.RENEW
    contract.renewal_evaluation = evaluation
    with pytest.raises(ValidationError) as raised:
        contract.full_clean()
    assert "renewal_evaluation" in raised.value.message_dict
    contract.renewal_decision = Decision.UNDECIDED
    contract.renewal_evaluation = None
    assert "An approved performance evaluation from the last 12 months" in {
        str(item) for item in contract_next_action(contract, actor)["pending"]
    }
    # The same evaluation, with its period ended today, backs the decision.
    SupplierEvaluation.objects.filter(pk=evaluation.pk).update(period_end=today)
    contract.renewal_decision = Decision.RENEW
    contract.renewal_evaluation = SupplierEvaluation.objects.get(pk=evaluation.pk)
    contract.full_clean()
    contract.renewal_decision = Decision.UNDECIDED
    contract.renewal_evaluation = None
    assert "An approved performance evaluation from the last 12 months" not in {
        str(item) for item in contract_next_action(contract, actor)["pending"]
    }


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_planning_is_neither_offered_nor_a_next_step_with_planning_off(
    client, contract, unit, user_factory
):
    """S01-15: no request form, no planners, and a next action that skips the planning step."""
    from core.models import AccessRole, Capability, ModuleConfiguration, RoleAssignment
    from governance.services.contracts import contract_next_action, renewal_planners

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    planner = user_factory(role=None)
    planner_role = AccessRole.objects.create(code="PLANNER_OFF", name="Planner")
    planner_role.capabilities.set(
        Capability.objects.filter(code__startswith="governance.planning.")
        | Capability.objects.filter(code__startswith="contracts.records.")
    )
    RoleAssignment.objects.create(user=planner, role=planner_role, unit=unit)
    _dated_contract(contract, 100)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mgr", user=manager)
    Contract.objects.filter(pk=contract.pk).update(renewal_decision=Decision.NEW_PROCUREMENT)
    contract.refresh_from_db()
    client.force_login(manager)
    url = reverse("management:contract-detail", args=[contract.pk])
    assert renewal_planners(contract) == [planner]
    assert "renewal-request/" in client.get(url).content.decode()
    assert contract_next_action(contract, manager)["action"] == "Register the new procurement demand"

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["planning"]})
    assert renewal_planners(contract) == []
    page = client.get(url)
    assert "renewal-request/" not in page.content.decode()
    assert (
        contract_next_action(contract, manager)["action"] == "Monitor obligations, measurements and payments"
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_close_and_commitment_settle_the_derived_tasks_at_once(
    contract, unit, user_factory, django_capture_on_commit_callbacks
):
    """S11-06: the tasks derived from a contract follow its close and its commitment without the daily run."""
    from governance.services.contracts import close_contract
    from tests.support.contract_integrity import financial_entry
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    year = timezone.localdate().year
    with django_capture_on_commit_callbacks(execute=True):
        ContractInstrument.objects.create(
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL,
            sequence=0,
            start_date=timezone.localdate().replace(month=1, day=1),
            end_date=timezone.localdate() + timedelta(days=20),
            value=Decimal("12000"),
        )
        ContractAssignment.objects.create(contract=contract, role="MANAGER", user=manager, name="Mgr")
    contract.refresh_from_db()
    reconcile_responsibilities({manager.pk})

    def open_tasks(kind):
        return Task.objects.filter(source_object_id=str(contract.pk), source_key__endswith=kind).exclude(
            status__in=["DONE", "CANCELLED"]
        )

    assert open_tasks("commitment").exists() and open_tasks(f":{contract.pk}").exists()
    # A renumbered contract renames its tasks at once.
    with django_capture_on_commit_callbacks(execute=True):
        contract.number = "RENUMBERED"
        contract.save()
    assert all("RENUMBERED" in task.title for task in open_tasks(""))
    with django_capture_on_commit_callbacks(execute=True):
        financial_entry(contract, "COMMITMENT", "12000", "NE-1", fiscal_year=year)
    assert not open_tasks("commitment").exists()
    with django_capture_on_commit_callbacks(execute=True):
        close_contract(actor=manager, contract=contract, reason="done", objectives="o", lessons_learned="l")
    assert not open_tasks(f":{contract.pk}").exists()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_contract_export_honours_the_expired_filters_under_the_default_tab(contract, unit, user_factory):
    """S01-18: the export takes the same filters as the list."""
    from governance.services.exports import export_contract_queryset

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _dated_contract(contract, -5)
    scope = {"unit_ids": [str(unit.pk)]}
    queryset, _ = export_contract_queryset(
        manager, parameters={"analysis_scope": scope, "filters": {"state": "EXPIRED"}}
    )
    assert list(queryset) == [contract]
    queryset, _ = export_contract_queryset(manager, parameters={"analysis_scope": scope, "filters": {}})
    assert list(queryset) == []


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_renewal_evaluation_choices_leave_out_a_period_still_running(contract, unit, user_factory):
    """S01-20: the picker offers only what Contract.clean accepts."""
    from governance.forms import ContractForm
    from governance.models import SupplierEvaluation

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _dated_contract(contract, 100)
    today = timezone.localdate()

    def approved(period_end):
        return SupplierEvaluation.objects.create(
            supplier=contract.supplier,
            unit=unit,
            contract=contract,
            evaluator=actor,
            period_start=today - timedelta(days=60),
            period_end=period_end,
            quality_score=4,
            timeliness_score=4,
            support_score=4,
            compliance_score=4,
            state="APPROVED",
            approved_by=actor,
            findings="Fine",
        )

    ended, running = approved(today - timedelta(days=1)), approved(today + timedelta(days=30))
    choices = set(ContractForm(instance=contract, user=actor).fields["renewal_evaluation"].queryset)
    assert choices == {ended}
    assert running not in choices


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_closing_a_contract_without_designees_settles_the_unit_managers_renewal_task(
    contract, unit, user_factory, django_capture_on_commit_callbacks
):
    """S11-06: the unit's managers hold the renewal when no designation reaches anyone."""
    from governance.services.contracts import close_contract
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    with django_capture_on_commit_callbacks(execute=True):
        _dated_contract(contract, 20)
    reconcile_responsibilities({manager.pk})

    def renewal_tasks():
        return Task.objects.filter(
            source_object_id=str(contract.pk), source_key__endswith=f":{contract.pk}"
        ).exclude(status__in=["DONE", "CANCELLED"])

    assert renewal_tasks().exists()
    with django_capture_on_commit_callbacks(execute=True):
        close_contract(actor=manager, contract=contract, reason="done", objectives="o", lessons_learned="l")
    assert not renewal_tasks().exists()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_a_contract_save_that_changes_nothing_a_task_reads_queues_no_reconciliation(
    contract, unit, user_factory, django_capture_on_commit_callbacks
):
    """S11-06: notes do not feed the tasks; the term does."""
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mgr", user=manager)
    contract.refresh_from_db()
    run = Mock(return_value={"failures": 0})
    with patch("work.reconciliation.reconcile_responsibilities", run):
        with django_capture_on_commit_callbacks(execute=True):
            contract.notes = "Only a note."
            contract.save()
        run.assert_not_called()
        with django_capture_on_commit_callbacks(execute=True):
            contract.current_end_date = timezone.localdate() + timedelta(days=30)
            contract.save()
        run.assert_called_once()


@pytest.mark.django_db
@pytest.mark.locale("en")
@pytest.mark.parametrize(
    ("entry_type", "queued"),
    [("PAYMENT", 0), ("ADJUSTMENT", 0), ("COMMITMENT", 1), ("SETTLEMENT", 1)],
)
def test_only_ledger_entries_a_task_reads_queue_a_reconciliation(
    contract, unit, user_factory, django_capture_on_commit_callbacks, entry_type, queued
):
    """S11-06: the commitment task reads commitments, reversals and the settlements that set the schedule."""
    from tests.support.contract_integrity import financial_entry

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mgr", user=manager)
    _dated_contract(contract, 100)
    financial_entry(contract, "COMMITMENT", "100", "NE-0")
    financial_entry(contract, "SETTLEMENT", "100", "NL-0")
    run = Mock(return_value={"failures": 0})
    with patch("work.reconciliation.reconcile_responsibilities", run):
        with django_capture_on_commit_callbacks(execute=True):
            financial_entry(contract, entry_type, "10", "REF-1")
    assert run.call_count == queued


def _expiring_contracts(unit, supplier, count, *, start=0):
    contracts = []
    for index in range(start, start + count):
        contract = Contract.objects.create(
            number=f"Q{index}", year=2026, object=f"Service {index}", supplier=supplier, unit=unit
        )
        Contract.objects.filter(pk=contract.pk).update(
            current_end_date=timezone.localdate() + timedelta(days=20 + index), current_value=Decimal("10")
        )
        contracts.append(contract)
    return contracts


def _query_count(fn):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        fn()
    return len(queries)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_the_contract_list_and_api_cost_the_same_queries_for_more_rows(client, unit, user_factory, supplier):
    """S01-19: the renewal state and record checks read the organization settings once per request."""
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    pages = (reverse("management:contract-list"), "/api/v1/portfolio/contracts/")

    def get(url):
        response = client.get(url)
        assert response.status_code == 200
        return response

    _expiring_contracts(unit, supplier, 2)
    few = [_query_count(lambda url=url: get(url)) for url in pages]
    _expiring_contracts(unit, supplier, 6, start=2)
    assert [_query_count(lambda url=url: get(url)) for url in pages] == few
    rows = get(pages[1]).json()["results"]
    [state] = {row["renewal_state"] for row in rows}
    assert state in {RenewalState.URGENT, RenewalState.START}
    assert str(RenewalState(state).label) in get(pages[0]).content.decode()
    assert all("technical reviewer" not in row["quality_issues"] for row in rows)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_a_renewal_alert_rerun_costs_the_same_queries_for_more_contracts(unit, user_factory, supplier):
    """S09-13: designations come from one prefetch and existing alerts from one lookup."""
    designees = [user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit) for _ in range(2)]

    def add(count, start):
        for contract in _expiring_contracts(unit, supplier, count, start=start):
            for user in designees:
                ContractAssignment.objects.create(
                    contract=contract, role="INSPECTOR", name=user.username, user=user
                )

    add(2, 0)
    assert schedule_renewal_alerts()["created"] == 4
    few = _query_count(lambda: schedule_renewal_alerts()["created"] == 0)
    add(4, 2)
    assert schedule_renewal_alerts()["created"] == 8
    assert schedule_renewal_alerts()["created"] == 0
    assert _query_count(schedule_renewal_alerts) == few
    assert Notification.objects.filter(dedup_key__startswith="renewal:").count() == 12
    assert set(Notification.objects.values_list("recipient", flat=True)) == {user.pk for user in designees}


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_a_unit_managers_renewal_tasks_cost_the_same_queries_for_more_contracts(unit, user_factory, supplier):
    """W3-12: the renewal candidates read each unit's readers and managers once, not once per contract."""
    from governance.services.responsibilities import collect_open_responsibilities

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)

    def renewals():
        return [
            item
            for item in collect_open_responsibilities(manager)["tasks"]
            if str(item["title"]).startswith("Contract Q")
        ]

    _expiring_contracts(unit, supplier, 2)
    assert len(renewals()) == 2
    few = _query_count(renewals)
    _expiring_contracts(unit, supplier, 6, start=2)
    assert len(renewals()) == 8
    assert _query_count(renewals) == few


@pytest.mark.django_db
def test_unmeasured_imr_is_not_measured_zero_and_approval_freezes_null(contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _imr_indicator(unit, inspector, contract, code="SLA-EMPTY", weight="100.00")
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="On-demand delivery without SLA measurements.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
        kind="ON_DEMAND",
    )
    assert review.weighted_attainment is None
    assert review.attainment_summary == {"value": None, "has_measurements": False, "historical_value": None}
    submit_contract_review(review, inspector, approver)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.evidence_snapshot["weighted_attainment"] is None
    # Legacy evidence is immutable: display the absence of measurements and expose
    # the original frozen number separately rather than silently rewriting it.
    ContractPerformanceReview.objects.filter(pk=review.pk).update(
        evidence_snapshot={**review.evidence_snapshot, "weighted_attainment": "0.00"}
    )
    review.refresh_from_db()
    assert review.weighted_attainment == Decimal("0.00")
    assert review.attainment_summary == {
        "value": None,
        "has_measurements": False,
        "historical_value": Decimal("0.00"),
    }


@pytest.mark.django_db
def test_imr_measured_failure_still_reports_zero(contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    indicator = _imr_indicator(unit, inspector, contract, code="SLA-FAIL", weight="100.00")
    measurement = _approved_measurement(indicator, inspector, "90.00")
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Measured failure.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.REJECT,
    )
    review.measurements.add(measurement)
    assert review.weighted_attainment == Decimal("0.00")
    assert review.attainment_summary["has_measurements"] is True
    assert review.attainment_summary["value"] == Decimal("0.00")


@pytest.mark.django_db
def test_imr_zero_weight_measurement_does_not_establish_attainment(contract, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    _imr_indicator(unit, inspector, contract, code="SLA-REQUIRED", weight="100.00")
    zero_weight = _imr_indicator(unit, inspector, contract, code="SLA-ZERO", weight="0.00")
    measurement = _approved_measurement(zero_weight, inspector, "99.50")
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Only the zero-weight indicator has been measured.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    review.measurements.add(measurement)
    assert review.weighted_attainment is None
    assert review.attainment_summary["value"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "days,closed,stage", [(400, False, 2), (20, False, 2), (-1, False, 3), (20, True, 4)]
)
def test_renewal_remains_inside_the_rendered_execution_stage(
    client, contract, user_factory, days, closed, stage
):
    import re

    from governance.services.contracts import close_contract

    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    _dated_contract(contract, days)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Manager", user=actor)
    if closed:
        close_contract(
            actor=actor,
            contract=contract,
            reason="Finished",
            objectives="Delivered",
            lessons_learned="Recorded",
        )
    client.force_login(actor)
    response = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert response.context["next_action"]["step"] == stage
    lifecycle = (
        response.content.decode()
        .split('class="workflow-stepper contract-lifecycle"', 1)[1]
        .split("</ol>", 1)[0]
    )
    stages = re.findall(r"<li([^>]*)>(.*?)</li>", lifecycle, flags=re.DOTALL)
    assert len(stages) == 3
    assert "Execute and monitor" in stages[1][1]
    assert "<strong>Decide renewal</strong>" in stages[1][1]
    assert "before the term ends" in stages[1][1]
    if stage <= 3:
        assert 'aria-current="step"' in stages[stage - 1][0]
    else:
        assert "aria-current" not in lifecycle
        assert all('class="is-complete"' in attrs for attrs, _ in stages)
