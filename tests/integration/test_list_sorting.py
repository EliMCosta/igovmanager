from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.models import Product, Supplier
from work.services import create_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def reader(user_factory):
    capabilities = (
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.PRODUCTS_MANAGE,
        CapabilityCode.SUPPLIERS_MANAGE,
    )
    role = AccessRole.objects.create(code="LIST_SORTING", name="List sorting")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                code for capability in capabilities for code in granular_codes_for_capability(capability)
            }
        )
    )
    actor = user_factory(role=None)
    RoleAssignment.objects.create(user=actor, role=role, unit=None)
    return actor


def _sorted(client, url, sort, **params):
    response = client.get(url, {"sort": sort, **params})
    assert response.status_code == 200
    return response


def test_supplier_list_sorts_by_name_both_ways(client, reader):
    Supplier.objects.create(legal_name="SORT Bravo")
    Supplier.objects.create(legal_name="SORT Alfa")
    client.force_login(reader)
    url = reverse("management:supplier-list")

    ascending = _sorted(client, url, "name", q="SORT", status="")
    descending = _sorted(client, url, "-name", q="SORT", status="")

    assert [item.legal_name for item in ascending.context["page"]] == ["SORT Alfa", "SORT Bravo"]
    assert [item.legal_name for item in descending.context["page"]] == ["SORT Bravo", "SORT Alfa"]
    assert 'aria-sort="ascending"' in ascending.content.decode()
    assert 'aria-sort="descending"' in descending.content.decode()


def test_project_list_sorts_by_planned_end_both_ways(client, reader, unit):
    today = timezone.localdate()
    for code, days in (("SORT-A", 60), ("SORT-B", 30)):
        create_project(
            actor=reader,
            code=code,
            title=code,
            description="Sorting",
            manager=reader,
            unit=unit,
            planned_start=today,
            planned_end=today + timedelta(days=days),
        )
    client.force_login(reader)
    url = reverse("management:project-list")

    ascending = _sorted(client, url, "end", q="SORT-", status="")
    descending = _sorted(client, url, "-end", q="SORT-", status="")

    assert ascending.context["can_view_ppm"]  # the PPM path re-sorts precomputed ids
    assert [item.code for item in ascending.context["page"]] == ["SORT-B", "SORT-A"]
    assert [item.code for item in descending.context["page"]] == ["SORT-A", "SORT-B"]
    assert 'aria-sort="ascending"' in ascending.content.decode()


def test_product_list_sorts_by_name_both_ways(client, reader, unit):
    for name in ("SORT Bravo", "SORT Alfa"):
        Product.objects.create(
            name=name, description="-", unit=unit, owner=reader, purpose="-", expected_results="-"
        )
    client.force_login(reader)
    url = reverse("management:product-list")

    ascending = _sorted(client, url, "name", q="SORT", lifecycle="")
    descending = _sorted(client, url, "-name", q="SORT", lifecycle="")

    assert [item.name for item in ascending.context["page"]] == ["SORT Alfa", "SORT Bravo"]
    assert [item.name for item in descending.context["page"]] == ["SORT Bravo", "SORT Alfa"]
    assert 'aria-sort="descending"' in descending.content.decode()
