"""Opt-in PostgreSQL benchmark: real approval endpoint and 45-need consolidation.

Run with the disposable POSTGRES_* settings:
pytest tests/performance/bench_planning.py --ds=tests.settings.postgres -n0 -s

Each repetition restores the same committed database snapshot, outside the timed
interval. HTTP measurements include Django middleware, multipart PDF validation,
local evidence storage, commit, task synchronization and response serialization;
they exclude a network proxy and artifact-worker execution.
"""

import json
import os
import statistics
from time import perf_counter
from unittest.mock import patch

import pytest
from django.db import connection

from governance import models as m
from governance.services import planning
from tests.support.planning import _blank_pdf, _decision
from tests.support.planning_performance import approval_workload
from work import reconciliation
from work.models import Task

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]
REPEAT = int(os.environ.get("BENCH_REPEAT", "3"))


def test_planning_approval_and_consolidation(client, unit, user_factory, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    revision = approval_workload(unit, user_factory(superuser=True), user_factory(superuser=True))
    manager, approver = revision.plan.cycle.owner, revision.decision_recorder
    client.force_login(approver)
    database = connection.settings_dict["NAME"]
    template = f"{database}_planning_seed"
    quote = connection.ops.quote_name
    connection.close()
    with connection._nodb_cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {quote(template)} TEMPLATE {quote(database)}")

    def restore():
        connection.close()
        with connection._nodb_cursor() as cursor:
            cursor.execute(f"DROP DATABASE {quote(database)}")
            cursor.execute(f"CREATE DATABASE {quote(database)} TEMPLATE {quote(template)}")

    results = []
    try:
        for repeat in range(REPEAT):
            for operation in ("approval_http", "consolidation_service"):
                restore()
                if operation == "consolidation_service":
                    m.PlanningFoundationRevision.objects.filter(pk=revision.foundation_id).update(
                        state="DIAGNOSIS_DRAFT"
                    )
                    m.PlanningNeedCampaign.objects.filter(foundation=revision.foundation).update(
                        state="CLOSED"
                    )
                    m.PlanningNeed.objects.filter(campaign__foundation=revision.foundation).update(
                        manual_rank=None, rank_override_reason=""
                    )
                    reconciliation.reconcile_responsibilities({manager.pk})
                queries = 0

                def count(execute, sql, params, many, context):
                    nonlocal queries
                    queries += 1
                    return execute(sql, params, many, context)

                with patch.object(
                    reconciliation,
                    "reconcile_responsibilities",
                    wraps=reconciliation.reconcile_responsibilities,
                ) as sync:
                    with connection.execute_wrapper(count):
                        started = perf_counter()
                        if operation == "approval_http":
                            payload = _decision("PERF-FINAL")
                            payload.pop("evidence_url")
                            response = client.post(
                                f"/api/v1/management/planning/revisions/{revision.pk}/decide/",
                                {**payload, "expected_state": "REVIEW", "evidence": _blank_pdf()},
                            )
                            assert response.status_code == 200, response.content
                        else:
                            planning.consolidate_need_campaign(revision.foundation.need_campaign, manager)
                        elapsed = perf_counter() - started
                if operation == "approval_http":
                    assert revision.monitoring_periods.count() == 8
                    assert (
                        m.PlanningDemand.objects.filter(
                            plan_entries__campaign__foundation=revision.foundation, state="PLANNED"
                        ).count()
                        == 45
                    )
                    assert (
                        Task.objects.get(source_type="governance", source_object_id=str(revision.pk)).status
                        == "DONE"
                    )
                else:
                    assert sorted(
                        revision.foundation.need_campaign.needs.values_list("manual_rank", flat=True)
                    ) == list(range(1, 46))
                result = {
                    "operation": operation,
                    "repeat": repeat + 1,
                    "elapsed_s": round(elapsed, 4),
                    "queries": queries,
                    "reconciliations": sync.call_count,
                }
                results.append(result)
                print("PLANNING_BENCH " + json.dumps(result), flush=True)
        summary = {
            operation: {
                key: statistics.median(result[key] for result in results if result["operation"] == operation)
                for key in ("elapsed_s", "queries", "reconciliations")
            }
            for operation in {result["operation"] for result in results}
        }
        print("PLANNING_BENCH_MEDIANS " + json.dumps(summary), flush=True)
    finally:
        connection.close()
        with connection._nodb_cursor() as cursor:
            cursor.execute(f"DROP DATABASE {quote(template)}")
