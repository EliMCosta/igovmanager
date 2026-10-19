"""Acquire and oversee suppliers and contracts (GOVTIC-4): executions observed from audited operations."""

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, GovernanceSettings, RoleAssignment
from governance import models as m
from governance.acquisition_models import AcquisitionItem
from governance.services import acquisition_execution as execution_service
from governance.services import acquisitions as catalog_service
from governance.services import planning_value
from governance.services import process_execution as monitoring
from tests.support.acquisitions import actor as actor_fixture
from tests.support.acquisitions import catalog as catalog_fixture
from tests.support.acquisitions import import_rows, publish_rows, row
from tests.support.acquisitions import private_media as private_media_fixture
from tests.support.contract_integrity import financial_entry
from tests.support.contracts import contract as contract_fixture
from tests.support.contracts import supplier as supplier_fixture

actor, catalog, private_media = actor_fixture, catalog_fixture, private_media_fixture
contract, supplier = contract_fixture, supplier_fixture
pytestmark = pytest.mark.django_db


@pytest.fixture
def crew(unit, user_factory):
    """Three people holding every capability in the unit."""
    role = AccessRole.objects.create(code="ACQUIRE_MONITOR_TEST", name="Acquire monitoring test")
    role.capabilities.add(*Capability.objects.all())
    people = [user_factory(role=None) for _ in range(3)]
    for person in people:
        RoleAssignment.objects.create(user=person, role=role, unit=unit)
    return people


def _execution(record, key, pk=None):
    return m.ProcessExecution.objects.get(process_key=key, subject_id=str(pk or record.pk))


def _counted(key):
    return sorted(
        m.OperationalEvent.objects.filter(process_key=key).values_list("task_key", "unit_id"), key=str
    )


def test_catalog_versions_are_observed_until_publication_or_rejection(actor, catalog):
    published = publish_rows(actor, catalog, [row()])
    execution = _execution(published, "acquisition-catalogs")
    assert (execution.state, execution.outcome, execution.path, execution.unit_id) == (
        "COMPLETED",
        "PUBLISHED",
        "publish",
        None,
    )
    assert [stay.activity for stay in execution.occurrences.all()] == ["validate", "publish"]
    assert execution.coverage == "FULL"

    rejected = import_rows(actor, catalog, [row("002"), row("002")])  # duplicate codes invalidate it
    assert rejected.state == "INVALID"
    failed = _execution(rejected, "acquisition-catalogs")
    assert (failed.state, failed.path) == ("CANCELLED", "correct")
    assert set(monitoring.executions(actor, "acquisition-catalogs")) == {execution, failed}


def test_acquisition_records_are_counted_per_task_in_the_contract_unit(actor, catalog, contract, crew):
    version = publish_rows(actor, catalog, [row()])
    item = catalog_service.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": contract,
            "original_item": version.acquisitioncatalogitem_set.get(),
            "reference_date": date(2026, 1, 10),
        },
    )
    instrument = m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        signed_at=date(2026, 1, 1),
        start_date=date(2026, 1, 1),
        end_date=date(2027, 12, 31),
    )

    def command(**values):
        return {"request_key": uuid4(), "effective_on": date(2026, 1, 10), "reason": "Decided", **values}

    execution_service.contract_ceiling(actor, item, command(instrument=instrument, amount_state="NONE"))
    execution_service.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("10"),
            amount_state="NONE",
        ),
    )
    receipt = execution_service.consume(actor, item, command(quantity=Decimal("2"), evidence="Receipt 1"))
    execution_service.accept(crew[0], item, receipt, command(evidence="Acceptance term"))  # not the receiver
    execution_service.reverse(actor, item, receipt, command())
    execution_service.operate(actor, item, command(status="SUSPENDED", effective_on=date(2026, 1, 11)))

    unit_id = contract.unit_id
    assert _counted("acquisition-execution") == sorted(
        [
            ("acquisition-execution-terms-1", unit_id),
            ("acquisition-execution-terms-1", unit_id),
            ("acquisition-execution-record-receive", unit_id),
            ("acquisition-execution-record-accept", unit_id),
            ("acquisition-execution-reverse-1", unit_id),
            ("acquisition-execution-record-operate", unit_id),
        ],
        key=str,
    )


def test_procurement_is_observed_from_preparation_to_cancellation(crew, unit):
    from tests.support.planning_value import demand

    owner, colleague, _ = crew
    GovernanceSettings.objects.update_or_create(
        singleton=1, defaults={"require_procurement_documents": False}
    )
    lead = demand(owner, unit, visibility="RESTRICTED")
    procurement = planning_value.save_record(
        owner,
        m.PlanningProcurement(),
        {
            "demand": lead,
            "title": "Observed procurement",
            "fiscal_year": timezone.localdate().year,
            "pca_reference": "PCA-OBS",
            "external_url": "https://example.test/procurement",
        },
    )
    planning_value.save_record(owner, procurement, {"state": "PREPARATION"})  # same activity: no new stay
    # Supplier selection passes the planning authorization gate, out of this test's scope.
    m.PlanningProcurement.objects.filter(pk=procurement.pk).update(state="SELECTION")
    planning_value.save_record(owner, procurement, {"state": "PREPARATION"})  # republished notice
    planning_value.save_record(owner, procurement, {"state": "CANCELLED"})

    execution = _execution(procurement, "procurement-flow")
    assert (execution.state, execution.path, execution.rework_count, execution.unit_id) == (
        "CANCELLED",
        "terminate",
        1,
        unit.pk,
    )
    assert [stay.activity for stay in execution.occurrences.all()] == ["prepare", "award", "prepare"]
    # The demand is restricted: only its owner reads the procurement's execution.
    assert list(monitoring.executions(owner, "procurement-flow")) == [execution]
    assert not monitoring.executions(colleague, "procurement-flow").exists()


def test_contract_register_operations_are_counted_without_worker_imports(crew, unit, contract, supplier):
    from core.audit import audit_source
    from governance.services.contracts import close_contract, reopen_contract
    from governance.services.imports import create_import_upload

    manager = crew[0]
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", user=manager)
    obligation = m.ContractObligation.objects.create(
        contract=contract, title="Monthly report", description="Deliver the monthly report."
    )
    obligation.status = "NONCOMPLIANT"
    obligation.save()
    financial_entry(contract, "COMMITMENT", "100", "NE-1")
    contract.status = "SUSPENDED"
    contract.save()
    contract.status = "NORMAL"
    contract.save()
    close_contract(
        actor=manager, contract=contract, reason="Ended", objectives="Met.", lessons_learned="None."
    )
    reopen_contract(actor=manager, contract=contract, reason="Pending payment")
    create_import_upload(b"number;supplier_name;object\n", "contracts.csv", manager)
    token = audit_source.set("WORKER")
    try:
        m.Contract.objects.create(number="IMP-1", year=2026, object="Imported", supplier=supplier, unit=unit)
    finally:
        audit_source.reset(token)

    task = "contract-administration-{}".format
    assert _counted("contract-administration") == sorted(
        [
            (task("register-1"), None),  # the supplier has no unit
            (task("register-1"), unit.pk),
            (task("assign-1"), unit.pk),
            (task("track-1"), unit.pk),
            (task("review-1"), unit.pk),
            (task("track-finance"), unit.pk),
            (task("closure-suspend"), unit.pk),
            (task("closure-suspend"), unit.pk),
            (task("closure-close"), unit.pk),
            (task("closure-reopen"), unit.pk),
            (task("import-upload"), None),
        ],
        key=str,
    )


def test_contract_review_is_observed_and_hidden_with_its_measurements(crew, unit, user_factory):
    from governance.services.oversight import (
        approve_contract_review,
        return_contract_review,
        submit_contract_review,
    )
    from tests.support.planning_helpers import month_period, plan_execution

    author, reviewer, _ = crew
    monitored = m.Contract.objects.create(
        number="REV-1",
        year=2026,
        object="Monitored",
        supplier=m.Supplier.objects.create(legal_name="S"),
        unit=unit,
    )
    indicator = m.PerformanceIndicator.objects.create(
        code="IMR-OBS",
        name="Availability",
        description="Measured availability",
        unit=unit,
        contract=monitored,
        owner=author,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        direction="AT_LEAST",
        target_value=Decimal("99"),
        periodicity="MONTHLY",
        calculation_method="Measurement",
    )
    plan_execution(indicator=indicator)
    today = timezone.localdate()
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today.replace(day=1),
        period_end=today,
        actual_value=Decimal("99.5"),
        measured_by=author,
        state="APPROVED",
        approved_by=reviewer,
    )
    review = m.ContractPerformanceReview.objects.create(
        contract=monitored,
        **month_period(today),
        prepared_by=author,
        summary="Period delivered.",
        gross_amount=Decimal("1000.00"),
        recommendation="ACCEPT",
    )
    review.measurements.add(measurement)
    submit_contract_review(review, author, reviewer)
    return_contract_review(review, reviewer, reason="Attach the evidence.")
    submit_contract_review(review, author, reviewer)
    approve_contract_review(review, reviewer)

    execution = _execution(review, "contract-review")
    assert (execution.state, execution.outcome, execution.rework_count, execution.unit_id) == (
        "COMPLETED",
        "APPROVED",
        1,
        unit.pk,
    )
    assert list(execution.occurrences.values_list("activity", "responsible_id")) == [
        ("prepare", author.pk),
        ("review", reviewer.pk),
        ("prepare", author.pk),
        ("review", reviewer.pk),
    ]
    # A supervisor who cannot read indicators cannot see the measurement, so neither the review nor its execution.
    supervisor = user_factory(role=None)
    reading = AccessRole.objects.create(code="CONTRACT_READER_ONLY", name="Contract reader")
    reading.capabilities.add(Capability.objects.get(code="contracts.inspection.read"))
    RoleAssignment.objects.create(user=supervisor, role=reading, unit=unit)
    assert list(monitoring.executions(reviewer, "contract-review")) == [execution]
    assert not monitoring.executions(supervisor, "contract-review").exists()

    draft = m.ContractPerformanceReview.objects.create(
        contract=monitored,
        **month_period(today - timedelta(days=40)),
        prepared_by=author,
        summary="Discarded.",
        gross_amount=Decimal("10.00"),
        recommendation="ACCEPT",
    )
    draft_id = draft.pk
    draft.delete()
    discarded = _execution(None, "contract-review", draft_id)
    assert (discarded.state, discarded.path) == ("CANCELLED", "discard")


def test_supplier_evaluation_handover_is_a_reassignment_and_a_return_is_rework(crew, unit):
    from governance.services.oversight import (
        approve_supplier_evaluation,
        discard_supplier_evaluation,
        reassign_supplier_evaluator,
        return_supplier_evaluation,
        submit_supplier_evaluation,
    )

    first, evaluator, reviewer = crew
    vendor = m.Supplier.objects.create(legal_name="Evaluated supplier")

    def evaluation(author, end):
        return m.SupplierEvaluation.objects.create(
            supplier=vendor,
            unit=unit,
            period_start=end - timedelta(days=30),
            period_end=end,
            evaluator=author,
            quality_score=3,
            timeliness_score=3,
            support_score=3,
            compliance_score=3,
            findings="On time.",
        )

    record = evaluation(first, timezone.localdate())
    reassign_supplier_evaluator(record, first, evaluator, reason="Leave of absence")
    submit_supplier_evaluation(record, evaluator, reviewer)
    return_supplier_evaluation(record, reviewer, reason="Score the support.")
    submit_supplier_evaluation(record, evaluator, reviewer)
    approve_supplier_evaluation(record, reviewer)

    execution = _execution(record, "supplier-evaluation")
    assert (execution.state, execution.rework_count, execution.unit_id) == ("COMPLETED", 1, unit.pk)
    assert list(execution.occurrences.values_list("activity", "responsible_id")) == [
        ("prepare", evaluator.pk),
        ("review", reviewer.pk),
        ("prepare", evaluator.pk),
        ("review", reviewer.pk),
    ]
    assert "REASSIGNED" in execution.events.values_list("code", flat=True)

    discarded = evaluation(first, timezone.localdate() - timedelta(days=60))
    discarded_id = discarded.pk
    discard_supplier_evaluation(discarded, first)
    assert _execution(None, "supplier-evaluation", discarded_id).state == "CANCELLED"


def test_contract_renewal_counts_decision_flow_and_extension(crew, contract, user_factory):
    from governance.services import bpms_plan
    from governance.services.contracts import close_contract
    from tests.support.bpms import run_jobs
    from tests.support.builtin import builtin
    from work import flows
    from work.services import assign_task, transition_task

    manager = crew[0]
    builtin(contract.unit, user_factory(role=None, username="head"))
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=timezone.localdate() - timedelta(days=300),
        end_date=timezone.localdate() + timedelta(days=60),
    )
    contract.refresh_from_db()
    contract.renewal_decision = "RENEW"
    contract.save()
    instance = flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract)
    run_jobs()
    step = next(
        task
        for ident, task in bpms_plan.tasks(instance).items()
        if instance.element_name(ident).startswith("Assess")
    )
    step = assign_task(
        actor=manager, task=step, assignee=manager, reason="Takes the first step"
    )  # who started it
    transition_task(actor=manager, task=step, target_status="IN_PROGRESS")
    transition_task(actor=manager, task=step, target_status="DONE")
    run_jobs()
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ADDENDUM",
        sequence=1,
        start_date=timezone.localdate() + timedelta(days=61),
        end_date=timezone.localdate() + timedelta(days=426),
    )
    contract.refresh_from_db()
    close_contract(
        actor=manager, contract=contract, reason="Ended", objectives="Met.", lessons_learned="None."
    )

    unit_id = contract.unit_id
    task = "contract-renewal-{}".format
    assert _counted("contract-renewal") == sorted(
        [
            (task("decide-decide"), unit_id),
            (task("start-start"), unit_id),
            (task("perform-perform"), unit_id),
            (task("extend-addendum"), unit_id),
            (task("extend-reset"), unit_id),
            (task("cancel-cancel"), unit_id),  # closing the contract cancels the running flow
        ],
        key=str,
    )
