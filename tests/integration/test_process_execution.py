from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, Role, RoleAssignment
from governance.models import (
    ActivityOccurrence,
    EventIngestion,
    ExecutionCoverage,
    ExecutionState,
    GuidingDocument,
    GuidingDocumentVisibility,
    OperationalEvent,
    ProcessEvent,
    ProcessExecution,
)
from governance.services import process_execution as monitoring
from governance.services.guiding_documents import approve_revision, return_revision, submit_revision
from tests.support.grc_governance import _catalog, _draft_revision
from tests.support.process_monitoring import context as _fixture_context

pytestmark = pytest.mark.django_db
context = _fixture_context


@pytest.fixture
def document_case(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "71")
    document = GuidingDocument.objects.create(
        code="POL-MON",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    return author, reviewer, release, control, document


def _execution(revision):
    return ProcessExecution.objects.get(
        subject_type="governance.guidingdocumentrevision", subject_id=str(revision.pk)
    )


def test_guiding_document_approval_with_return_is_observed(document_case):
    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    return_revision(revision, reviewer, reason="Adjust the scope.")
    revision.refresh_from_db()
    submit_revision(revision, author, reviewer)
    approve_revision(revision, reviewer)

    execution = _execution(revision)
    assert execution.process_key == "guiding-documents"
    assert execution.unit_id == document.unit_id
    assert (execution.state, execution.outcome, execution.coverage) == (
        ExecutionState.COMPLETED,
        "APPROVED",
        ExecutionCoverage.FULL,
    )
    assert execution.rework_count == 1
    codes = list(execution.events.values_list("code", flat=True))
    assert codes == ["STARTED", "SUBMITTED", "RETURNED", "SUBMITTED", "APPROVED"]
    assert all(
        event.audit_event_id and event.ingestion == EventIngestion.LIVE for event in execution.events.all()
    )
    stays = list(execution.occurrences.values_list("activity", "attempt", "responsible_id"))
    assert stays == [
        ("prepare", 1, None),
        ("review", 1, reviewer.pk),
        ("prepare", 2, None),
        ("review", 2, reviewer.pk),
    ]
    assert not execution.occurrences.filter(exited_at__isnull=True).exists()
    assert monitoring.reconcile() == {"flagged": 0, "cleared": 0}


def test_rolled_back_operation_leaves_no_event(document_case):
    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    before = ProcessEvent.objects.count()
    with pytest.raises(RuntimeError), transaction.atomic():
        submit_revision(revision, author, reviewer)
        raise RuntimeError
    assert ProcessEvent.objects.count() == before
    assert _execution(revision).state == ExecutionState.RUNNING
    assert not _execution(revision).events.filter(code="SUBMITTED").exists()


def test_repeated_and_recovered_ingestion_is_idempotent(document_case, monkeypatch):
    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    # Simulate a collection failure: the operation commits with its audit row only.
    monkeypatch.setattr(monitoring, "ingest", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError()))
    submit_revision(revision, author, reviewer)
    monkeypatch.undo()
    revision.refresh_from_db()
    assert revision.state == "REVIEW"
    assert not _execution(revision).events.filter(code="SUBMITTED").exists()

    assert monitoring.recover() == 1
    assert monitoring.recover() == 0
    submitted = _execution(revision).events.get(code="SUBMITTED")
    assert submitted.ingestion == EventIngestion.RECOVERED
    audit = AuditEvent.objects.get(pk=submitted.audit_event_id)
    assert monitoring.ingest(audit, ingestion=EventIngestion.LIVE) is None
    assert _execution(revision).occurrences.get(exited_at__isnull=True).activity == "review"


def test_discarded_draft_cancels_and_reconciliation_flags_divergence(document_case):
    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    execution = _execution(revision)
    revision.delete()
    execution.refresh_from_db()
    assert (execution.state, execution.outcome) == (ExecutionState.CANCELLED, "CANCELLED")

    other = _draft_revision(document, release, control, author, number=2)
    # A projection edited outside the observed operations is reported, not silently repaired.
    ActivityOccurrence.objects.filter(execution=_execution(other)).update(activity="review")
    assert monitoring.reconcile()["flagged"] == 1
    assert "DRAFT" in _execution(other).divergence


def test_late_correction_reorders_the_timeline(document_case, user_factory, unit):
    author, reviewer, release, control, document = document_case
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    approve_revision(revision, reviewer)
    execution = _execution(revision)
    started = execution.events.get(code="STARTED")
    with pytest.raises(ValidationError):
        monitoring.correct_event(started, manager, occurred_at=started.occurred_at, reason=" ")
    earlier = started.occurred_at - timedelta(days=3)
    correction = monitoring.correct_event(
        started, manager, occurred_at=earlier, reason="Draft started on paper."
    )
    execution.refresh_from_db()
    assert execution.started_at == earlier
    assert correction.late and correction.corrects_id == started.pk
    assert ProcessEvent.objects.filter(pk=started.pk).exists()  # original kept as evidence
    with pytest.raises(ValidationError):
        monitoring.correct_event(started, manager, occurred_at=earlier, reason="Again.")
    with pytest.raises(ValidationError):
        started.delete()


def test_waiting_filter_offers_only_activities_with_a_queue(client, document_case):
    from django.urls import reverse

    client.force_login(document_case[0])
    response = client.get(reverse("management:process-execution-list", args=["guiding-documents"]))
    control = next(c for c in response.context["filter_controls"] if c["name"] == "activity")
    targets = {step.to for step in monitoring.BY_PROCESS["guiding-documents"].steps.values() if step.to}
    assert {value for value, _label in control["choices"]} == targets == {"prepare", "review"}


def test_corrections_and_origins_read_in_words(client, document_case, user_factory, unit):
    from django.urls import reverse
    from django.utils.formats import date_format

    author, reviewer, release, control, document = document_case
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    started = _execution(revision).events.get(code="STARTED")
    monitoring.correct_event(
        started, manager, occurred_at=started.occurred_at - timedelta(days=2), reason="Meeting minutes"
    )
    client.force_login(manager)
    page = client.get(reverse("management:process-execution-detail", args=[_execution(revision).pk]))
    content = page.content.decode()
    original = date_format(timezone.localtime(started.occurred_at), "SHORT_DATETIME_FORMAT")
    assert f"Originally recorded at {original} · Reason: Meeting minutes" in content
    assert "Recorded with the operation · System" in content and "SYSTEM" not in content


@pytest.mark.locale("pt-br")
def test_divergence_renders_in_the_reader_language(client, document_case):
    from django.urls import reverse

    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    type(revision).objects.filter(pk=revision.pk).update(state="REVIEW")
    assert monitoring.reconcile()["flagged"] == 1
    execution = _execution(revision)
    assert execution.divergence == "source=REVIEW;observed=RUNNING;active=prepare"
    client.force_login(author)
    content = client.get(reverse("management:process-execution-detail", args=[execution.pk])).content.decode()
    alert = next(line for line in content.splitlines() if "O registro de origem" in line)
    assert "Em revisão" in alert and "Em andamento" in alert
    assert "REVIEW" not in alert and "RUNNING" not in alert and "prepare" not in alert
    type(revision).objects.filter(pk=revision.pk).update(state="LIMBO")
    monitoring.reconcile()
    assert _execution(revision).divergence == "unmapped=LIMBO"
    assert ProcessExecution(divergence="Legacy note.").divergence_display == "Legacy note."


def test_backfill_reconstructs_history_and_marks_partial_coverage(document_case, monkeypatch):
    author, reviewer, release, control, document = document_case
    monkeypatch.setattr("core.audit.audit_observers", [])  # operations before instrumentation
    full = _draft_revision(document, release, control, author)
    submit_revision(full, author, reviewer)
    approve_revision(full, reviewer)
    partial = _draft_revision(document, release, control, author, number=2)
    cutoff = timezone.now()
    submit_revision(partial, author, reviewer)
    monkeypatch.undo()
    assert not ProcessExecution.objects.filter(process_key="guiding-documents").exists()
    assert list(monitoring.unobserved(author, "guiding-documents")) == [partial]

    # History available only after the cutoff: the start is unknown, never invented.
    assert monitoring.recover(since=cutoff, ingestion=EventIngestion.BACKFILL) == 1
    execution = _execution(partial)
    assert (execution.coverage, execution.started_at) == (ExecutionCoverage.PARTIAL, None)
    assert execution.occurrences.get().activity == "review"
    assert not monitoring.unobserved(author, "guiding-documents").exists()

    assert monitoring.recover(ingestion=EventIngestion.BACKFILL) == 4
    assert monitoring.recover(ingestion=EventIngestion.BACKFILL) == 0
    execution.refresh_from_db()
    assert execution.coverage == ExecutionCoverage.FULL  # the late start event reorders the projection
    completed = _execution(full)
    assert completed.state == ExecutionState.COMPLETED and completed.cycle_time is not None
    assert set(ProcessEvent.objects.values_list("ingestion", flat=True)) == {EventIngestion.BACKFILL}


def test_backfill_reconciles_historical_completed_executions(document_case):
    from io import StringIO

    from django.core.management import call_command

    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    approve_revision(revision, reviewer)
    execution = _execution(revision)
    assert execution.state == ExecutionState.COMPLETED
    ProcessExecution.objects.filter(pk=execution.pk).update(updated_at=timezone.now() - timedelta(days=8))
    type(revision).objects.filter(pk=revision.pk).update(state="REVIEW")

    preview = StringIO()
    call_command("backfill_process_events", dry_run=True, stdout=preview)
    assert "flagged=1" in preview.getvalue()
    execution.refresh_from_db()
    assert execution.divergence == ""

    call_command("backfill_process_events", stdout=StringIO())
    execution.refresh_from_db()
    assert execution.divergence.startswith("source=REVIEW;observed=COMPLETED")


@pytest.mark.parametrize("collect_delete", [False, True])
@pytest.mark.parametrize("delete_parent", [False, True])
def test_deleted_draft_is_recovered_from_audit_evidence(
    document_case, monkeypatch, collect_delete, delete_parent
):
    author, _, release, control, document = document_case
    with monkeypatch.context() as patch:
        patch.setattr("core.audit.audit_observers", [])
        revision = _draft_revision(document, release, control, author)
        subject_id = str(revision.pk)
        if not collect_delete:
            revision.delete()
    if collect_delete:
        revision.delete()
    if delete_parent:
        document.delete()
    assert monitoring.recover() == (1 if collect_delete else 2)
    execution = ProcessExecution.objects.get(subject_id=subject_id)
    assert execution.subject_label == f"{document.code} · r1"
    assert execution.unit_id == document.unit_id
    assert (execution.state, execution.coverage) == (ExecutionState.CANCELLED, ExecutionCoverage.FULL)
    assert list(execution.events.values_list("code", flat=True)) == ["STARTED", "CANCELLED"]
    assert execution.started_at is not None and execution.ended_at >= execution.started_at
    assert monitoring.reconcile() == {"flagged": 0, "cleared": 0}
    assert monitoring.recover() == 0


def test_deleted_draft_with_only_cancellation_in_window_has_partial_history(document_case, monkeypatch):
    author, _, release, control, document = document_case
    with monkeypatch.context() as patch:
        patch.setattr("core.audit.audit_observers", [])
        revision = _draft_revision(document, release, control, author)
        subject_id = str(revision.pk)
        cutoff = timezone.now()
        revision.delete()
    assert monitoring.recover(since=cutoff) == 1
    execution = ProcessExecution.objects.get(subject_id=subject_id)
    assert execution.state == ExecutionState.CANCELLED
    assert execution.coverage == ExecutionCoverage.PARTIAL
    assert execution.started_at is None
    result = monitoring.compute(
        ProcessExecution.objects.filter(pk=execution.pk),
        "CANCELLED",
        timezone.localdate(cutoff),
        timezone.localdate(),
    )
    assert result["value"] == 1


def test_recovered_deleted_revisions_keep_predecessor(document_case, monkeypatch):
    author, _, release, control, document = document_case
    with monkeypatch.context() as patch:
        patch.setattr("core.audit.audit_observers", [])
        first = _draft_revision(document, release, control, author)
        first_id = str(first.pk)
        first.delete()
        second = _draft_revision(document, release, control, author, number=2)
        second_id = str(second.pk)
        second.delete()
        document.delete()
    assert monitoring.recover() == 4
    first_execution = ProcessExecution.objects.get(subject_id=first_id)
    second_execution = ProcessExecution.objects.get(subject_id=second_id)
    assert second_execution.predecessor_id == first_execution.pk


def test_deleted_plan_revision_is_recovered_with_its_original_scope(planning_case, monkeypatch):
    from tests.support.pdca import approve
    from tests.support.planning import _revision
    from tests.support.planning_value import prepared

    actor, approver, _, foundation, *_ = planning_case
    previous, _ = prepared(planning_case)
    approve(previous, actor, approver)
    with monkeypatch.context() as patch:
        patch.setattr("core.audit.audit_observers", [])
        revision = _revision(previous.plan, foundation, actor, predecessor=previous)
        subject_id = str(revision.pk)
        revision.delete()
    assert monitoring.recover() == 2
    execution = ProcessExecution.objects.get(subject_type="governance.ictplanrevision", subject_id=subject_id)
    assert execution.process_key == "strategic-plan"
    assert execution.subject_label == f"{previous.plan.code} · r2"
    assert execution.unit_id == previous.plan.unit_id
    assert execution.predecessor_id == _plan_execution(previous).pk
    assert execution.coverage == ExecutionCoverage.FULL
    assert execution.state == ExecutionState.CANCELLED


def _plan_execution(revision):
    return ProcessExecution.objects.get(
        subject_type="governance.ictplanrevision", subject_id=str(revision.pk)
    )


def test_plan_approval_through_both_gates_with_return_and_withdrawal(planning_case):
    from governance.models import PlanningDecisionOutcome
    from governance.services import planning
    from tests.support.planning import _decision
    from tests.support.planning_value import prepared

    manager, approver, *_ = planning_case
    revision, _assessment = prepared(planning_case)
    planning.submit_plan_revision(revision, manager, approver)
    planning.decide_plan_revision(revision, approver, **_decision("APPRAISAL-1"))
    returned = {**_decision("FINAL-1"), "outcome": PlanningDecisionOutcome.RETURNED}
    planning.decide_plan_revision(revision, approver, **returned)
    revision.refresh_from_db()
    planning.submit_plan_revision(revision, manager, approver)
    planning.withdraw_plan_revision(revision, manager, reason="Include an annex.")
    revision.refresh_from_db()
    planning.submit_plan_revision(revision, manager, approver)
    planning.decide_plan_revision(revision, approver, **_decision("APPRAISAL-2"))
    planning.decide_plan_revision(revision, approver, **_decision("FINAL-2"))

    execution = _plan_execution(revision)
    assert execution.process_key == "strategic-plan"
    codes = list(execution.events.values_list("code", flat=True))
    assert codes == [
        "STARTED",
        "SUBMITTED",
        "APPRAISAL_APPROVED",
        "RETURNED",
        "SUBMITTED",
        "WITHDRAWN",
        "SUBMITTED",
        "APPRAISAL_APPROVED",
        "APPROVED",
    ]
    assert (execution.state, execution.path, execution.rework_count, execution.withdrawal_count) == (
        ExecutionState.COMPLETED,
        "review",
        1,
        1,
    )
    assert execution.events.get(code="APPROVED").attributes["decision_id"]
    assert list(execution.occurrences.filter(activity="review").values_list("attempt", flat=True)) == [1, 2]
    assert monitoring.reconcile()["flagged"] == 0


def _approved_document(unit, author, reviewer, code, suffix):
    release, control = _catalog(author, suffix)
    document = GuidingDocument.objects.create(
        code=code, kind="POLICY", unit=unit, owner=author, visibility=GuidingDocumentVisibility.PUBLISHABLE
    )
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, reviewer)
    approve_revision(revision, reviewer)
    return revision


def test_monitoring_figures_follow_the_selected_unit(client, unit, other_unit, user_factory):
    from django.urls import reverse

    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=reader, role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    author_a, reviewer_a = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(2))
    author_b, reviewer_b = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit) for _ in range(2))
    _approved_document(unit, author_a, reviewer_a, "POL-SCOPE-A", "83")
    _approved_document(other_unit, author_b, reviewer_b, "POL-SCOPE-B", "84")
    client.force_login(reader)
    url = reverse("management:process-monitoring-detail", args=["guiding-documents"])
    everything = client.get(url).context["summary"]["measures"]["COMPLETED"]["value"]
    narrowed = client.get(url, {"scope_unit": str(unit.pk), "scope_mode": "own"})
    assert everything == 2 and narrowed.context["summary"]["measures"]["COMPLETED"]["value"] == 1
    today = timezone.localdate().isoformat()
    drill = client.get(
        reverse("management:process-execution-list", args=["guiding-documents"]),
        {"measure": "COMPLETED", "start": today, "end": today, "attention": "rework"},
    )
    assert dict(drill.context["filter_hidden"]).get("measure") == "COMPLETED"
    assert 'name="scope_unit"' in narrowed.content.decode()


def test_pages_aggregates_and_evidence_respect_unit_scope(client, unit, other_unit, user_factory):
    from django.urls import reverse

    author_a, reviewer_a = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(2))
    author_b, reviewer_b = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit) for _ in range(2))
    mine = _approved_document(unit, author_a, reviewer_a, "POL-UNIT-A", "81")
    theirs = _approved_document(other_unit, author_b, reviewer_b, "POL-UNIT-B", "82")
    today = timezone.localdate().isoformat()

    client.force_login(author_a)
    response = client.get(reverse("management:process-monitoring"))
    assert response.status_code == 200
    detail = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    assert detail.status_code == 200
    assert detail.context["summary"]["measures"]["COMPLETED"]["value"] == 1
    listing = client.get(reverse("management:process-execution-list", args=["guiding-documents"]))
    assert "POL-UNIT-A" in listing.content.decode() and "POL-UNIT-B" not in listing.content.decode()
    # A filter or drill-down never widens the authorized population.
    drill = client.get(
        reverse("management:process-execution-list", args=["guiding-documents"]),
        {"measure": "COMPLETED", "start": today, "end": today, "q": "POL-UNIT"},
    )
    assert [str(e.pk) for e in drill.context["page"]] == [str(_execution(mine).pk)]
    assert (
        client.get(reverse("management:process-execution-detail", args=[_execution(theirs).pk])).status_code
        == 404
    )
    evidence = client.get(reverse("management:process-execution-detail", args=[_execution(mine).pk]))
    assert _execution(mine).events.first().audit_event.entry_hash[:16] in evidence.content.decode()
    assert client.get(reverse("management:process-monitoring-detail", args=["unknown"])).status_code == 404

    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    client.force_login(outsider)
    visible = client.get(reverse("management:process-execution-list", args=["guiding-documents"]))
    assert "POL-UNIT-A" not in visible.content.decode()

    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:process-monitoring")).status_code == 403


def test_prepared_measurement_stays_draft_and_approved_values_are_preserved(
    context, unit, monkeypatch, client
):
    from decimal import Decimal

    from django.urls import reverse

    from governance.models import (
        IndicatorOperationalSource,
        MeasurementComputation,
        PerformanceIndicator,
    )
    from governance.services.oversight import approve_measurement, submit_measurement

    author, reviewer, _process, template = context
    from tests.support.it_processes import make_process

    process = make_process(
        unit, author, code="LINKED", workflow_keys=["guiding-documents", "measurement-approval"]
    )
    indicator = PerformanceIndicator.objects.create(
        code="GD-COMPLETED",
        name="Guiding documents approved",
        description="Approved revisions",
        unit=unit,
        process=process,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=template.unit_of_measure,
        direction="AT_LEAST",
        target_value=Decimal("1"),
        periodicity="MONTHLY",
        calculation_method="Observed executions",
    )
    from tests.support.planning_helpers import plan_execution

    plan_execution(indicator=indicator)
    past = timezone.now() - timedelta(days=40)
    monkeypatch.setattr(timezone, "now", lambda: past)
    revision = _approved_document(unit, author, reviewer, "POL-MEASURE", "83")
    monkeypatch.undo()
    day = timezone.localtime(past).date()
    start, end = day - timedelta(days=5), day + timedelta(days=5)

    with pytest.raises(ValidationError, match="not linked"):
        monitoring.prepare_measurement(indicator, author, start, end)
    IndicatorOperationalSource.objects.create(
        indicator=indicator, measure="COMPLETED", workflow_key="guiding-documents", created_by=author
    )
    measurement = monitoring.prepare_measurement(indicator, author, start, end)
    assert (measurement.state, measurement.actual_value) == ("DRAFT", Decimal("1"))
    computation = measurement.computation
    assert computation.population == [str(_execution(revision).pk)]
    with pytest.raises(ValidationError):
        monitoring.prepare_measurement(indicator, author, start, end)

    # Computed observations still require the authorized indicator commitment at submission.
    submit_measurement(measurement, author, reviewer)
    approve_measurement(measurement, reviewer)

    # A late correction moves the completion outside the period; the approved record does not move.
    approved_event = _execution(revision).events.get(code="APPROVED")
    monitoring.correct_event(
        approved_event, author, occurred_at=past + timedelta(days=20), reason="Date of the minutes."
    )
    measurement.refresh_from_db()
    assert (measurement.state, measurement.actual_value) == ("APPROVED", Decimal("1"))
    assert MeasurementComputation.objects.get(pk=computation.pk).value == Decimal("1")
    assert computation.process_key == "guiding-documents"
    process.workflow_keys = ["measurement-approval", "guiding-documents"]
    process.save()
    check = monitoring.recomputed(measurement.computation, process)
    assert check["differs"] and check["value"] == 0
    client.force_login(author)
    page = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    assert page.context["institutional"][0]["check"]["differs"]

    IndicatorOperationalSource.objects.filter(indicator=indicator).update(measure="CYCLE_MEDIAN")
    empty_start = start - timedelta(days=60)
    with pytest.raises(ValidationError, match="No observed"):
        monitoring.prepare_measurement(indicator, author, empty_start, empty_start + timedelta(days=5))

    # Later associations do not change the approved calculation's source workflow.
    IndicatorOperationalSource.objects.filter(indicator=indicator).update(workflow_key="measurement-approval")
    process.workflow_keys = []
    process.save()
    assert monitoring.recomputed(measurement.computation, process)["value"] == 0
    measurement.refresh_from_db()
    assert measurement.actual_value == Decimal("1")
    with pytest.raises(ValidationError, match="not linked"):
        monitoring.prepare_measurement(indicator, author, empty_start, empty_start + timedelta(days=5))


def test_interrupted_recovery_resumes_without_duplicates(document_case, monkeypatch):
    author, reviewer, release, control, document = document_case
    monkeypatch.setattr("core.audit.audit_observers", [])
    revisions = [
        _draft_revision(
            GuidingDocument.objects.create(
                code=f"POL-REC-{n}", kind="POLICY", unit=document.unit, owner=author
            ),
            release,
            control,
            author,
        )
        for n in (1, 2, 3)
    ]
    monkeypatch.undo()
    original, calls = monitoring.ingest, []

    def flaky(event, **kwargs):
        # Other observed records may already be in the audit log; interrupt on the second revision.
        if event.object_type == "governance.guidingdocumentrevision":
            calls.append(event.pk)
        if len(calls) == 2:
            raise RuntimeError("worker stopped")
        return original(event, **kwargs)

    monkeypatch.setattr(monitoring, "ingest", flaky)
    with pytest.raises(RuntimeError):
        monitoring.recover()
    monkeypatch.undo()
    documents = ProcessExecution.objects.filter(subject_label__startswith="POL-REC")
    assert documents.count() == 1
    monitoring.recover()
    assert documents.count() == 3
    assert all(_execution(revision).events.count() == 1 for revision in revisions)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_recoveries_record_each_operation_once(document_case, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    author, reviewer, release, control, document = document_case
    monkeypatch.setattr("core.audit.audit_observers", [])
    revisions = []
    for n in range(4):
        revision = _draft_revision(
            GuidingDocument.objects.create(
                code=f"POL-RACE-{n}", kind="POLICY", unit=document.unit, owner=author
            ),
            release,
            control,
            author,
        )
        submit_revision(revision, author, reviewer)
        revisions.append(revision)
    monkeypatch.undo()
    barrier = Barrier(2)

    def run(_):
        close_old_connections()
        try:
            barrier.wait()
            return monitoring.recover(batch=1)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ingested = list(pool.map(run, range(2)))

    assert sum(ingested) == 8
    for revision in revisions:
        execution = _execution(revision)
        assert list(execution.events.values_list("code", flat=True)) == ["STARTED", "SUBMITTED"]
        assert (execution.state, execution.coverage) == (ExecutionState.RUNNING, ExecutionCoverage.FULL)
        assert list(
            execution.occurrences.filter(exited_at__isnull=True).values_list("activity", flat=True)
        ) == ["review"]
        assert execution.occurrences.count() == 2


@pytest.mark.postgres
def test_database_rejects_rewriting_process_and_operational_events(document_case):
    from django.db import DatabaseError

    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    events = ProcessEvent.objects.filter(execution=_execution(revision))
    with pytest.raises(DatabaseError), transaction.atomic():
        events.update(code="APPROVED")
    with pytest.raises(DatabaseError), transaction.atomic():
        events._raw_delete(events.db)
    from decimal import Decimal

    from governance.models import BudgetAppropriation

    BudgetAppropriation.objects.create(
        fiscal_year=2026, unit=document.unit, code="IT-01", name="IT", initial_amount=Decimal("1")
    )
    counted = OperationalEvent.objects.all()
    assert counted.exists()
    with pytest.raises(DatabaseError), transaction.atomic():
        counted.update(task_key="other")
    with pytest.raises(DatabaseError), transaction.atomic():
        counted._raw_delete(counted.db)


def test_workflow_owners_reach_their_monitoring_without_catalog_access(client, unit, user_factory):
    from django.urls import reverse

    role = AccessRole.objects.create(code="DOC_MONITOR", name="Guiding document reader")
    codes = {*monitoring.BY_PROCESS["guiding-documents"].roles, "governance.guiding_documents.read"}
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    owner = user_factory(role=None)
    RoleAssignment.objects.create(user=owner, role=role, unit=unit)
    client.force_login(owner)
    assert client.get(reverse("management:process-list")).status_code == 403
    overview = client.get(reverse("management:process-monitoring"))
    assert overview.status_code == 200 and not overview.context["can_read_catalog"]
    assert (
        client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"])).status_code
        == 200
    )
    page = client.get(reverse("management:guiding-document-list")).content.decode()
    assert reverse("management:process-monitoring-detail", args=["guiding-documents"]) in page


@pytest.fixture
def doc_owner(unit, user_factory):
    role = AccessRole.objects.create(code="DOC_MONITOR", name="Guiding document reader")
    codes = {*monitoring.BY_PROCESS["guiding-documents"].roles, "governance.guiding_documents.read"}
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    owner = user_factory(role=None)
    RoleAssignment.objects.create(user=owner, role=role, unit=unit)
    return owner


def test_workflow_owner_monitoring_is_limited_to_their_workflows(client, unit, doc_owner):
    from django.urls import reverse

    from governance.execution_models import ProcessExecution

    client.force_login(doc_owner)
    other = "strategic-plan"
    assert client.get(reverse("management:process-monitoring-detail", args=[other])).status_code == 403
    for name in ("process-monitoring-indicator-source", "process-monitoring-measurement-prepare"):
        assert client.post(reverse(f"management:{name}", args=[other])).status_code == 403
    execution = ProcessExecution.objects.create(
        definition=monitoring.definition_for(other),
        process_key=other,
        subject_type="governance.ictplanrevision",
        subject_id="1",
        subject_label="Plan",
        unit=unit,
        state="COMPLETED",
        coverage="FULL",
    )
    assert client.get(reverse("management:process-execution-detail", args=[execution.pk])).status_code == 404


def test_owner_overview_matrix_lists_only_reachable_documentation(client, doc_owner):
    from django.urls import reverse

    client.force_login(doc_owner)
    overview = client.get(reverse("management:process-monitoring"))
    keys = {row["entry"]["key"] for group in overview.context["groups"] for row in group["rows"]}
    assert "guiding-documents" in keys and "strategic-plan" not in keys
    assert sum(overview.context["matrix_counts"].values()) == len(keys)


def test_module_gate_hides_owner_monitoring_when_processes_are_disabled(client, doc_owner):
    from django.urls import reverse

    from core.models import ModuleConfiguration

    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    client.force_login(doc_owner)
    assert client.get(reverse("management:process-monitoring")).status_code == 403
    page = client.get(reverse("management:guiding-document-list")).content.decode()
    assert reverse("management:process-monitoring-detail", args=["guiding-documents"]) not in page


def test_the_diagram_lists_as_text_where_executions_wait(client, document_case):
    from django.urls import reverse

    author, reviewer, release, control, document = document_case
    submit_revision(_draft_revision(document, release, control, author), author, reviewer)
    client.force_login(author)
    page = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    # R3-PROC-10: the badges on the diagram are also read as text beside it.
    assert [(row["activity"], row["queue"]) for row in page.context["waiting"]] == [("review", 1)]
    html = page.content.decode()
    assert 'id="waiting-activities"' in html and "?activity=review" in html


def test_individual_measurement_review_is_observed_from_state_changes(context):
    from governance.services.oversight import approve_measurement, return_measurement, submit_measurement
    from tests.support.process_monitoring import measure

    author, reviewer, _process, indicator = context
    row = measure(context, approved=False)
    submit_measurement(row, author, reviewer)
    return_measurement(row, reviewer, reason="Missing evidence")
    row.refresh_from_db()
    submit_measurement(row, author, reviewer)
    approve_measurement(row, reviewer)
    execution = ProcessExecution.objects.get(subject_id=str(row.pk))
    assert (execution.process_key, execution.state, execution.path) == (
        "measurement-approval",
        "COMPLETED",
        "review",
    )
    assert (execution.coverage, execution.rework_count, execution.unit_id) == ("FULL", 1, indicator.unit_id)
    visits = list(execution.occurrences.values_list("activity", "responsible_id"))
    assert visits == [
        ("prepare", author.pk),
        ("review", reviewer.pk),
        ("prepare", author.pk),
        ("review", reviewer.pk),
    ]
    monitoring.reconcile()  # the fixture's plan is forced to APPROVED, which is flagged on its own execution
    execution.refresh_from_db()
    assert execution.divergence == ""


def test_record_that_starts_over_gets_a_new_linked_execution(unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision

    owner = user_factory()
    body = GovernanceBody.objects.create(code="CGOV-M", name="Committee", unit=unit, mandate="Oversee.")
    decision = GovernanceDecision.objects.create(
        reference="DEC-M1",
        title="Observed decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve.",
        rationale="Need.",
        owner=owner,
        status=DecisionStatus.OPEN,
    )
    GovernanceDecision.objects.filter(pk=decision.pk).update(status=DecisionStatus.IMPLEMENTED)
    GovernanceDecision.objects.filter(pk=decision.pk).update(status=DecisionStatus.OPEN)
    first, second = ProcessExecution.objects.filter(subject_id=str(decision.pk)).order_by("cycle")
    assert (first.state, first.outcome, second.state) == ("COMPLETED", "IMPLEMENTED", "RUNNING")
    assert (second.cycle, second.predecessor_id, second.coverage) == (2, first.pk, "FULL")
    assert monitoring.reconcile() == {"flagged": 0, "cleared": 0}


def test_one_operation_ends_the_work_plan_and_opens_the_inventory(context):
    from governance.models import PlanningFoundationRevision

    foundation = PlanningFoundationRevision.objects.latest("created_at")
    rows = PlanningFoundationRevision.objects.filter(pk=foundation.pk)
    rows.update(state="PREPARATION_REVIEW")
    rows.update(state="DIAGNOSIS_DRAFT")
    approval = AuditEvent.objects.filter(object_id=str(foundation.pk), action="UPDATE").latest("pk")
    rows.update(state="INVENTORY_REVIEW")
    rows.update(state="INVENTORY_RETURNED")
    rows.update(state="INVENTORY_REVIEW")
    rows.update(state="READY")
    work_plan, inventory = (
        ProcessExecution.objects.get(subject_id=str(foundation.pk), process_key=key)
        for key in ("planning-foundation", "needs-inventory")
    )
    assert (work_plan.state, work_plan.path, work_plan.ended_at) == (
        "COMPLETED",
        "review",
        approval.occurred_at,
    )
    assert (inventory.state, inventory.started_at, inventory.rework_count) == (
        "COMPLETED",
        approval.occurred_at,
        1,
    )
    assert set(approval.process_events.values_list("execution__process_key", flat=True)) == {
        "planning-foundation",
        "needs-inventory",
    }
    assert [o.activity for o in inventory.occurrences.all()] == ["prepare", "review", "prepare", "review"]


def test_volume_workflow_counts_operations_per_task_within_scope(client, unit, other_unit, user_factory):
    from decimal import Decimal

    from django.urls import reverse

    from governance import models as m

    year = timezone.localdate().year
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=year, unit=unit, code="IT-01", name="IT services", initial_amount=Decimal("1000")
    )
    m.BudgetAppropriation.objects.create(
        fiscal_year=year, unit=other_unit, code="ADM-01", name="Administration", initial_amount=Decimal("500")
    )
    m.BudgetMovement.objects.create(
        appropriation=appropriation,
        kind="SUPPLEMENT",
        amount=Decimal("10"),
        occurred_on=timezone.localdate(),
        reference="M-1",
        reason="Budget act",
    )
    manager = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)
    assert (
        client.get(reverse("management:finance-export-appropriations") + f"?year={year}").status_code == 200
    )
    counted = OperationalEvent.objects.filter(process_key="budget-appropriations")
    assert sorted(counted.values_list("task_key", "unit_id"), key=str) == sorted(
        [
            ("budget-appropriations-define-define", unit.pk),
            ("budget-appropriations-define-define", other_unit.pk),
            ("budget-appropriations-move-move", unit.pk),
            ("budget-appropriations-export-export", None),
        ],
        key=str,
    )
    assert monitoring.recover() == 0  # every operation was counted live, once

    page = client.get(reverse("management:process-monitoring-detail", args=["budget-appropriations"]))
    # Only the reader's unit; the export has no unit and needs global scope.
    assert page.context["volume"]["by_task"] == {
        "budget-appropriations-define-define": 1,
        "budget-appropriations-move-move": 1,
    }
    # define, move, inspect (read-only: never counted), export
    assert [(row["count"], row["counted"]) for row in page.context["tasks"]] == [
        (1, True),
        (1, True),
        (0, False),
        (0, True),
    ]
    assert page.context["editor_config"]["overlays"] == {"Activity_define": 1, "Activity_move": 1}
    executions = reverse("management:process-execution-list", args=["budget-appropriations"])
    assert client.get(executions).status_code == 404
    # Nor does its documentation tab link that list.
    documentation = client.get(reverse("management:process-reference-detail", args=["budget-appropriations"]))
    assert documentation.status_code == 200
    assert (
        reverse("management:process-monitoring-detail", args=["budget-appropriations"]) in documentation.text
    )
    assert executions not in documentation.text
    overview = client.get(reverse("management:process-monitoring"))
    rows = {row["entry"]["key"]: row for group in overview.context["groups"] for row in group["rows"]}
    assert rows["budget-appropriations"]["figures"] == {"volume": True, "operations": 2}


def test_targets_measure_compliance_and_flag_work_past_them(client, unit, user_factory, document_case):
    from django.urls import reverse

    from governance.models import ActivityTarget

    author, reviewer, release, control, document = document_case
    approved = _approved_document(unit, author, reviewer, "POL-ON-TIME", "84")
    waiting = _draft_revision(document, release, control, author)
    late = _execution(waiting)
    ActivityOccurrence.objects.filter(execution=late).update(entered_at=timezone.now() - timedelta(days=10))
    url = reverse("management:process-monitoring-targets", args=["guiding-documents"])

    client.force_login(author)  # unit-scoped: targets apply to every unit
    assert client.post(url, {"target:": "30"}).status_code == 403
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))  # global scope
    client.post(url, {"target:": "30", "target:prepare": "5", "target:review": ""})
    assert monitoring.targets("guiding-documents") == {"": 30, "prepare": 5}
    assert AuditEvent.objects.filter(object_type="governance.activitytarget", action="CREATE").count() == 2
    client.post(url, {"target:nowhere": "3"})
    assert not ActivityTarget.objects.filter(activity="nowhere").exists()

    page = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    summary = page.context["summary"]
    assert summary["overdue"] == 1
    assert summary["measures"]["DEADLINE_COMPLIANCE"]["value"] == 100
    prepare = next(row for row in page.context["stays"] if row["activity"] == "prepare")
    assert (prepare["target"], prepare["overdue"], prepare["within"]) == (5, 1, 100)
    listed = client.get(
        reverse("management:process-execution-list", args=["guiding-documents"]) + "?attention=overdue"
    )
    assert [execution.pk for execution in listed.context["page"]] == [late.pk]
    assert _execution(approved).pk not in monitoring.overdue(
        ProcessExecution.objects.all(), {"": 30, "prepare": 5}
    )

    client.post(url, {"target:": "", "target:prepare": "5"})
    assert monitoring.targets("guiding-documents") == {"prepare": 5}
    without = monitoring.summary(ProcessExecution.objects.all(), timezone.localdate(), timezone.localdate())
    assert without["measures"]["DEADLINE_COMPLIANCE"]["value"] is None


def test_a_target_in_non_ascii_digits_is_refused_with_the_message(client, user_factory):
    from django.contrib.messages import get_messages
    from django.urls import reverse

    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    url = reverse("management:process-monitoring-targets", args=["guiding-documents"])
    response = client.post(url, {"target:": "²"})  # isdigit() is true for "²", int() refuses it
    assert response.status_code == 302
    assert [str(message) for message in get_messages(response.wsgi_request)] == [
        "A target is a whole number of days between 1 and 3650."
    ]
    assert monitoring.targets("guiding-documents") == {}


def test_panel_derives_owners_flags_attention_and_filters(client, unit, user_factory, document_case):
    from django.urls import reverse

    from core.models import OrganizationUnit
    from tests.support.it_processes import make_process

    author, reviewer, release, control, document = document_case
    late = _execution(_draft_revision(document, release, control, author))
    ActivityOccurrence.objects.filter(execution=late).update(entered_at=timezone.now() - timedelta(days=10))
    monitoring.set_targets(user_factory(role=Role.GOVERNANCE_MANAGER), "guiding-documents", {"prepare": 5})
    make_process(unit, reviewer, code="GD-PROC", workflow_keys=["guiding-documents"])
    branch = OrganizationUnit.objects.create(code="SUB", name="Sub unit", parent=unit)
    assert monitoring.owner_for("guiding-documents", branch.pk) == reviewer.pk  # nearest unit up the branch
    assert monitoring.owner_for("strategic-plan", branch.pk) is None

    client.force_login(reviewer)
    url = reverse("management:process-monitoring")
    rows = {row["entry"]["key"]: row for group in client.get(url).context["groups"] for row in group["rows"]}
    documents = rows["guiding-documents"]
    assert (documents["mine"], documents["health"], documents["figures"]["overdue"]) == (True, "attention", 1)
    assert documents["owners"] == [reviewer.get_full_name() or reviewer.get_username()]
    assert rows["strategic-plan"]["owners"] == [] and not rows["strategic-plan"]["mine"]
    assert len(rows) == 54
    mine = client.get(url + "?mine=1").context["groups"]
    assert [row["entry"]["key"] for group in mine for row in group["rows"]] == ["guiding-documents"]
    attention = client.get(url + "?health=attention").context["groups"]
    assert [row["entry"]["key"] for group in attention for row in group["rows"]] == ["guiding-documents"]


def test_late_work_alerts_each_responsible_and_sums_up_for_the_owner(unit, user_factory, document_case):
    from core.models import Notification
    from tests.support.it_processes import make_process

    author, reviewer, release, control, document = document_case
    reviewed = _draft_revision(document, release, control, author)
    submit_revision(reviewed, author, reviewer)
    other = GuidingDocument.objects.create(
        code="POL-LATE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    drafted = _draft_revision(other, release, control, author, number=2)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    make_process(unit, owner, code="GD-OWNED", workflow_keys=["guiding-documents"])
    monitoring.set_targets(
        user_factory(role=Role.GOVERNANCE_MANAGER), "guiding-documents", {"prepare": 2, "review": 2}
    )
    now = timezone.now()
    alerts = Notification.objects.filter(dedup_key__startswith="process-overdue:")

    def run(days):
        return monitoring.alert_overdue(now=now + timedelta(days=days))

    assert run(1) == {"sent": 0, "updated": 0, "settled": 0}
    # The reviewer is told; a draft in preparation has no responsible recorded. No owner notice yet.
    assert run(3) == {"sent": 1, "updated": 0, "settled": 0}
    notice = alerts.get(recipient=reviewer)
    assert (notice.severity, notice.category) == ("WARNING", "GOVERNANCE")
    assert str(_execution(reviewed).pk) in notice.link
    assert run(3)["sent"] == 0  # once per milestone
    assert not alerts.filter(recipient=owner).exists()

    # A week late: the reviewer gets the 7-day notice, the owner one notice counting both executions.
    assert run(10) == {"sent": 2, "updated": 0, "settled": 0}
    summary = alerts.get(recipient=owner)
    assert "attention=overdue" in summary.link and "2" in summary.message
    summary.read_at = now
    summary.save()
    assert run(10) == {"sent": 0, "updated": 0, "settled": 0}  # same counts: stays read

    approve_revision(reviewed, reviewer)
    assert run(10) == {"sent": 0, "updated": 1, "settled": 2}  # the reviewer's two notices settle
    summary.refresh_from_db()
    assert summary.read_at is None and "1" in summary.message

    drafted.delete()
    assert run(10) == {"sent": 0, "updated": 0, "settled": 1}  # nothing late: the summary settles
    assert not alerts.filter(read_at=None).exists()


def test_late_work_alerts_check_permissions_once_for_new_notices(document_case, unit, user_factory):
    author, reviewer, release, control, document = document_case
    other = GuidingDocument.objects.create(
        code="POL-LATE-2",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    for item in (document, other):
        submit_revision(_draft_revision(item, release, control, author), author, reviewer)
    monitoring.set_targets(user_factory(role=Role.GOVERNANCE_MANAGER), "guiding-documents", {"review": 2})
    now = timezone.now() + timedelta(days=3)

    with patch.object(monitoring, "readable_processes", wraps=monitoring.readable_processes) as readable:
        assert monitoring.alert_overdue(now=now)["sent"] == 2
        readable.assert_called_once_with(reviewer)
        readable.reset_mock()
        assert monitoring.alert_overdue(now=now)["sent"] == 0
        readable.assert_not_called()


def test_a_deviation_opens_an_improvement_with_frozen_operational_evidence(
    client, unit, user_factory, document_case
):
    from django.urls import reverse

    from governance.bpm_models import ProcessCycle
    from tests.support.it_processes import make_process

    author, reviewer, release, control, document = document_case
    _approved_document(unit, author, reviewer, "POL-DONE", "85")
    late = _execution(_draft_revision(document, release, control, author))
    ActivityOccurrence.objects.filter(execution=late).update(entered_at=timezone.now() - timedelta(days=10))
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    monitoring.set_targets(manager, "guiding-documents", {"prepare": 5})
    process = make_process(unit, reviewer, code="GD-IMPROVE", workflow_keys=["guiding-documents"])
    today = timezone.localdate()

    client.force_login(manager)
    page = client.get(reverse("management:process-monitoring-detail", args=["guiding-documents"]))
    offer = page.context["improvement"]
    assert offer["processes"] == [process] and "COMPLETED" in dict(offer["measures"])
    start_url = reverse("management:bpm-start", args=[process.pk]) + (
        f"?workflow=guiding-documents&measure=COMPLETED&start={today - timedelta(days=30)}&end={today}"
    )
    form = client.get(start_url).context["form"]
    data = {
        name: form[name].value() for name in ("title", "problem", "expected_outcome", "due_date", "priority")
    }
    assert "1" in data["problem"]
    response = client.post(start_url, data)
    cycle = ProcessCycle.objects.get(process=process)
    assert response.status_code == 302
    snapshot = cycle.origin_snapshot
    assert (snapshot["kind"], snapshot["process_key"], snapshot["measure"]) == (
        "operational",
        "guiding-documents",
        "COMPLETED",
    )
    assert (snapshot["value"], snapshot["population"], len(snapshot["digest"])) == ("1", 1, 64)
    assert (
        snapshot["digest"][:12]
        in client.get(reverse("management:bpm-cycle", args=[cycle.pk])).content.decode()
    )
    # One open cycle per process: the next deviation continues it.
    assert str(cycle.pk) in client.get(start_url)["Location"]

    with pytest.raises(ValidationError):  # the workflow must support the process
        monitoring.operational_origin(manager, process, "strategic-plan", "COMPLETED", today, today)
    cycle.origin_snapshot = {**snapshot, "value": "9"}
    with pytest.raises(ValidationError):  # frozen
        cycle.full_clean()


def test_a_domain_visibility_rule_narrows_executions_and_the_panel(monkeypatch, client, document_case):
    from django.urls import reverse

    from governance.models import GuidingDocumentRevision

    author, reviewer, release, control, document = document_case
    revision = _draft_revision(document, release, control, author)
    assert monitoring.executions(author, "guiding-documents").count() == 1
    original = monitoring.BY_PROCESS["guiding-documents"]

    class Hidden:
        def __getattr__(self, name):
            return getattr(original, name)

        def visible(self, actor):
            return GuidingDocumentRevision.objects.exclude(pk=revision.pk)

    monkeypatch.setitem(monitoring.BY_PROCESS, "guiding-documents", Hidden())
    assert not monitoring.executions(author, "guiding-documents").exists()
    client.force_login(author)
    rows = {
        row["entry"]["key"]: row
        for group in client.get(reverse("management:process-monitoring")).context["groups"]
        for row in group["rows"]
    }
    assert rows["guiding-documents"]["figures"]["running"] == 0
    detail = reverse("management:process-execution-detail", args=[_execution(revision).pk])
    assert client.get(detail).status_code == 404


def test_summary_and_alert_overdue_tolerate_running_execution_without_timestamps(document_case, user_factory):
    from governance.models import ActivityTarget
    from governance.services import process_execution as svc

    author, _reviewer, _release, _control, _document = document_case
    ProcessExecution.objects.create(
        definition=svc.definition_for("guiding-documents"),
        process_key="guiding-documents",
        subject_type="governance.guidingdocumentrevision",
        subject_id="999999",
        subject_label="Needs rebuild",
        unit=author.role_assignments.first().unit,
        state=ExecutionState.RUNNING,
        coverage=ExecutionCoverage.PARTIAL,
        started_at=None,
        first_event_at=None,
        needs_rebuild=True,
    )
    ActivityTarget.objects.create(process_key="guiding-documents", activity="", target_days=1)
    today = timezone.localdate()
    summary = svc.summary(svc.executions(author, "guiding-documents"), today - timedelta(days=7), today)
    assert summary["running"] == 1
    assert summary["age_median"] is None
    assert summary["age_max"] is None
    assert svc.alert_overdue(now=timezone.now() + timedelta(days=10)) == {
        "sent": 0,
        "updated": 0,
        "settled": 0,
    }


def test_volume_workflows_reject_indicator_source_and_measurement_prepare(client, unit, user_factory):
    from django.urls import reverse

    from governance.models import (
        Criticality,
        IndicatorOperationalSource,
        ITProcess,
        OperationalMeasure,
        PerformanceIndicator,
        ReferenceValue,
    )

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    contract_mgr = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    cat, _ = ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="OPS-VOL", defaults={"label": "Operations"}
    )
    uom, _ = ReferenceValue.objects.get_or_create(
        kind="INDICATOR_UNIT", code="COUNT", defaults={"label": "Count"}
    )
    proc = ITProcess.objects.create(
        code="VOL-PROC",
        name="Contract volume process",
        description="Desc",
        purpose="Purpose",
        inputs="In",
        outputs="Out",
        unit=unit,
        owner=manager,
        category=cat,
        criticality=Criticality.MEDIUM,
        next_review=timezone.localdate() + timedelta(days=90),
        workflow_keys=["contract-administration"],
    )
    indicator = PerformanceIndicator.objects.create(
        code="IND-VOL",
        name="Volume indicator",
        description="Desc",
        unit=unit,
        process=proc,
        owner=manager,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=uom,
        direction="AT_LEAST",
        target_value=1,
        warning_value=1,
        periodicity="MONTHLY",
        calculation_method="Count",
    )
    # Assign both governance indicator capability and contract reading to manager.
    role = RoleAssignment.objects.create(
        user=manager, role=contract_mgr.role_assignments.first().role, unit=unit
    )
    assert role
    client.force_login(manager)
    assert monitoring.counted_by_volume("contract-administration")

    source_resp = client.post(
        reverse("management:process-monitoring-indicator-source", args=["contract-administration"]),
        {"indicator": indicator.pk, "measure": OperationalMeasure.COMPLETED},
    )
    assert source_resp.status_code == 404
    assert not IndicatorOperationalSource.objects.filter(indicator=indicator).exists()

    today = timezone.localdate()
    prepare_resp = client.post(
        reverse("management:process-monitoring-measurement-prepare", args=["contract-administration"]),
        {"indicator": indicator.pk, "start": today - timedelta(days=7), "end": today},
    )
    assert prepare_resp.status_code == 404
