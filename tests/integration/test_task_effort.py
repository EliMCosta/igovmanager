from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from tests.support.work import grant_work_management
from work.models import TaskTimeEntry
from work.services import create_task, log_time, update_task

pytestmark = pytest.mark.django_db


def _task(unit, user_factory):
    owner = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    task = create_task(
        actor=owner, title="Migrate mail", unit=unit, assignee=owner, estimated_hours=Decimal("16")
    )
    return owner, task


def test_assignee_logs_time_against_the_estimate(client, unit, user_factory):
    owner, task = _task(unit, user_factory)
    assert task.estimated_hours == Decimal("16")
    log_time(
        actor=owner, task=task, spent_on=timezone.localdate(), hours=Decimal("3.5"), note="Mailbox export"
    )
    with pytest.raises(ValidationError):
        log_time(
            actor=owner, task=task, spent_on=timezone.localdate() + timedelta(days=1), hours=Decimal("1")
        )
    stranger = user_factory(role=Role.VIEWER, unit=unit)
    with pytest.raises(PermissionDenied):
        log_time(actor=stranger, task=task, spent_on=timezone.localdate(), hours=Decimal("1"))

    client.force_login(owner)
    page = client.get(reverse("management:task-detail", args=[task.pk]))
    assert page.context["logged_hours"] == Decimal("3.5")
    response = client.post(
        reverse("management:task-log-time", args=[task.pk]),
        {"spent_on": timezone.localdate().isoformat(), "hours": "2", "note": ""},
    )
    assert response.status_code == 302
    assert TaskTimeEntry.objects.filter(task=task).count() == 2


def test_estimate_is_editable(unit, user_factory):
    owner, task = _task(unit, user_factory)
    update_task(actor=owner, task=task, estimated_hours=Decimal("20"))
    task.refresh_from_db()
    assert task.estimated_hours == Decimal("20")


def test_time_log_limits(unit, user_factory):
    owner, task = _task(unit, user_factory)
    today = timezone.localdate()
    with pytest.raises(ValidationError):
        log_time(actor=owner, task=task, spent_on=today - timedelta(days=400), hours=Decimal("1"))
    log_time(actor=owner, task=task, spent_on=today, hours=Decimal("20"))
    with pytest.raises(ValidationError):
        log_time(actor=owner, task=task, spent_on=today, hours=Decimal("5"))


def test_read_only_assignee_cannot_log_time(unit, user_factory):
    owner, task = _task(unit, user_factory)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    type(task).objects.filter(pk=task.pk).update(assignee=viewer)
    task.refresh_from_db()
    with pytest.raises(PermissionDenied):
        log_time(actor=viewer, task=task, spent_on=timezone.localdate(), hours=Decimal("1"))
