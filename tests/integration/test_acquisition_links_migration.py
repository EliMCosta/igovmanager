import importlib

import pytest
from django.apps import apps

from core.models import Notification

migration = importlib.import_module("core.migrations.0028_acquisition_links_in_portfolio")


@pytest.mark.django_db
def test_stored_acquisition_links_move_to_the_portfolio_group_and_back(user_factory):
    user = user_factory()
    links = ["/manage/acquisition-items/1/?tab=receipts", "/manage/acquisition-catalogs/", "/manage/tasks/"]
    for index, link in enumerate(links):
        Notification.objects.create(recipient=user, title="T", message="M", link=link, dedup_key=str(index))

    migration.move(migration.OLD, migration.NEW)(apps, None)
    assert sorted(Notification.objects.values_list("link", flat=True)) == [
        "/manage/portfolio/acquisition-catalogs/",
        "/manage/portfolio/acquisition-items/1/?tab=receipts",
        "/manage/tasks/",
    ]

    migration.move(migration.NEW, migration.OLD)(apps, None)
    assert sorted(Notification.objects.values_list("link", flat=True)) == sorted(links)
