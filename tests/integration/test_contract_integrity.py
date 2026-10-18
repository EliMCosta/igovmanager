from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Notification, Role, RoleAssignment
from core.permissions import has_action_capability
from governance.models import (
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractPerformanceReview,
    FinancialEntry,
    Supplier,
    SupplierEvaluation,
)
from governance.services.contracts import close_contract, schedule_renewal_alerts
from governance.services.exports import _contract_rows
from governance.services.oversight import submit_contract_review
from governance.services.supplier_evidence import latest_approved_evaluations
from tests.support.client import refused_post
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry, month_period
from tests.support.contract_integrity import measured_contract as _measured_contract

contract_case = _contract_case
measured_contract = _measured_contract

pytestmark = pytest.mark.django_db


def evaluation(case, **kwargs):
    actor, supplier, contract = case
    result = SupplierEvaluation(
        supplier=supplier,
        unit=contract.unit,
        evaluator=actor,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 6, 30),
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Original findings",
        **kwargs,
    )
    result.full_clean()
    result.save()
    return result


def test_supplier_evaluation_authorization_uses_original_author(client, contract_case, user_factory):
    actor, supplier, contract = contract_case
    item = evaluation(contract_case)
    role = AccessRole.objects.create(code="EVALUATION_EDITOR_NO_REASSIGN", name="Evaluation editor")
    role.capabilities.add(
        "governance.supplier-evaluations.read",
        "governance.supplier-evaluations.update",
        "contracts.suppliers.read",
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=role, unit=contract.unit)
    assert not has_action_capability(
        editor, "governance.supplier-evaluations.manage", "reassign", unit_id=str(contract.unit_id)
    )
    client.force_login(editor)
    response = client.patch(
        f"/api/v1/management/suppliers/assessments/{item.pk}/",
        {"evaluator": editor.pk, "findings": "Changed without authorization"},
        content_type="application/json",
    )
    assert response.status_code == 400
    item.refresh_from_db()
    assert item.evaluator == actor and item.findings == "Original findings"
    # An authorized reassignment goes through its action and cannot also rewrite the evaluation.
    role.capabilities.add("governance.supplier-evaluations.reassign")
    response = client.patch(
        f"/api/v1/management/suppliers/assessments/{item.pk}/",
        {"findings": "Changed with reassignment"},
        content_type="application/json",
    )
    assert response.status_code == 403
    response = client.post(
        f"/api/v1/management/suppliers/assessments/{item.pk}/reassign-evaluator/",
        {"evaluator": editor.pk, "reason": "Handover."},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def test_supplier_evaluation_cannot_link_hidden_contract(client, contract_case, other_unit):
    actor, supplier, contract = contract_case
    hidden = Contract.objects.create(
        number="INTEGRITY-HIDDEN", year=2026, object="Hidden", supplier=supplier, unit=other_unit
    )
    item = evaluation(contract_case)
    client.force_login(actor)
    assert client.get(f"/api/v1/portfolio/contracts/{hidden.pk}/").status_code == 404
    response = client.patch(
        f"/api/v1/management/suppliers/assessments/{item.pk}/",
        {"contract": str(hidden.pk)},
        content_type="application/json",
    )
    assert response.status_code == 403
    item.refresh_from_db()
    assert item.contract_id is None


@pytest.mark.parametrize("changes", [{"object": "Changed"}, {"phase": "EXECUTION"}])
def test_closed_contract_rejects_plain_api_edits(client, contract_case, changes):
    actor, supplier, contract = contract_case
    close_contract(
        actor=actor, contract=contract, reason="Completed", objectives="Delivered.", lessons_learned="None."
    )
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/", changes, content_type="application/json"
    )
    assert response.status_code == 400
    contract.refresh_from_db()
    assert (contract.object, contract.status, contract.phase) == ("Service", "CLOSED", "CLOSED")


def test_api_cannot_close_only_the_contract_phase(client, contract_case):
    actor, supplier, contract = contract_case
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/", {"phase": "CLOSED"}, content_type="application/json"
    )
    assert response.status_code == 400
    contract.refresh_from_db()
    assert contract.phase == "EXECUTION" and contract.active


@pytest.mark.parametrize("initial", ["ACTIVE", "BLOCKED"])
def test_supplier_api_requires_block_basis_and_reason(client, user_factory, initial):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    supplier = Supplier.objects.create(
        legal_name="Sanction checks",
        status=initial,
        sanction="BARRED" if initial == "BLOCKED" else "",
        sanction_reason="Reason" if initial == "BLOCKED" else "",
        sanction_reference="PROC-1" if initial == "BLOCKED" else "",
    )
    url = f"/api/v1/portfolio/suppliers/{supplier.pk}/"
    changes = {"status": "BLOCKED"} if initial == "ACTIVE" else {"sanction_reason": ""}
    assert client.patch(url, changes, content_type="application/json").status_code == 400
    response = client.patch(
        url,
        {
            "status": "BLOCKED",
            "sanction": "BARRED",
            "sanction_reason": "Reason",
            "sanction_reference": "PROC-1",
            "blocked_until": "2027-01-01",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert client.patch(url, {"status": "ACTIVE"}, content_type="application/json").status_code == 200
    supplier.refresh_from_db()
    assert (
        supplier.sanction,
        supplier.sanction_reason,
        supplier.sanction_reference,
        supplier.blocked_until,
    ) == ("", "", "", None)
    assert client.patch(url, {"status": "BLOCKED"}, content_type="application/json").status_code == 400


@pytest.mark.parametrize(
    "active,starts,ends,current",
    [
        (False, None, None, False),
        (True, -30, -1, False),
        (True, 1, 30, False),
        (True, None, None, True),
        (True, 0, 0, True),
        (True, -1, 1, True),
    ],
)
def test_assignment_validity_drives_quality_alerts_and_exports(
    contract_case, user_factory, active, starts, ends, current
):
    actor, supplier, contract = contract_case
    designated = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    today = timezone.localdate()
    assignment = ContractAssignment.objects.create(
        contract=contract,
        role="MANAGER",
        user=designated,
        name="Designated manager",
        active=active,
        starts_on=today + timedelta(days=starts) if starts is not None else None,
        ends_on=today + timedelta(days=ends) if ends is not None else None,
    )
    assert assignment.is_current() == current
    assert assignment.is_scheduled() == (starts == 1)  # Shown as scheduled, not inactive.
    assert contract.assignments.current().exists() == current
    assert ("manager" not in contract.quality_issues()) == current
    prefetched = Contract.objects.prefetch_related("assignments").get(pk=contract.pk)
    assert ("manager" not in prefetched.quality_issues()) == current
    # An expired or future designation is not alerted; the unit's contract manager stands in.
    assert schedule_renewal_alerts()["created"] == 1
    alerted = Notification.objects.get(dedup_key__startswith="renewal:").recipient
    assert alerted == (designated if current else actor)
    assert (list(_contract_rows([prefetched]))[0][12] == "Designated manager") == current


def test_blocked_supplier_metric_and_drilldown_exclude_expired_sanctions(client, user_factory):
    for days in (-1, 0, 30):
        supplier = Supplier.objects.create(
            legal_name=f"Supplier {days}",
            status="BLOCKED",
            sanction="BARRED",
            sanction_reason="Reason",
            sanction_reference="PROC-1",
        )
        # A block already recorded whose period has since ended cannot be created new.
        Supplier.objects.filter(pk=supplier.pk).update(
            blocked_until=timezone.localdate() + timedelta(days=days)
        )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    response = client.get(reverse("management:supplier-list"), {"focus": "blocked", "status": "BLOCKED"})
    assert response.context["filter_total"] == Supplier.objects.currently_blocked().count() == 2
    history = client.get(reverse("management:supplier-list"), {"status": "BLOCKED"})
    assert history.context["filter_total"] == 3


def test_evaluations_and_latest_scores_are_separate_per_contract(contract_case):
    actor, supplier, contract = contract_case
    second = Contract.objects.create(
        number="INTEGRITY-2", year=2026, object="Other contract", supplier=supplier, unit=contract.unit
    )
    items = [
        evaluation(contract_case, contract=target, state="APPROVED", approved_by=actor)
        for target in (None, contract, second)
    ]
    for target in (None, contract, second):
        with pytest.raises(ValidationError):
            evaluation(contract_case, contract=target)
    assert set(
        latest_approved_evaluations(SupplierEvaluation.objects.all()).values_list("pk", flat=True)
    ) == {item.pk for item in items}


@pytest.mark.parametrize(
    "kind,property_name",
    [("COMMITMENT", "committed_amount"), ("SETTLEMENT", "settled_amount"), ("PAYMENT", "paid_amount")],
)
def test_reversal_updates_only_the_original_entry_total(contract_case, kind, property_name):
    actor, supplier, contract = contract_case
    if kind == "PAYMENT":
        financial_entry(contract, "SETTLEMENT", "400", "RECOGNIZED")
    original = financial_entry(contract, kind, "400", "ORIGINAL")
    financial_entry(contract, "REVERSAL", "100", "REVERSAL-1", reversal_of=original)
    assert getattr(contract, property_name) == Decimal("300")
    assert contract.available_balance == (Decimal("700") if kind == "COMMITMENT" else Decimal("1000"))
    with pytest.raises(ValidationError, match="remaining amount"):
        financial_entry(contract, "REVERSAL", "301", "REVERSAL-2", reversal_of=original)
    original.amount = Decimal("50")
    with pytest.raises(ValidationError, match="linked reversal"):
        original.save()


def test_reversal_keeps_commitment_over_recognized_over_paid(contract_case):
    actor, supplier, contract = contract_case
    commitment = financial_entry(contract, "COMMITMENT", "400", "COMMITMENT")
    settlement = financial_entry(contract, "SETTLEMENT", "300", "SETTLEMENT")
    payment = financial_entry(contract, "PAYMENT", "200", "PAYMENT")
    with pytest.raises(ValidationError, match="less committed than recognized"):
        financial_entry(contract, "REVERSAL", "101", "REV-COMMITMENT", reversal_of=commitment)
    with pytest.raises(ValidationError, match="less recognized than paid"):
        financial_entry(contract, "REVERSAL", "101", "REV-SETTLEMENT", reversal_of=settlement)
    # Unwinding from the payment back to the commitment is allowed.
    financial_entry(contract, "REVERSAL", "200", "REV-PAYMENT", reversal_of=payment)
    financial_entry(contract, "REVERSAL", "300", "REV-SETTLEMENT", reversal_of=settlement)
    financial_entry(contract, "REVERSAL", "400", "REV-COMMITMENT", reversal_of=commitment)
    assert contract.committed_amount == contract.settled_amount == contract.paid_amount == 0


def test_reversal_api_and_form_scope_source_and_validate_remaining_amount(client, contract_case, other_unit):
    from governance.forms import FinancialEntryForm

    actor, supplier, contract = contract_case
    other = Contract.objects.create(number="OTHER", supplier=supplier, unit=other_unit, object="Other")
    original = financial_entry(contract, "COMMITMENT", "400", "SOURCE")
    foreign = financial_entry(other, "COMMITMENT", "400", "FOREIGN")
    assert list(
        FinancialEntryForm(instance=FinancialEntry(contract=contract)).fields["reversal_of"].queryset
    ) == [original]
    client.force_login(actor)
    data = {
        "contract": str(contract.pk),
        "entry_type": "REVERSAL",
        "amount": "100",
        "reference": "REV",
        "occurred_on": str(timezone.localdate()),
        "reversal_of": str(foreign.pk),
    }
    url = "/api/v1/portfolio/contracts/financial-entries/"
    assert client.post(url, data, content_type="application/json").status_code == 400
    data["reversal_of"] = str(original.pk)
    response = client.post(url, data, content_type="application/json")
    assert response.status_code == 201, response.content
    assert contract.available_balance == Decimal("700")
    assert client.delete(f"{url}{original.pk}/").status_code == 400
    # The ledger row offers "Reverse", which opens the reversal of that entry.
    create = reverse("management:financial-create", args=[contract.pk])
    detail = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert f"{create}?reversal_of={original.pk}" in detail
    form = client.get(create, {"reversal_of": original.pk}).context["form"]
    assert (form.initial["entry_type"], form.initial["reversal_of"]) == ("REVERSAL", str(original.pk))
    edit = client.get(reverse("management:financial-edit", args=[contract.pk, original.pk])).context["form"]
    assert edit.fields["amount"].disabled and not edit.fields["reference"].disabled
    assert (
        client.patch(
            f"{url}{response.json()['id']}/", {"amount": "401"}, content_type="application/json"
        ).status_code
        == 400
    )


def test_legacy_adjustments_preserve_their_balance_effect(contract_case):
    actor, supplier, contract = contract_case
    financial_entry(contract, "ADJUSTMENT", "-100", "LEGACY")
    assert contract.available_balance == Decimal("900")
    assert contract.committed_amount == contract.settled_amount == contract.paid_amount == 0


def test_review_offers_current_month_and_reloads_without_saving(client, measured_contract):
    actor, contract, current, previous = measured_contract
    client.force_login(actor)
    url = reverse("management:contract-review-create", args=[contract.pk])
    form = client.get(url).context["form"]
    assert list(form.fields["measurements"].queryset) == [current]
    period = {key: value.isoformat() for key, value in month_period(previous.period_end).items()}
    params = {"measurement_options": "1", **period}
    assert [row["value"] for row in client.get(url, params).json()["options"]] == [str(previous.pk)]
    response = client.post(
        url,
        {
            "action": "load_measurements",
            "kind": "PERIODIC",
            **period,
            "summary": "Keep this draft text",
            "gross_amount": "1000",
            "recommendation": "ACCEPT",
        },
    )
    assert response.context["form"].initial["summary"] == "Keep this draft text"
    assert list(response.context["form"].fields["measurements"].queryset) == [previous]
    assert not contract.performance_reviews.exists()


def test_review_month_change_validates_against_posted_month(client, measured_contract):
    actor, contract, current, previous = measured_contract
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=actor,
        **month_period(current.period_start),
        summary="Draft",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT",
    )
    client.force_login(actor)
    response = client.post(
        reverse("management:contract-review-edit", args=[contract.pk, review.pk]),
        {
            "kind": "PERIODIC",
            **{key: value.isoformat() for key, value in month_period(previous.period_start).items()},
            "summary": "Previous month",
            "gross_amount": "1000",
            "recommendation": "ACCEPT",
            "measurements": [str(previous.pk)],
        },
    )
    assert response.status_code == 302, (
        response.context["form"].errors if response.context else response.content
    )
    review.refresh_from_db()
    assert review.period_start == previous.period_start.replace(day=1)
    assert list(review.measurements.all()) == [previous]


def test_review_options_require_contract_scope_and_valid_month(
    client, measured_contract, user_factory, other_unit
):
    actor, contract, current, previous = measured_contract
    url = reverse("management:contract-review-create", args=[contract.pk])
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit))
    period = {"period_start": "2026-01-01", "period_end": "2026-01-31"}
    assert client.get(url, {"measurement_options": "1", **period}).status_code == 403
    client.force_login(actor)
    assert client.get(url, {"measurement_options": "1", "period_start": "0000-01-01"}).status_code == 400
    reversed_period = {"period_start": "2026-02-01", "period_end": "2026-01-01"}
    assert client.get(url, {"measurement_options": "1", **reversed_period}).status_code == 400


def test_periodic_monitoring_cannot_overlap_but_deliveries_may(measured_contract):
    actor, contract, current, previous = measured_contract

    def record(kind, start, end):
        return ContractPerformanceReview(
            contract=contract,
            prepared_by=actor,
            kind=kind,
            period_start=start,
            period_end=end,
            summary="Monitoring",
            gross_amount=Decimal("100"),
            recommendation="ACCEPT",
        )

    month = month_period(current.period_start)
    record("PERIODIC", month["period_start"], month["period_end"]).save()
    with pytest.raises(ValidationError, match="covers these dates"):
        record("PERIODIC", month["period_end"], month["period_end"] + timedelta(days=30)).full_clean()
    with pytest.raises(ValidationError, match="precede"):
        record("ONE_OFF", month["period_end"], month["period_start"]).full_clean()
    for kind in ("ONE_OFF", "ON_DEMAND"):
        record(kind, month["period_start"], month["period_start"]).full_clean()


def test_extension_reopens_the_renewal_cycle(contract_case):
    _, _, contract = contract_case
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=timezone.localdate())
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ADDENDUM",
        sequence=1,
        start_date=contract.current_end_date + timedelta(days=1),
        end_date=contract.current_end_date + timedelta(days=365),
    )
    contract.refresh_from_db()
    assert contract.renewal_started_at is None


def test_closed_contract_takes_no_new_records(client, contract_case):
    actor, supplier, contract = contract_case
    close_contract(
        actor=actor, contract=contract, reason="Completed", objectives="Delivered.", lessons_learned="None."
    )
    client.force_login(actor)
    assert client.get(reverse("management:instrument-create", args=[contract.pk])).status_code == 403
    response = client.post(
        "/api/v1/portfolio/contracts/instruments/",
        {"contract": str(contract.pk), "instrument_type": "ADDENDUM", "sequence": 1},
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    [draft] = ContractPerformanceReview.objects.bulk_create(
        [
            ContractPerformanceReview(
                contract=contract,
                prepared_by=actor,
                kind="PERIODIC",
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 31),
                summary="Monitoring",
                gross_amount=Decimal("100"),
                recommendation="ACCEPT",
            )
        ]
    )
    assert refused_post(client.post(reverse("management:contract-review-delete", args=[draft.pk])))
    assert client.delete(f"/api/v1/portfolio/contracts/performance-reviews/{draft.pk}/").status_code == 400
    assert ContractPerformanceReview.objects.filter(pk=draft.pk).exists()
    with pytest.raises(ValidationError, match="A closed contract is read-only"):
        submit_contract_review(draft, actor, actor)


def test_contract_supplier_is_fixed_once_it_has_history(contract_case):
    _, supplier, contract = contract_case
    other = Supplier.objects.create(legal_name="Another supplier")
    contract.supplier = other
    contract.full_clean()
    contract.supplier = supplier
    financial_entry(contract, "COMMITMENT", "10", "NE-1")
    contract.supplier = other
    with pytest.raises(ValidationError, match="supplier cannot change"):
        contract.full_clean()


@pytest.mark.parametrize("dependent", ["entry", "review", "indicator"])
def test_contract_unit_is_fixed_once_it_has_dependents(dependent, request, client, contract_case, other_unit):
    actor, _, contract = contract_case
    stored_unit = contract.unit
    contract.unit = other_unit
    contract.full_clean()  # nothing depends on the unit yet
    contract.unit = stored_unit
    if dependent == "entry":
        financial_entry(contract, "COMMITMENT", "10", "NE-1")
    elif dependent == "review":
        ContractPerformanceReview.objects.bulk_create(
            [
                ContractPerformanceReview(
                    contract=contract,
                    prepared_by=actor,
                    kind="PERIODIC",
                    period_start=date(2026, 1, 1),
                    period_end=date(2026, 1, 31),
                    summary="Monitoring",
                    gross_amount=Decimal("100"),
                    recommendation="ACCEPT",
                )
            ]
        )
    else:
        request.getfixturevalue("measured_contract")
    contract.unit = other_unit
    with pytest.raises(ValidationError, match="Move or close the linked records") as refused:
        contract.full_clean()
    assert "unit" in refused.value.message_dict
    # The page and the API reach the same rule.
    RoleAssignment.objects.create(user=actor, role_id=Role.CONTRACT_MANAGER, unit=None)
    client.force_login(actor)
    page = client.post(
        reverse("management:contract-edit", args=[contract.pk]),
        {
            "number": contract.number,
            "year": contract.year,
            "unit": other_unit.pk,
            "supplier": contract.supplier_id,
            "object": contract.object,
            "status": "NORMAL",
            "phase": contract.phase,
            "renewal_decision": "UNDECIDED",
        },
    )
    assert page.status_code == 200
    assert "Move or close the linked records" in " ".join(page.context["form"].errors["unit"])
    api = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )
    assert api.status_code == 400
    assert "Move or close the linked records" in " ".join(api.json()["error"]["detail"]["unit"])
    assert Contract.objects.get(pk=contract.pk).unit == stored_unit


def test_suspended_contract_has_no_monitoring_due(contract_case):
    from governance.services.responsibilities import collect_open_responsibilities

    actor, _, contract = contract_case
    ContractAssignment.objects.create(contract=contract, role="INSPECTOR", user=actor, name="Inspector")
    today = timezone.localdate()
    ContractPerformanceReview.objects.bulk_create(
        [
            ContractPerformanceReview(
                contract=contract,
                prepared_by=actor,
                kind="PERIODIC",
                period_start=today - timedelta(days=70),
                period_end=today - timedelta(days=41),
                summary="Monitoring",
                gross_amount=Decimal("100"),
                recommendation="ACCEPT",
            )
        ]
    )

    def states():
        return [str(item["state"]) for item in collect_open_responsibilities(actor)["tasks"]]

    assert "Execution monitoring due" in states()
    Contract.objects.filter(pk=contract.pk).update(status="SUSPENDED")
    assert "Execution monitoring due" not in states()


def test_periodic_monitoring_comes_due_and_drafts_can_be_deleted(client, contract_case, user_factory):
    from governance.services.responsibilities import collect_open_responsibilities

    actor, _, contract = contract_case
    ContractAssignment.objects.create(contract=contract, role="INSPECTOR", user=actor, name="Inspector")
    today = timezone.localdate()
    [last] = ContractPerformanceReview.objects.bulk_create(
        [
            ContractPerformanceReview(
                contract=contract,
                prepared_by=actor,
                kind="PERIODIC",
                period_start=today - timedelta(days=70),
                period_end=today - timedelta(days=41),
                summary="Monitoring",
                gross_amount=Decimal("100"),
                recommendation="ACCEPT",
            )
        ]
    )
    states = [item["state"] for item in collect_open_responsibilities(actor)["tasks"]]
    assert "Execution monitoring due" in states

    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit))
    url = reverse("management:contract-review-delete", args=[last.pk])
    assert refused_post(client.post(url))
    client.force_login(actor)
    assert client.post(url).status_code == 302
    assert not ContractPerformanceReview.objects.filter(pk=last.pk).exists()


def test_monitoring_due_reads_the_latest_periodic_record_of_all_contracts_at_once(contract_case):
    """S04-22: one query for the latest periodic record, whatever the number of inspected contracts."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from governance.services.responsibilities import collect_open_responsibilities

    actor, _, contract = contract_case
    today = timezone.localdate()

    def inspect(target, *, due):
        ContractAssignment.objects.create(contract=target, role="INSPECTOR", user=actor, name="Inspector")
        # The latest period decides: an older one would already be due, the latest only when ``due``.
        end = today - timedelta(days=41 if due else 5)
        ContractPerformanceReview.objects.bulk_create(
            [
                ContractPerformanceReview(
                    contract=target,
                    prepared_by=actor,
                    kind="PERIODIC",
                    period_start=start,
                    period_end=finish,
                    summary="Monitoring",
                    gross_amount=Decimal("100"),
                    recommendation="ACCEPT",
                )
                for start, finish in (
                    (end - timedelta(days=89), end - timedelta(days=60)),
                    (end - timedelta(days=29), end),
                )
            ]
        )

    def due():
        with CaptureQueriesContext(connection) as queries:
            tasks = collect_open_responsibilities(actor)["tasks"]
        reads = [query for query in queries if "governance_contractperformancereview" in query["sql"]]
        return sorted(
            str(item["title"]) for item in tasks if item["state"] == "Execution monitoring due"
        ), len(reads)

    inspect(contract, due=True)
    [title], reads = due()
    for index in range(3):
        other = Contract.objects.create(
            number=f"M{index}", year=2026, object="Service", supplier=contract.supplier, unit=contract.unit
        )
        ContractInstrument.objects.create(
            contract=other,
            instrument_type="ORIGINAL",
            sequence=0,
            start_date=today - timedelta(days=400),
            end_date=today + timedelta(days=400),
            value=1000,
        )
        inspect(other, due=index == 0)
    titles, more_reads = due()
    assert len(titles) == 2 and title in titles
    assert more_reads == reads


def test_pending_obligations_of_a_closed_contract_stay_dormant_until_it_is_reopened(contract_case):
    from governance.models import ContractObligation
    from governance.services.contracts import reopen_contract
    from governance.services.responsibilities import collect_open_responsibilities

    actor, _supplier, contract = contract_case
    ContractObligation.objects.create(
        contract=contract,
        title="Clearance certificate",
        description="Details",
        owner=actor,
        due_date=timezone.localdate() - timedelta(days=5),
    )

    def titles():
        return [item["title"] for item in collect_open_responsibilities(actor)["tasks"]]

    assert any("Clearance certificate" in title for title in titles())
    close_contract(
        actor=actor, contract=contract, reason="Completed", objectives="Delivered.", lessons_learned="None."
    )
    assert not any("Clearance certificate" in title for title in titles())
    reopen_contract(actor=actor, contract=contract, reason="Closed by mistake")
    assert any("Clearance certificate" in title for title in titles())
