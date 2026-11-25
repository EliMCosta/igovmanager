"""Regression tests for Contracts workflow hardening."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    GovernanceSettings,
    Notification,
    NotificationSeverity,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from governance.flow_types import ContractRenewalFlow
from governance.forms import FinancialEntryForm
from governance.models import (
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    FinancialEntry,
    InstrumentType,
    MeasurementState,
    ObligationStatus,
    PlanningBudgetItem,
    ReferenceValue,
    Supplier,
    SupplierEvaluation,
)
from governance.services.contract_report import report_facets
from governance.services.contracts import (
    close_contract,
    contract_budget_rows,
    schedule_renewal_alerts,
)
from governance.services.exports import can_download_export
from governance.services.imports import confirm_import, stage_csv
from governance.services.oversight import (
    approve_contract_review,
    discard_contract_review,
    indicators_missing_review_measurement,
    reassign_contract_preparer,
    reassign_contract_review,
    return_contract_review,
    submit_contract_review,
)
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry, month_period
from tests.support.contract_integrity import measured_contract as _measured_contract
from tests.support.lock_order import commits_while_waiting_for_the_graph
from tests.support.planning_workspace import charged as _charged
from tests.support.planning_workspace import planning_case as _planning_case

contract_case = _contract_case
measured_contract = _measured_contract
planning_case = _planning_case
charged = _charged
pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]
TODAY = timezone.localdate()


def _make_role(code: str, capabilities: list[str]) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.add(*capabilities)
    return role


def test_closed_contract_blocks_monitoring_review_approve_reassign_and_hides_list_controls(
    client, contract_case, user_factory
):
    """P0-1: Closed contracts refuse return/approve/reassign/reassign_preparer and hide list actions."""
    manager, _, contract = contract_case
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    other_inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    other_reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)

    review_in_review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        summary="Submitted monitoring",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
    )
    submit_contract_review(review_in_review, inspector, manager)

    draft_review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        summary="Draft monitoring",
        gross_amount=Decimal("500"),
        recommendation="ACCEPT",
        period_start=date(2026, 2, 1),
        period_end=date(2026, 2, 28),
    )

    close_contract(
        actor=manager,
        contract=contract,
        reason="Finished",
        objectives="Met",
        lessons_learned="Done",
    )

    with pytest.raises(ValidationError, match="closed contract is read-only"):
        return_contract_review(review_in_review, manager, reason="Late return")
    with pytest.raises(ValidationError, match="closed contract is read-only"):
        approve_contract_review(review_in_review, manager)
    with pytest.raises(ValidationError, match="closed contract is read-only"):
        reassign_contract_review(review_in_review, manager, other_reviewer, reason="Reassign")
    with pytest.raises(ValidationError, match="closed contract is read-only"):
        reassign_contract_preparer(draft_review, manager, other_inspector, reason="Reassign")

    # Consolidated review list hides workflow controls for closed contract
    client.force_login(manager)
    resp = client.get(f"{reverse('management:contract-review-list')}?mine=0")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert reverse("management:contract-review-approve", args=[review_in_review.pk]) not in html
    assert reverse("management:contract-review-return", args=[review_in_review.pk]) not in html
    assert reverse("management:contract-review-reassign-preparer", args=[draft_review.pk]) not in html


def test_contract_child_serializers_block_cross_unit_idor_and_reparenting(client, unit, user_factory):
    """P0-2: Child API serializers scope contract relations and block reparenting."""
    other_unit = OrganizationUnit.objects.create(code="OTHER-CHILD", name="Other Child Unit")
    inspector_a = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    supplier = Supplier.objects.create(legal_name="Child Scope Co")
    contract_a = Contract.objects.create(number="CA-1", year=2026, object="A", supplier=supplier, unit=unit)
    contract_a2 = Contract.objects.create(number="CA-2", year=2026, object="A2", supplier=supplier, unit=unit)
    contract_b = Contract.objects.create(
        number="CB-1", year=2026, object="B", supplier=supplier, unit=other_unit
    )

    # Seed existing records on contract_b that an oracle could otherwise probe
    ContractInstrument.objects.create(contract=contract_b, instrument_type="ORIGINAL", sequence=0)
    ContractAssignment.objects.create(contract=contract_b, role="MANAGER", name="Unit B Manager")
    ContractPerformanceReview.objects.create(
        contract=contract_b,
        prepared_by=user_factory(role=Role.CONTRACT_INSPECTOR, unit=other_unit),
        summary="B review",
        gross_amount=Decimal("100"),
        recommendation="ACCEPT",
        period_start=date(2026, 3, 1),
        period_end=date(2026, 3, 31),
    )

    client.force_login(inspector_a)
    # Cross-unit probe must fail on contract PK resolution (not unique/overlap error)
    r_inst = client.post(
        "/api/v1/portfolio/contracts/instruments/",
        {"contract": str(contract_b.pk), "instrument_type": "ORIGINAL", "sequence": 0},
        content_type="application/json",
    )
    assert r_inst.status_code == 400
    assert "contract" in r_inst.json()["error"]["detail"]

    r_asgn = client.post(
        "/api/v1/portfolio/contracts/responsible-people/",
        {"contract": str(contract_b.pk), "role": "MANAGER", "name": "Unit B Manager"},
        content_type="application/json",
    )
    assert r_asgn.status_code == 400
    assert "contract" in r_asgn.json()["error"]["detail"]

    r_rev = client.post(
        "/api/v1/portfolio/contracts/performance-reviews/",
        {
            "contract": str(contract_b.pk),
            "kind": "PERIODIC",
            "period_start": "2026-03-01",
            "period_end": "2026-03-31",
            "summary": "Probe",
            "gross_amount": "100.00",
            "recommendation": "ACCEPT",
        },
        content_type="application/json",
    )
    assert r_rev.status_code == 400
    assert "contract" in r_rev.json()["error"]["detail"]
    assert "period_start" not in r_rev.json()["error"]["detail"]

    # Reparenting instrument and assignment to another contract in same unit is rejected
    inst_a = ContractInstrument.objects.create(contract=contract_a, instrument_type="ORIGINAL", sequence=0)
    asgn_a = ContractAssignment.objects.create(contract=contract_a, role="MANAGER", name="Alice")
    r_reparent_inst = client.patch(
        f"/api/v1/portfolio/contracts/instruments/{inst_a.pk}/",
        {"contract": str(contract_a2.pk)},
        content_type="application/json",
    )
    assert r_reparent_inst.status_code == 400
    assert "contract" in r_reparent_inst.json()["error"]["detail"]

    r_reparent_asgn = client.patch(
        f"/api/v1/portfolio/contracts/responsible-people/{asgn_a.pk}/",
        {"contract": str(contract_a2.pk)},
        content_type="application/json",
    )
    assert r_reparent_asgn.status_code == 400
    assert "contract" in r_reparent_asgn.json()["error"]["detail"]


def test_contract_api_update_locks_before_validation_and_discard_review_enforces_invariants(
    client, contract_case, user_factory
):
    """P0-3: ContractViewSet.update locks before clean; discard_contract_review & delete() block REVIEW."""
    manager, _, contract = contract_case
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    client.force_login(manager)

    def close_it():
        close_contract(
            actor=manager,
            contract=Contract.objects.get(pk=contract.pk),
            reason="Done",
            objectives="Delivered",
            lessons_learned="Done",
        )

    with commits_while_waiting_for_the_graph(close_it, "governance.api"):
        resp = client.patch(
            f"/api/v1/portfolio/contracts/{contract.pk}/",
            {"object": "Edited while closing"},
            content_type="application/json",
        )
    assert resp.status_code == 400
    assert "closed contract is read-only" in resp.content.decode()

    # Reopen contract (transaction above rolled back, so contract is still open)
    contract.refresh_from_db()
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        summary="In review",
        gross_amount=Decimal("200"),
        recommendation="ACCEPT",
        **month_period(TODAY),
    )
    submit_contract_review(review, inspector, manager)

    # Model delete blocks REVIEW state
    with pytest.raises(ValidationError, match="under review cannot be deleted"):
        review.delete()

    # Service discard blocks REVIEW state
    with pytest.raises(PermissionDenied, match="Only editable monitoring records"):
        discard_contract_review(review, inspector)

    # Draft review discard works and enforces delete capability
    draft = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        summary="Draft to delete",
        gross_amount=Decimal("200"),
        recommendation="ACCEPT",
        period_start=date(2025, 11, 1),
        period_end=date(2025, 11, 30),
    )
    no_del_role = _make_role(
        "INSPECT_NO_DEL",
        ["contracts.inspection.read", "contracts.inspection.create", "contracts.inspection.update"],
    )
    RoleAssignment.objects.filter(user=inspector).delete()
    RoleAssignment.objects.create(user=inspector, role=no_del_role, unit=contract.unit)
    with pytest.raises(PermissionDenied):
        discard_contract_review(draft, inspector)

    no_del_role.capabilities.add("contracts.inspection.delete")
    discard_contract_review(draft, inspector)
    assert not ContractPerformanceReview.objects.filter(pk=draft.pk).exists()


def test_review_api_reassign_rbac_and_measurement_period_validation(
    client, measured_contract, user_factory
):
    """P1-1: Reviewer-only role can reassign/reassign-preparer via API; serializer checks measurement period."""
    actor, contract, current, _ = measured_contract
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    inspector2 = user_factory(role=Role.CONTRACT_INSPECTOR, unit=contract.unit)
    rev_role = _make_role(
        "CONTRACT_REV_ONLY",
        [
            "contracts.records.read",
            "contracts.inspection.read",
            "contracts.inspection.review",
            "contracts.inspection.approve",
            "contracts.inspection.reassign",
        ],
    )
    reviewer_a = user_factory(role=None)
    reviewer_b = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer_a, role=rev_role, unit=contract.unit)
    RoleAssignment.objects.create(user=reviewer_b, role=rev_role, unit=contract.unit)

    draft = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        summary="Draft",
        gross_amount=Decimal("100"),
        recommendation="ACCEPT",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
    )
    client.force_login(reviewer_a)
    r_prep = client.post(
        f"/api/v1/portfolio/contracts/performance-reviews/{draft.pk}/reassign-preparer/",
        {"preparer": inspector2.pk, "reason": "Coverage"},
        content_type="application/json",
    )
    assert r_prep.status_code == 200, r_prep.content
    draft.refresh_from_db()
    assert draft.prepared_by_id == inspector2.pk

    submit_contract_review(draft, inspector2, reviewer_a)
    r_rev = client.post(
        f"/api/v1/portfolio/contracts/performance-reviews/{draft.pk}/reassign/",
        {"reviewer": reviewer_b.pk, "reason": "Handover"},
        content_type="application/json",
    )
    assert r_rev.status_code == 200, r_rev.content

    # Out-of-period measurement rejected by API serializer at save time
    far_start = current.period_end + timedelta(days=30)
    far_end = far_start + timedelta(days=29)
    client.force_login(actor)
    r_bad = client.post(
        "/api/v1/portfolio/contracts/performance-reviews/",
        {
            "contract": str(contract.pk),
            "kind": "PERIODIC",
            "period_start": far_start.isoformat(),
            "period_end": far_end.isoformat(),
            "summary": "Wrong measurement period",
            "gross_amount": "100.00",
            "recommendation": "ACCEPT",
            "measurements": [str(current.pk)],
        },
        content_type="application/json",
    )
    assert r_bad.status_code == 400
    assert "measurements" in r_bad.json()["error"]["detail"]


def test_contract_unit_dependents_includes_supplier_evaluations(contract_case):
    """P1-2: Moving a contract to another unit is blocked when linked SupplierEvaluations exist."""
    actor, supplier, contract = contract_case
    other_unit = OrganizationUnit.objects.create(code="DEST-UNIT", name="Destination Unit")
    SupplierEvaluation.objects.create(
        supplier=supplier,
        contract=contract,
        unit=contract.unit,
        evaluator=actor,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 6, 30),
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Good",
    )
    assert "Supplier evaluations" in contract.unit_dependents()
    contract.unit = other_unit
    with pytest.raises(ValidationError) as exc:
        contract.clean()
    assert "unit" in exc.value.message_dict


def test_undated_renewal_flow_rejected_and_budget_rows_handle_null_action(client, charged, user_factory):
    """P1-3 (undated renewal) & P1-4 (null action on PlanningBudgetItem)."""
    manager, *_, budget_item, contract = charged
    undated = Contract.objects.create(
        number="UND-1", year=2026, object="Undated", supplier=contract.supplier, unit=contract.unit
    )

    # P1-3: ContractRenewalFlow.on_start refuses undated contract
    from types import SimpleNamespace

    flow = ContractRenewalFlow()
    with pytest.raises(ValidationError, match="contract term"):
        flow.on_start(SimpleNamespace(subject_id=undated.pk, started_on=TODAY), actor=manager)

    # P1-4: contract_budget_rows and contract_detail handle PlanningBudgetItem with action=None
    financial_entry(
        contract, "COMMITMENT", "100", "NE-NULL-ACT", budget_item=budget_item, fiscal_year=budget_item.fiscal_year
    )
    PlanningBudgetItem.objects.filter(pk=budget_item.pk).update(action=None)
    rows = contract_budget_rows(contract)
    assert len(rows) == 1
    assert rows[0]["item"].pk == budget_item.pk

    viewer = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(viewer)
    detail_resp = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert detail_resp.status_code == 200


def test_import_stages_supplier_history_invalid_and_confirm_locks_closed_contract(
    contract_case, user_factory
):
    """P1-7: Staging catches supplier change with history; confirm_import locks contract."""
    actor, _, contract = contract_case
    financial_entry(contract, "COMMITMENT", "100", "NE-IMP-1")
    other_supplier = Supplier.objects.create(
        legal_name="Other Import Co", tax_id="99.888.777/0001-11", tax_country="BR"
    )
    csv_bad = (
        f"number;year;supplier_name;tax_id;tax_country;object;unit\n"
        f"{contract.number};{contract.year};{other_supplier.legal_name};"
        f"{other_supplier.tax_id};{other_supplier.tax_country};Changed;{contract.unit.code}\n"
    ).encode()
    admin = user_factory(role=Role.ADMIN)
    batch = stage_csv(csv_bad, "supplier_history.csv", admin)
    row = batch.rows.get()
    assert row.status == "INVALID"
    assert any("supplier cannot change" in msg.lower() for msg in row.messages)

    # Confirm refuses contract closed while waiting for lock
    contract2 = Contract.objects.create(
        number="IMP-LOCK",
        year=2026,
        object="Initial",
        supplier=other_supplier,
        unit=contract.unit,
    )
    csv_ok = (
        f"number;year;supplier_name;tax_id;tax_country;object;unit\n"
        f"IMP-LOCK;2026;{other_supplier.legal_name};{other_supplier.tax_id};"
        f"{other_supplier.tax_country};Updated via import;{contract.unit.code}\n"
    ).encode()
    batch2 = stage_csv(csv_ok, "lock.csv", admin)
    assert batch2.rows.get().status in {"VALID", "WARNING"}

    def close_contract2():
        close_contract(
            actor=actor,
            contract=Contract.objects.get(pk=contract2.pk),
            reason="Closed concurrently",
            objectives="Obj",
            lessons_learned="Lessons",
        )

    with commits_while_waiting_for_the_graph(close_contract2, "work.project_services"):
        result = confirm_import(batch2)
    assert result.status == "FAILED"
    assert "closed contract is read-only" in result.error


def test_report_facets_round_half_up_and_export_download_revocation_and_alerts_and_instruments(
    client, unit, user_factory
):
    """P1-8, P2-1, P2-2, P2-3, P2-4, P2-6, P2-7."""
    # P1-8: report_facets rounds with ROUND_HALF_UP
    facets = report_facets(
        {
            "currency": "BRL",
            "unit_groups": [],
            "rows": [
                {
                    "id": "1",
                    "unit": "TI",
                    "state": "ON_TRACK",
                    "horizon": None,
                    "value": Decimal("10.0050"),
                    "adjustments": Decimal("0"),
                    "committed": Decimal("10.0049"),
                    "settled": Decimal("0"),
                    "paid": Decimal("0"),
                    "number": "1/2026",
                    "supplier": "S",
                    "tax_id": "",
                    "object": "O",
                    "managers": [],
                }
            ],
        }
    )
    assert facets["contracts"][0]["value"] == "1001"
    assert facets["contracts"][0]["committed"] == "1000"

    # P2-2: can_download_export denies 0-contract export if CONTRACTS_MANAGE.export is revoked
    from types import SimpleNamespace

    no_export_role = _make_role("NO_EXPORT_ROLE", ["contracts.records.read"])
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=no_export_role, unit=unit)
    empty_export = SimpleNamespace(
        resource="CONTRACTS",
        parameters={"exported_scope": {"unit_ids": [], "contract_ids": []}},
    )
    assert can_download_export(empty_export, user) is False

    # P2-3: schedule_renewal_alerts uses GovernanceSettings.urgent_renewal_days
    settings_obj = GovernanceSettings.load()
    settings_obj.alert_days = [60, 30]
    settings_obj.urgent_renewal_days = 45
    settings_obj.save()
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Alert Co")
    c_warn = Contract.objects.create(number="AL-W", year=2026, object="Warn", supplier=supplier, unit=unit)
    ContractInstrument.objects.create(
        contract=c_warn, instrument_type="ORIGINAL", sequence=0, end_date=TODAY + timedelta(days=55)
    )
    c_crit = Contract.objects.create(number="AL-C", year=2026, object="Crit", supplier=supplier, unit=unit)
    ContractInstrument.objects.create(
        contract=c_crit, instrument_type="ORIGINAL", sequence=0, end_date=TODAY + timedelta(days=25)
    )
    schedule_renewal_alerts()
    n_warn = Notification.objects.get(recipient=manager, dedup_key__contains=str(c_warn.pk))
    n_crit = Notification.objects.get(recipient=manager, dedup_key__contains=str(c_crit.pk))
    assert n_warn.severity == NotificationSeverity.WARNING
    assert n_crit.severity == NotificationSeverity.CRITICAL

    # P2-4: ContractInstrument rejects sequence=0 on ADDENDUM and APOSTILLE
    for kind in (InstrumentType.ADDENDUM, InstrumentType.APOSTILLE):
        inst = ContractInstrument(contract=c_warn, instrument_type=kind, sequence=0)
        with pytest.raises(ValidationError) as exc:
            inst.clean()
        assert "sequence" in exc.value.message_dict

    # P2-6: Editing due_date/frequency on already-COMPLIANT obligation reschedules pending next_occurrence
    monthly, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code="MONTHLY", defaults={"label": "Monthly"}
    )
    quarterly, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code="QUARTERLY", defaults={"label": "Quarterly"}
    )
    c_obl = Contract.objects.create(number="OBL-1", year=2026, object="Obl", supplier=supplier, unit=unit)
    ContractInstrument.objects.create(
        contract=c_obl, instrument_type="ORIGINAL", sequence=0, end_date=date(2027, 12, 31)
    )
    obl = ContractObligation.objects.create(
        contract=c_obl,
        title="Certificate",
        description="Desc",
        frequency=monthly,
        due_date=date(2026, 1, 15),
        status=ObligationStatus.PENDING,
    )
    obl.status = ObligationStatus.COMPLIANT
    obl.evidence_url = "https://example.org/cert"
    obl.save()
    nxt = ContractObligation.objects.get(previous_occurrence=obl)
    assert nxt.due_date == date(2026, 2, 15)

    # Change due_date & frequency while remaining COMPLIANT -> pending next_occurrence updates
    obl.due_date = date(2026, 1, 20)
    obl.frequency = quarterly
    obl.save()
    nxt.refresh_from_db()
    assert nxt.due_date == date(2026, 4, 20)
    assert nxt.frequency_id == quarterly.pk

    # P2-7: financial_create does not run _settlement_initial for pay-only user without FINANCIAL_EXECUTE
    pay_role = _make_role(
        "FIN_PAY_ONLY",
        ["contracts.records.read", "governance.payments.read", "governance.payments.create"],
    )
    pay_user = user_factory(role=None)
    RoleAssignment.objects.create(user=pay_user, role=pay_role, unit=unit)
    client.force_login(pay_user)
    review_approved = ContractPerformanceReview.objects.create(
        contract=c_obl,
        prepared_by=manager,
        summary="Approved",
        gross_amount=Decimal("500"),
        recommendation="ACCEPT",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        state=MeasurementState.APPROVED,
        approved_by=manager,
    )
    resp = client.get(
        f"{reverse('management:financial-create', args=[c_obl.pk])}?review={review_approved.pk}"
    )
    assert resp.status_code in {200, 403}
    if resp.status_code == 200:
        assert not resp.context["form"].initial.get("performance_review")

    # P0-2 & P1-5 smoke check: FinancialEntryForm accepts user & scopes performance_review;
    # indicators_missing_review_measurement accepts user parameter.
    form = FinancialEntryForm(instance=FinancialEntry(contract=c_obl), user=manager)
    assert review_approved in form.fields["performance_review"].queryset
    assert list(indicators_missing_review_measurement(c_obl, date(2026, 1, 1), date(2026, 1, 31), user=manager)) == []


def test_financial_entry_api_denies_restricted_review_on_post_and_preserves_on_put(
    client, measured_contract, user_factory
):
    """P0-2 parity: Financial operator without indicator read cannot link a review with invisible measurements on POST,
    but can PUT other fields on an already-linked entry while preserving the existing performance_review."""
    actor, contract, current, _ = measured_contract
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=actor,
        summary="Measured monitoring",
        gross_amount=Decimal("500"),
        recommendation="ACCEPT",
        **month_period(current.period_start),
    )
    review.measurements.add(current)
    ContractPerformanceReview.objects.filter(pk=review.pk).update(
        state=MeasurementState.APPROVED, approved_by=actor
    )
    review.refresh_from_db()

    # Financial operator has financial execution + contract read, but NO indicator read capability.
    fin_role = _make_role(
        "FIN_EXEC_NO_IND",
        [
            "contracts.records.read",
            "governance.financial-execution.read",
            "governance.financial-execution.create",
            "governance.financial-execution.update",
        ],
    )
    fin_user = user_factory(role=None)
    RoleAssignment.objects.create(user=fin_user, role=fin_role, unit=contract.unit)

    # FinancialEntryForm omits the review with invisible measurement on create
    create_form = FinancialEntryForm(instance=FinancialEntry(contract=contract), user=fin_user)
    assert review not in create_form.fields["performance_review"].queryset

    # API POST rejects linking the invisible review
    client.force_login(fin_user)
    financial_entry(contract, "COMMITMENT", "1000", "NE-FIN-PARITY")
    r_post = client.post(
        "/api/v1/portfolio/contracts/financial-entries/",
        {
            "contract": str(contract.pk),
            "entry_type": "SETTLEMENT",
            "reference": "NL-RESTRICTED",
            "occurred_on": TODAY.isoformat(),
            "fiscal_year": TODAY.year,
            "amount": "500.00",
            "accrual_period": current.period_end.replace(day=1).isoformat(),
            "performance_review": str(review.pk),
            "budget_exception_reason": "Test fixture",
        },
        content_type="application/json",
    )
    assert r_post.status_code == 400
    assert "performance_review" in r_post.json()["error"]["detail"]

    # An already-linked entry preserves its performance_review on PUT so other fields stay editable
    linked = FinancialEntry.objects.create(
        contract=contract,
        entry_type="SETTLEMENT",
        reference="NL-LINKED",
        occurred_on=TODAY,
        fiscal_year=TODAY.year,
        amount=Decimal("500.00"),
        accrual_period=current.period_end.replace(day=1),
        performance_review=review,
        budget_exception_reason="Test fixture",
    )
    r_put = client.put(
        f"/api/v1/portfolio/contracts/financial-entries/{linked.pk}/",
        {
            "contract": str(contract.pk),
            "entry_type": "SETTLEMENT",
            "reference": "NL-LINKED-UPD",
            "occurred_on": TODAY.isoformat(),
            "fiscal_year": TODAY.year,
            "amount": "500.00",
            "accrual_period": current.period_end.replace(day=1).isoformat(),
            "performance_review": str(review.pk),
            "budget_exception_reason": "Test fixture",
            "notes": "Updated notes on linked settlement",
        },
        content_type="application/json",
    )
    assert r_put.status_code == 200, r_put.content
    linked.refresh_from_db()
    assert linked.notes == "Updated notes on linked settlement"
    assert linked.performance_review_id == review.pk
