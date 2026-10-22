from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from core.models import TASK_GRAPH_LOCK, AuditEvent, BackgroundJob
from governance import models as m
from governance.services import planning
from tests.support.client import NavigationClient
from tests.support.planning import _blank_pdf, _decision
from tests.support.planning_performance import approval_workload
from work import reconciliation
from work.models import Task

pytestmark = pytest.mark.django_db


@pytest.fixture
def approval_case(unit, user_factory, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return approval_workload(unit, user_factory(superuser=True), user_factory(superuser=True))


def final_decision(revision):
    values = _decision("PERF-FINAL")
    values.pop("evidence_url")
    return planning.decide_plan_revision(
        revision,
        revision.decision_recorder,
        **values,
        upload=_blank_pdf(),
        expected_state="REVIEW",
    )


def decision_payload():
    values = _decision("PERF-FINAL")
    values.pop("evidence_url")
    return {**values, "expected_state": "REVIEW", "evidence": _blank_pdf()}


def demands(revision):
    return m.PlanningDemand.objects.filter(plan_entries__campaign__foundation=revision.foundation)


def test_final_approval_batches_users_and_preserves_source_audit(
    approval_case, django_capture_on_commit_callbacks
):
    revision = approval_case
    with patch.object(
        reconciliation, "reconcile_responsibilities", wraps=reconciliation.reconcile_responsibilities
    ) as sync:
        with django_capture_on_commit_callbacks(execute=True):
            result = final_decision(revision)
            assert not sync.called
            assert result.state == "APPROVED"
            assert result.monitoring_periods.count() == 8
            assert demands(result).filter(state="PLANNED").count() == 45
        assert sync.call_count == 1
    assert {revision.decision_recorder_id, revision.plan.cycle.owner_id} <= sync.call_args.args[0]
    task = Task.objects.get(source_type="governance", source_object_id=str(revision.pk))
    assert task.status == "DONE"
    period_ids = [str(pk) for pk in result.monitoring_periods.values_list("pk", flat=True)]
    assert (
        AuditEvent.objects.filter(
            action="CREATE", object_type="governance.planningmonitoringperiod", object_id__in=period_ids
        ).count()
        == 8
    )
    decision = result.decisions.get(gate="FINAL_DRAFT")
    assert decision.evidence and decision.evidence_sha256


def test_approval_rollback_discards_tasks_and_all_source_changes(
    approval_case, django_capture_on_commit_callbacks
):
    revision = approval_case
    mark = planning.mark_plan_demands

    def fail_after_demands(item):
        mark(item)
        raise RuntimeError("Synthetic failure after all source writes")

    with patch.object(reconciliation, "reconcile_responsibilities") as sync:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with patch.object(planning, "mark_plan_demands", fail_after_demands), pytest.raises(RuntimeError):
                final_decision(revision)
        assert not callbacks and not sync.called
    revision.refresh_from_db()
    revision.plan.refresh_from_db()
    assert revision.state == "REVIEW" and revision.plan.current_revision_id is None
    assert not revision.monitoring_periods.exists()
    assert demands(revision).filter(state="OPEN").count() == 45
    assert not revision.decisions.filter(gate="FINAL_DRAFT").exists()


@pytest.mark.parametrize("raises", [False, True])
def test_postcommit_sync_failure_queues_recovery_and_keeps_the_approval(
    approval_case, django_capture_on_commit_callbacks, raises
):
    with patch.object(
        reconciliation,
        "reconcile_responsibilities",
        side_effect=RuntimeError("Synthetic sync failure") if raises else None,
        return_value={"failures": 1},
    ) as sync:
        with django_capture_on_commit_callbacks(execute=True):
            final_decision(approval_case)
    assert sync.call_count == 1
    approval_case.refresh_from_db()
    assert approval_case.state == "APPROVED"
    assert BackgroundJob.objects.filter(
        job_type="work.reconcile", unique_key__startswith="work-reconcile:retry:", status="PENDING"
    ).exists()


def test_demand_handover_reconciles_previous_and_current_people_after_commit(
    approval_case, user_factory, django_capture_on_commit_callbacks
):
    demand = demands(approval_case).first()
    before = demand.owner_id
    replacement = user_factory(superuser=True)
    with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 0}) as sync:
        with django_capture_on_commit_callbacks(execute=True):
            demand.owner = replacement
            demand.save(update_fields=["owner", "updated_at"])
            demand.save(update_fields=["updated_at"])
            assert not sync.called
        assert sync.call_count == 1
    assert {before, replacement.pk, demand.requester_id} <= sync.call_args.args[0]


def test_consolidation_preserves_weights_ties_manual_positions_and_audit_without_sync(
    approval_case, django_capture_on_commit_callbacks
):
    revision = approval_case
    foundation, manager = revision.foundation, revision.plan.cycle.owner
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    foundation.refresh_from_db()
    campaign = foundation.need_campaign
    m.PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="CLOSED")
    needs = list(campaign.needs.order_by("code"))
    campaign.needs.update(manual_rank=None, rank_override_reason="")
    criterion = foundation.priority_criteria.get()
    m.PlanningPriorityCriterion.objects.filter(pk=criterion.pk).update(weight=Decimal("33.33"))
    second = m.PlanningPriorityCriterion.objects.create(
        foundation=foundation, code="B", name="Benefit", description="Benefit", weight=Decimal("66.67")
    )
    m.PlanningNeedScore.objects.filter(need__in=needs).update(value=0)
    m.PlanningNeedScore.objects.bulk_create(
        [m.PlanningNeedScore(need=need, criterion=second, value=0, scored_by=manager) for need in needs]
    )
    m.PlanningNeedScore.objects.filter(need__in=needs[:2], criterion=criterion).update(value=1)
    m.PlanningNeedScore.objects.filter(need__in=needs[:2], criterion=second).update(value=3)
    m.PlanningNeedScore.objects.filter(need=needs[2]).update(value=5)
    m.PlanningNeed.objects.filter(pk=needs[2].pk).update(
        manual_rank=2, rank_override_reason="Committee decision"
    )
    reconciliation.reconcile_responsibilities({manager.pk})  # establish the editable foundation's task
    before = AuditEvent.objects.filter(action="UPDATE", object_type="governance.planningneed").count()
    with patch.object(reconciliation, "reconcile_responsibilities") as sync:
        with django_capture_on_commit_callbacks(execute=True), CaptureQueriesContext(connection) as queries:
            planning.consolidate_need_campaign(campaign, manager)
        assert not sync.called
    for need in needs[:3]:
        need.refresh_from_db()
    assert [need.manual_rank for need in needs[:3]] == [1, 3, 2]
    assert needs[0].weighted_score == needs[1].weighted_score == Decimal("2.33")
    assert needs[2].rank_override_reason == "Committee decision"
    assert (
        AuditEvent.objects.filter(action="UPDATE", object_type="governance.planningneed").count()
        == before + 44
    )
    score_reads = [query for query in queries if 'FROM "governance_planningneedscore"' in query["sql"]]
    assert len(score_reads) == 1
    # An extra relevant field must not be swallowed by the classification-only shortcut.
    needs[0].state = "RETURNED"
    with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 0}) as sync:
        needs[0].save(update_fields=["state", "manual_rank", "rank_override_reason", "updated_at"])
    assert sync.call_count == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_http_approval_syncs_after_commit_with_graph_released_before_response(approval_case, caplog):
    import psycopg

    revision = approval_case
    client = NavigationClient()
    client.force_login(revision.decision_recorder)
    request_id = uuid4()
    observed = []
    original = reconciliation.reconcile_responsibilities

    def inspect_commit(user_ids):
        assert not connection.in_atomic_block
        params = connection.get_connection_params()
        with psycopg.connect(**params) as other:
            assert other.execute("SELECT pg_try_advisory_xact_lock(%s)", [TASK_GRAPH_LOCK]).fetchone()[0]
            assert (
                other.execute(
                    "SELECT state FROM governance_ictplanrevision WHERE id=%s", [revision.pk]
                ).fetchone()[0]
                == "APPROVED"
            )
        result = original(user_ids)
        observed.append(user_ids)
        return result

    caplog.clear()
    with caplog.at_level("INFO", logger="core.telemetry"):
        with patch.object(reconciliation, "reconcile_responsibilities", inspect_commit):
            response = client.post(
                f"/api/v1/management/planning/revisions/{revision.pk}/decide/",
                decision_payload(),
                HTTP_X_REQUEST_ID=str(request_id),
            )
    assert response.status_code == 200, response.content
    assert response["X-Request-ID"] == str(request_id)
    assert len(observed) == 1
    assert revision.monitoring_periods.count() == 8
    assert demands(revision).filter(state="PLANNED").count() == 45
    assert Task.objects.get(source_type="governance", source_object_id=str(revision.pk)).status == "DONE"
    timings = [record for record in caplog.records if hasattr(record, "timing_operation")]
    names = [record.timing_operation for record in timings]
    assert names.index("planning.approval.transaction") < names.index("work.reconcile.after_commit")
    assert names.index("work.reconcile.after_commit") < names.index("planning.response")
    assert all(record.timing_request_id == request_id for record in timings)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_final_approvals_do_not_deadlock_or_duplicate_the_decision(approval_case):
    clients = [NavigationClient(), NavigationClient()]
    for client in clients:
        client.force_login(approval_case.decision_recorder)
    barrier = Barrier(2)

    def decide(client):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET statement_timeout='10s'")
            barrier.wait(timeout=10)
            return client.post(
                f"/api/v1/management/planning/revisions/{approval_case.pk}/decide/", decision_payload()
            ).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(decide, clients))
    assert sorted(outcomes) == [200, 400]
    assert approval_case.decisions.filter(gate="FINAL_DRAFT", outcome="APPROVED").count() == 1
    assert approval_case.monitoring_periods.count() == 8
    assert demands(approval_case).filter(state="PLANNED").count() == 45
