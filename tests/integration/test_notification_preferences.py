import pytest
from django.core import mail
from django.urls import reverse

from core.models import BackgroundJob, Notification, NotificationPreference, Role
from core.review import notify
from governance.jobs import send_notification_digests

pytestmark = pytest.mark.django_db


def test_categories_and_delivery_preferences(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="person@example.org")
    user.refresh_from_db()
    client.force_login(user)
    url = reverse("management:notification-settings")
    assert client.get(url).status_code == 200
    client.post(url, {"PLANNING": "DIGEST", "COMPLIANCE": "OFF", "WORK": "IMMEDIATE"})
    assert dict(NotificationPreference.objects.filter(user=user).values_list("category", "delivery")) == {
        "PLANNING": "DIGEST",
        "COMPLIANCE": "OFF",
    }

    planning = notify(user, key="planning-test:1", title="Plan", message="m", link="/manage/")
    compliance = notify(user, key="compliance-test:1", title="Audit", message="m", link="/manage/")
    work = notify(user, key="work:test:1", title="Task", message="m", link="/manage/")
    assert (planning.category, planning.email_state) == ("PLANNING", "DIGEST")
    assert (compliance.category, compliance.email_state) == ("COMPLIANCE", "SKIPPED")
    assert (work.category, work.email_state) == ("WORK", "PENDING")
    assert BackgroundJob.objects.filter(unique_key="email:work:test:1").exists()
    assert not BackgroundJob.objects.filter(unique_key="email:planning-test:1").exists()

    notify(user, key="planning-test:2", title="Plan 2", message="m", link="/manage/")
    mail.outbox.clear()
    assert send_notification_digests({}) == {"digests": 1}
    assert len(mail.outbox) == 1 and "Plan 2" in mail.outbox[0].body
    assert not Notification.objects.filter(email_state="DIGEST").exists()


def test_contract_renewals_are_contract_notifications_and_backfill_matches():
    import importlib

    from core.models import NOTIFICATION_CATEGORY_PREFIXES, notification_category

    assert notification_category("renewal:1:2026-01-01:90:2") == "CONTRACTS"
    migration = importlib.import_module("core.migrations.0009_notification_preferences")
    assert migration.CATEGORY_PREFIXES == tuple((p, str(c)) for p, c in NOTIFICATION_CATEGORY_PREFIXES)


def test_failed_digest_stays_queued_and_the_job_retries(user_factory, monkeypatch):
    from governance import jobs

    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="person@example.org")
    NotificationPreference.objects.create(user=user, category="PLANNING", delivery="DIGEST")
    item = notify(user, key="planning-test:9", title="Plan", message="m", link="/manage/")

    def broken(*args, **kwargs):
        raise OSError("SMTP down")

    monkeypatch.setattr(jobs, "send_mail", broken)
    with pytest.raises(RuntimeError):
        send_notification_digests({})
    item.refresh_from_db()
    assert (item.email_state, item.email_error) == ("DIGEST", "SMTP down")
    monkeypatch.undo()
    assert send_notification_digests({}) == {"digests": 1}


def test_drawer_lists_unread_before_newer_read_notifications(client, user_factory):
    from django.utils import timezone

    user = user_factory(role=Role.VIEWER)
    unread = notify(user, key="work:old", title="Old unread", message="m", link="")
    for index in range(10):
        notify(user, key=f"work:new:{index}", title=f"Read {index}", message="m", link="")
    Notification.objects.exclude(pk=unread.pk).update(read_at=timezone.now())
    client.force_login(user)
    response = client.get(reverse("management:notification-list") + "?_fragment=drawer")
    assert "Old unread" in response.content.decode()


def test_notification_list_filters_by_category(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    notify(user, key="work:filtered", title="Task assigned", message="m", link="")
    notify(user, key="contract:filtered", title="Contract expiring", message="m", link="")
    client.force_login(user)
    page = client.get(reverse("management:notification-list"), {"category": "CONTRACTS"}).context["page"]
    assert [item.title for item in page] == ["Contract expiring"]


def test_refused_digest_address_fails_without_retrying(user_factory, monkeypatch):
    from smtplib import SMTPRecipientsRefused

    from governance import jobs

    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="gone@example.org")
    NotificationPreference.objects.create(user=user, category="PLANNING", delivery="DIGEST")
    item = notify(user, key="planning-test:10", title="Plan", message="m", link="/manage/")

    def refused(*args, **kwargs):
        raise SMTPRecipientsRefused({"gone@example.org": (550, b"No such user")})

    monkeypatch.setattr(jobs, "send_mail", refused)
    assert send_notification_digests({}) == {"digests": 0}
    item.refresh_from_db()
    assert item.email_state == "FAILED"
