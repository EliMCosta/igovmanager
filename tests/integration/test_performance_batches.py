from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction

from governance.services import bpms_plan
from work import reconciliation

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(params=["responsibilities", "projection"])
def batch(request):
    if request.param == "responsibilities":
        with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 0}) as run:
            yield lambda values: reconciliation.reconcile_after_commit(values), run, True
    else:
        with patch.object(bpms_plan, "reproject") as run:
            yield lambda values: [bpms_plan.schedule_reprojection(pk) for pk in values], run, False


def observed(batch):
    _schedule, run, grouped = batch
    if grouped:
        return [set(call.args[0]) for call in run.call_args_list]
    return [{call.args[0]} for call in run.call_args_list]


def test_rolled_back_contributions_do_not_expand_a_surviving_batch(batch):
    schedule, run, grouped = batch
    with transaction.atomic():
        schedule({1})
        for pk in range(2, 13):
            with pytest.raises(RuntimeError), transaction.atomic():
                schedule({1, pk})
                raise RuntimeError("abort inner contribution")
        with transaction.atomic():
            schedule({1, 20})
            with transaction.atomic():
                schedule({21})
        assert not run.called
    assert observed(batch) == ([{1, 20, 21}] if grouped else [{1}, {20}, {21}])


def test_first_intent_rolled_back_then_valid_intent_is_not_lost(batch):
    schedule, _run, _grouped = batch
    with transaction.atomic():
        with pytest.raises(RuntimeError), transaction.atomic():
            schedule({1})
            raise RuntimeError
        schedule({2})
    assert observed(batch) == [{2}]


def test_released_savepoint_inside_aborted_savepoint_is_discarded(batch):
    schedule, _run, _grouped = batch
    with transaction.atomic():
        schedule({1})
        with pytest.raises(RuntimeError), transaction.atomic():
            with transaction.atomic():
                schedule({2})
            raise RuntimeError
    assert observed(batch) == [{1}]


def test_root_rollback_and_next_transaction_have_independent_lifetimes(batch):
    schedule, run, _grouped = batch
    with pytest.raises(RuntimeError), transaction.atomic():
        schedule({1})
        raise RuntimeError
    assert not run.called
    with transaction.atomic():
        schedule({2})
    with transaction.atomic():
        schedule({3})
    schedule({4})  # autocommit is still synchronous
    assert observed(batch) == [{2}, {3}, {4}]


def test_reprojection_failure_does_not_drop_other_instances():
    with patch.object(bpms_plan, "reproject", side_effect=[RuntimeError("failed"), None]) as run:
        with transaction.atomic():
            bpms_plan.schedule_reprojection(1)
            bpms_plan.schedule_reprojection(2)
            bpms_plan.schedule_reprojection(2)
        assert run.call_count == 2


def test_explicit_responsibility_batch_flushes_once_before_commit_and_handles_savepoints():
    with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 0}) as run:
        with transaction.atomic(), reconciliation.deferred_responsibilities():
            reconciliation.defer_responsibilities({1})
            with pytest.raises(RuntimeError), transaction.atomic():
                reconciliation.reconcile_after_commit({2})
                raise RuntimeError
            with reconciliation.deferred_responsibilities():
                reconciliation.reconcile_after_commit({3})
            assert not run.called
        assert [call.args[0] for call in run.call_args_list] == [{1, 3}]
        assert not connection.run_on_commit


def test_explicit_batch_failure_rolls_back_business_data(unit):
    from django.core.exceptions import ValidationError

    from core.models import OrganizationUnit

    with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 1}):
        with pytest.raises(ValidationError), transaction.atomic(), reconciliation.deferred_responsibilities():
            OrganizationUnit.objects.filter(pk=unit.pk).update(name="Must roll back")
            reconciliation.defer_responsibilities({1})
    unit.refresh_from_db()
    assert unit.name != "Must roll back"
    assert not connection.run_on_commit


@pytest.mark.postgres
def test_batches_are_connection_local_with_real_concurrent_transactions(batch):
    if connection.vendor != "postgresql":
        pytest.skip("requires disposable PostgreSQL")
    schedule, _run, grouped = batch
    barrier = Barrier(2)

    def commit(pk):
        conn = connections["default"]
        try:
            with transaction.atomic():
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                schedule({pk})
                barrier.wait(timeout=10)
            return pid
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        pids = list(pool.map(commit, [1, 2]))
    assert len(set(pids)) == 2
    assert sorted(observed(batch), key=lambda values: min(values)) == [{1}, {2}]


def test_manual_transaction_management_cannot_run_commit_work_early(batch):
    schedule, run, _grouped = batch
    connection.set_autocommit(False)
    try:
        with pytest.raises(transaction.TransactionManagementError, match="manual transaction management"):
            schedule({1})
        assert not run.called
    finally:
        connection.rollback()
        connection.set_autocommit(True)
