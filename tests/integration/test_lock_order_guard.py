"""The canonical lock-order guard (tests/support/lock_order.py) catches what it promises."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, transaction

from core.sod import lock_access_changes
from tests.support.lock_order import canonical_lock_order
from work.project_services import lock_graph

pytestmark = [pytest.mark.postgres, pytest.mark.no_lock_order_guard]
INVERSION = r"lock 734821049 requested while holding \[734821057\]"


def _graph_then_access():
    with transaction.atomic():
        lock_graph()
        lock_access_changes()


@pytest.mark.django_db
def test_guard_flags_an_inversion_inside_the_test_transaction():
    with pytest.raises(AssertionError, match=INVERSION), canonical_lock_order():
        _graph_then_access()


@pytest.mark.django_db
def test_guard_ignores_independent_calls_inside_the_test_transaction():
    with canonical_lock_order():
        with transaction.atomic():
            lock_graph()
        with transaction.atomic():
            lock_access_changes()


@pytest.mark.django_db(transaction=True)
def test_guard_flags_an_inversion_in_a_transaction():
    with pytest.raises(AssertionError, match=INVERSION), canonical_lock_order():
        _graph_then_access()


@pytest.mark.django_db
def test_guard_flags_an_inversion_in_a_worker_thread():
    def work():
        try:
            _graph_then_access()
        finally:
            connection.close()

    with pytest.raises(AssertionError, match=INVERSION), canonical_lock_order():
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(work).result()
