from decimal import Decimal
from uuid import uuid4  # runtime-only uses; never in parametrize (breaks xdist collection)

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone, translation

from core.models import AccessRole, AuditEvent, Capability, Role, RoleAssignment
from governance import models as m
from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as items
from governance.services import planning
from governance.services import planning_value as value
from governance.services.publication import approve, prepare_draft, submit_for_review
from tests.support.acquisitions import private_media as _private_media
from tests.support.acquisitions import publish_rows, row
from tests.support.planning import _approve_plan, _blank_pdf, _decision
from tests.support.planning_value import investment, procurement
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
private_media = _private_media

pytestmark = pytest.mark.django_db


def _returned_inventory(foundation):
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(
        state=m.PlanningFoundationState.INVENTORY_RETURNED
    )


def _accepted_need(need, code, **values):
    return m.PlanningNeed.objects.create(
        campaign=need.campaign,
        code=code,
        unit=need.unit,
        requester=need.requester,
        category=need.category,
        title=f"Need {code}",
        description="Description",
        justification="Justification",
        expected_outcome="Result",
        state=m.PlanningNeedState.ACCEPTED,
        **values,
    )


def _rank_events(need):
    return AuditEvent.objects.filter(action="WORKFLOW_PLANNING_NEED_RANK_OVERRIDE", object_id=str(need.pk))


def test_override_need_rank_displaces_automatic_rank_in_any_language(planning_case):
    manager, _, _, foundation, need, _, _ = planning_case
    # Consolidation stored the automatic marker in the language active at that time.
    with translation.override("en"):
        assert (need.manual_rank, need.rank_override_reason) == (1, str(planning.AUTOMATIC_RANK_REASON))
    _returned_inventory(foundation)
    other = _accepted_need(need, "NEC-002")

    with translation.override("pt-br"):
        ranked = planning.override_need_rank(other, manager, rank=1, reason="  Prioridade legal.  ")

    assert (ranked.manual_rank, ranked.rank_override_reason) == (1, "Prioridade legal.")
    need.refresh_from_db()
    assert (need.manual_rank, need.rank_override_reason) == (None, "")
    assert _rank_events(other).get().metadata == {"rank": 1, "reason": "Prioridade legal."}


def test_override_need_rank_rejections_leave_the_need_untouched(planning_case, user_factory):
    manager, _, _, foundation, need, _, _ = planning_case
    before = (need.manual_rank, need.rank_override_reason)

    with translation.override("en"), pytest.raises(ValidationError, match="unchangeable"):
        planning.override_need_rank(need, manager, rank=3, reason="Approved")
    _returned_inventory(foundation)
    with pytest.raises(PermissionDenied):
        planning.override_need_rank(need, user_factory(superuser=True), rank=3, reason="Outside the team")
    with translation.override("en"), pytest.raises(ValidationError, match="justification"):
        planning.override_need_rank(need, manager, rank=3, reason="   ")
    _accepted_need(need, "NEC-002", manual_rank=3, rank_override_reason="Committee decision.")
    with translation.override("en"), pytest.raises(ValidationError, match="already taken"):
        planning.override_need_rank(need, manager, rank=3, reason="Conflict")

    need.refresh_from_db()
    assert (need.manual_rank, need.rank_override_reason) == before
    assert not _rank_events(need).exists()


def test_withdrawn_signed_public_pdf_is_no_longer_served(planning_case, client, user_factory):
    manager, approver, cycle, _, _, revision, _ = planning_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-RETIRADA"))
    signed = planning.upload_signed_artifact(
        revision, manager, kind=m.PlanningArtifactKind.SIGNED_PUBLIC, upload=_blank_pdf("signed.pdf")
    )
    plan = cycle.plans.get()
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    publication = prepare_draft(plan, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    download = reverse("public:planning-download", args=[plan.slug])
    served = client.get(download)
    assert served.status_code == 200 and served["ETag"] == f'"{signed.sha256}"'

    with pytest.raises(PermissionDenied):
        planning.withdraw_artifact(signed, user_factory(superuser=True), reason="Outside the team")
    with pytest.raises(ValidationError):
        planning.withdraw_artifact(signed, manager, reason="  ")
    signed.refresh_from_db()
    assert signed.state == m.PlanningArtifactState.READY

    withdrawn = planning.withdraw_artifact(signed, manager, reason=" Invalid signature ")
    assert withdrawn.state == m.PlanningArtifactState.WITHDRAWN
    assert (withdrawn.withdrawn_by, withdrawn.withdraw_reason) == (manager, "Invalid signature")
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PLANNING_ARTIFACT_WITHDRAW", object_id=str(signed.pk)
    ).exists()
    assert client.get(download).status_code == 404
    with pytest.raises(ValidationError):
        planning.withdraw_artifact(withdrawn, manager, reason="Again")


def test_awarded_lot_receipt_is_accepted_on_the_contract_item(planning_case, unit, user_factory):
    manager, *_, action = planning_case
    today = timezone.localdate()
    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "flows", "name": "Flows", "nature": "GOODS"}
    )
    desk = publish_rows(manager, catalog, [row()]).acquisitioncatalogitem_set.get()
    planned = items.save_item(
        manager,
        AcquisitionItem(),
        {
            "action": action,
            "original_item": desk,
            "reference_date": today,
            "unit": "unit",
            "minimum_state": "NONE",
            "maximum_state": "DEFINED",
            "maximum_quantity": Decimal("10"),
        },
    )
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    lot = record.lots.get()
    lot_item = items.save_item(
        manager,
        AcquisitionItem(),
        {
            "lot": lot,
            "original_item": desk,
            "reference_date": today,
            "unit": "unit",
            "sources": [(planned, 4)],
        },
    )
    role = AccessRole.objects.create(code="FLOW_CONTRACTS", name="Flow contracts")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=role)
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    contract = m.Contract.objects.create(
        number="1", year=today.year, object="Lot", supplier=supplier, unit=unit
    )
    value.save_record(manager, record, {"state": "SELECTION"})
    value.award_lot(manager, lot, contract, "Best bid")

    awarded = contract.acquisition_items.get(planned_item=lot_item)
    instrument = m.ContractInstrument.objects.create(
        contract=contract, instrument_type="ORIGINAL", signed_at=today, start_date=today
    )
    command = {"effective_on": today, "reason": "Signed", "instrument": instrument}
    execution.contract_ceiling(manager, awarded, {**command, "request_key": uuid4(), "amount_state": "NONE"})
    execution.supply_terms(
        manager,
        awarded,
        {
            **command,
            "request_key": uuid4(),
            "unit": "unit",
            "minimum_state": "NONE",
            "maximum_state": "DEFINED",
            "maximum_quantity": 4,
            "amount_state": "NONE",
        },
    )
    receipt = {"effective_on": today, "reason": "Delivered", "quantity": Decimal("3"), "evidence": "NF 1"}
    # Lot items only plan the purchase; execution runs on the awarded contract item.
    with pytest.raises(PermissionDenied):
        execution.consume(manager, lot_item, {**receipt, "request_key": uuid4()})
    entry = execution.consume(manager, awarded, {**receipt, "request_key": uuid4()})
    # Whoever recorded the receipt cannot also accept it.
    acceptor = user_factory(role=None)
    RoleAssignment.objects.create(user=acceptor, role=role)
    acceptance = execution.accept(
        acceptor,
        awarded,
        entry,
        {
            "request_key": uuid4(),
            "effective_on": today,
            "reason": "Compliant",
            "evidence": "Acceptance term 1",
        },
    )

    assert acceptance.receipt == entry and entry.unit == "unit"
    summary = execution.summary(awarded)
    assert (summary["accepted_quantity"], summary["pending_acceptance"]) == ("3", "0")
    assert list(execution.portfolio(AcquisitionItem.objects.all(), "accepted")) == [awarded]
