import pytest
from django.urls import reverse

from core.models import Role
from governance.models import Supplier

pytestmark = pytest.mark.django_db


def test_breadcrumb_returns_to_the_filtered_list(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    supplier = Supplier.objects.create(legal_name="Acme")
    client.force_login(user)
    list_url = reverse("management:supplier-list")
    client.get(list_url, {"q": "Acme", "status": "ACTIVE"})
    detail = client.get(reverse("management:supplier-detail", args=[supplier.pk]))
    crumbs = detail.context["management_navigation"]["breadcrumbs"]
    [crumb] = [crumb for crumb in crumbs if crumb.get("url", "").startswith(list_url)]
    # The search text is not remembered; the filters are.
    assert crumb["url"] == f"{list_url}?status=ACTIVE"

    client.get(list_url)
    detail = client.get(reverse("management:supplier-detail", args=[supplier.pk]))
    crumbs = detail.context["management_navigation"]["breadcrumbs"]
    assert any(crumb.get("url") == list_url for crumb in crumbs)
