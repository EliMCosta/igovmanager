from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from core.models import OrganizationUnit, Role, RoleAssignment


@pytest.fixture
def unit():
    return OrganizationUnit.objects.create(code="TIC", name="Tecnologia da Informação")


@pytest.fixture
def other_unit():
    return OrganizationUnit.objects.create(code="ADM", name="Administração")


@pytest.fixture
def user_factory(request):
    counter = 0

    def create(*, role=Role.VIEWER, unit=None, superuser=False, username=None):
        nonlocal counter
        counter += 1
        user = get_user_model().objects.create_user(
            username=username or f"user{counter}",
            password="correct-horse-battery-staple",
            is_superuser=superuser,
            is_staff=superuser,
        )
        if role and not superuser:
            RoleAssignment.objects.create(user=user, role=role, unit=unit)
        if not request.module.__name__.startswith("test_localization"):
            from core.models import UserIdentity

            UserIdentity.objects.filter(user=user).update(preferred_language="pt-br")
        return user

    return create


@pytest.fixture(autouse=True)
def portuguese_ui_contract(request, client):
    """Keep the existing UI suite exercising Portuguese; locale tests cover English and Spanish."""
    if request.module.__name__.endswith("test_localization"):
        yield
        return
    from django.utils import translation

    client.defaults["HTTP_ACCEPT_LANGUAGE"] = "pt-br"
    with translation.override("pt-br"):
        yield
