import pytest
from django.core import mail
from django.urls import reverse

from core.models import BackgroundJob, Notification, NotificationPreference, Role
from governance.jobs import send_notification_digests
from governance.services.review_support import notify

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
