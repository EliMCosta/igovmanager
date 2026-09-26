import pytest
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext

from core.models import Role
from governance.models import GovernanceRisk
from tests.performance.bench_reconcile import _risk
from work.reconciliation import reconcile_responsibilities


@pytest.mark.django_db
def test_source_save_query_count_does_not_grow_with_owner_open_items(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    def save_queries(total):
        existing = GovernanceRisk.objects.filter(owner=owner).count()
        QuerySet(GovernanceRisk).bulk_create([_risk(unit, owner, f"Q-{i}") for i in range(existing, total)])
        reconcile_responsibilities({owner.pk})
        risk = GovernanceRisk.objects.filter(owner=owner).first()
        risk.title = f"Revisado {total}"
        with CaptureQueriesContext(connection) as queries:
            risk.save()
        return len(queries)

    assert save_queries(3) == save_queries(30)
