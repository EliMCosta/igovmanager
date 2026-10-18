from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import transaction

from work.reconciliation import reconcile_after_commit

pytestmark = [pytest.mark.django_db]


def _run(callbacks):
    with patch("work.reconciliation.reconcile_responsibilities", return_value={"failures": 0}) as sync:
        for callback in callbacks:
            callback()
    return [call.args[0] for call in sync.call_args_list]


def test_one_transaction_reconciles_the_union_of_its_users_once(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks() as callbacks:
        reconcile_after_commit({1, 2})
        reconcile_after_commit({2, 3})
        with transaction.atomic():
            reconcile_after_commit({4})
    assert _run(callbacks) == [{1, 2, 3, 4}]


def test_a_rolled_back_registration_does_not_swallow_later_users(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks() as callbacks:
        with pytest.raises(RuntimeError), transaction.atomic():
            reconcile_after_commit({1})
            raise RuntimeError
        reconcile_after_commit({2})
        reconcile_after_commit({3})
    assert _run(callbacks) == [{2, 3}]


def test_the_next_transaction_registers_its_own_callback(django_capture_on_commit_callbacks):
    with patch("work.reconciliation.reconcile_responsibilities", return_value={"failures": 0}) as sync:
        with django_capture_on_commit_callbacks(execute=True):
            reconcile_after_commit({1})
        with django_capture_on_commit_callbacks(execute=True):
            reconcile_after_commit({2})
    assert [call.args[0] for call in sync.call_args_list] == [{1}, {2}]


def test_a_callback_that_ran_is_not_joined_again():
    from django.db import connection

    with patch("work.reconciliation.reconcile_responsibilities", return_value={"failures": 0}) as sync:
        reconcile_after_commit({1})
        first = connection.run_on_commit[-1][1]
        first()  # in a test transaction the entry stays listed after it ran
        reconcile_after_commit({2})
        second = connection.run_on_commit[-1][1]
        second()
    assert second is not first
    assert [call.args[0] for call in sync.call_args_list] == [{1}, {2}]


def test_deleted_sources_reconcile_their_people_once_after_commit(
    unit, user_factory, django_capture_on_commit_callbacks
):
    from governance.models import Contract, ContractAssignment, Supplier

    contract = Contract.objects.create(
        number="DEL-1",
        year=2026,
        object="Service",
        supplier=Supplier.objects.create(legal_name="S"),
        unit=unit,
    )
    first, second = user_factory(), user_factory()
    assignments = [
        ContractAssignment.objects.create(contract=contract, role=role, user=user, name="Named")
        for role, user in (("MANAGER", first), ("INSPECTOR", second))
    ]
    with patch("work.reconciliation.reconcile_responsibilities", return_value={"failures": 0}) as sync:
        with django_capture_on_commit_callbacks() as callbacks:
            for assignment in assignments:
                assignment.delete()
            assert not sync.called  # not row by row inside the delete
    [users] = _run(callbacks)
    assert {first.pk, second.pk} <= users
