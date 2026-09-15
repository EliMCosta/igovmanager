from __future__ import annotations

import pytest

from governance.models import (
    Contract,
    Supplier,
)


@pytest.fixture
def supplier():
    return Supplier.objects.create(
        legal_name="Fornecedor Exemplo S.A.",
        tax_id="11222333000181",
        tax_country="BR",
    )


@pytest.fixture
def contract(unit, supplier):
    return Contract.objects.create(
        number="10",
        year=2026,
        object="Sustentação de serviços digitais",
        supplier=supplier,
        unit=unit,
    )
