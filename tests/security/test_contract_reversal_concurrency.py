import pytest
from django.core.exceptions import ValidationError

from governance.models import FinancialEntry
from tests.support.contract_integrity import concurrently, financial_entry
from tests.support.contract_integrity import contract_case as _contract_case

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgres]
contract_case = _contract_case


def test_concurrent_reversals_cannot_exceed_original(contract_case):
    actor, supplier, contract = contract_case
    original = financial_entry(contract, "COMMITMENT", "400", "ORIGINAL")

    def reverse(index):
        try:
            financial_entry(contract, "REVERSAL", "300", reversal_of=original, reference=f"R-{index}")
        except ValidationError:
            return False
        return True

    assert sorted(concurrently(2, reverse)) == [False, True]
    assert FinancialEntry.objects.filter(reversal_of=original).count() == 1
    assert contract.committed_amount == 100
    assert contract.available_balance == 900
