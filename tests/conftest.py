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
        locale = request.node.get_closest_marker("locale")
        if locale is None or locale.args:
            from core.models import UserIdentity

            UserIdentity.objects.filter(user=user).update(
                preferred_language=locale.args[0] if locale else "pt-br"
            )
        return user

    return create


@pytest.fixture(autouse=True)
def portuguese_ui_contract(request):
    """Keep the existing UI suite exercising Portuguese; locale tests cover English and Spanish."""
    locale = request.node.get_closest_marker("locale")
    if (locale and not locale.args) or ("unit" in request.node.path.parts and not locale):
        yield
        return
    from django.utils import translation

    if "client" in request.fixturenames:
        request.getfixturevalue("client").defaults["HTTP_ACCEPT_LANGUAGE"] = (
            locale.args[0] if locale else "pt-br"
        )
    with translation.override(locale.args[0] if locale else "pt-br"):
        yield


def pytest_addoption(parser):
    parser.addoption("--run-browser", action="store_true", help="Run browser scenarios")
    parser.addoption("--run-external", action="store_true", help="Run external-service scenarios")


def pytest_itemcollected(item):
    if "migrations" in item.path.relative_to(item.config.rootpath).parts:
        item.add_marker(pytest.mark.migration)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if config.option.collectonly:
        return
    from django.db import connection

    expression = config.option.markexpr
    selected, deselected = [], []
    for item in items:
        requirements = {name for name in ("browser", "external", "postgres") if item.get_closest_marker(name)}
        unavailable = set()
        for name in ("browser", "external"):
            if name in requirements and not config.getoption(f"--run-{name}"):
                unavailable.add(name)
        if "postgres" in requirements and connection.vendor != "postgresql":
            if "postgres" in expression:
                raise pytest.UsageError(
                    "PostgreSQL tests require --ds=tests.settings.postgres and disposable database credentials"
                )
            unavailable.add("postgres")
        (deselected if unavailable else selected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
