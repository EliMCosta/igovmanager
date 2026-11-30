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


def test_contract_renewals_are_contract_notifications():
    from core.models import notification_category

    assert notification_category("renewal:1:2026-01-01:90:2") == "CONTRACTS"


def test_failed_digest_stays_queued_and_the_job_retries(user_factory, monkeypatch):
    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="person@example.org")
    NotificationPreference.objects.create(user=user, category="PLANNING", delivery="DIGEST")
    item = notify(user, key="planning-test:9", title="Plan", message="m", link="/manage/")

    def broken(*args, **kwargs):
        raise OSError("SMTP down")

    monkeypatch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", broken)
    with pytest.raises(RuntimeError):
        send_notification_digests({})
    item.refresh_from_db()
    assert (item.email_state, item.email_error) == ("DIGEST", "SMTP down")
    monkeypatch.undo()
    assert send_notification_digests({}) == {"digests": 1}


def test_digest_delivery_is_recorded_before_the_next_recipient(user_factory, monkeypatch):
    from core.email_transport import DeliveryResult

    items = []
    for index in range(2):
        user = user_factory(role=Role.VIEWER)
        type(user).objects.filter(pk=user.pk).update(email=f"person-{index}@example.org")
        NotificationPreference.objects.create(user=user, category="PLANNING", delivery="DIGEST")
        items.append(notify(user, key=f"planning-test:{index}", title="Plan", message="m", link="/manage/"))

    def deliver(*args, **kwargs):
        item = next(pending)
        item.refresh_from_db()
        assert item.email_state == "DIGEST"
        if item is items[1]:
            items[0].refresh_from_db()
            assert items[0].email_state == "SENT"
        return DeliveryResult(sent=1)

    pending = iter(items)
    monkeypatch.setattr("governance.jobs.deliver_email", deliver)
    assert send_notification_digests({}) == {"digests": 2}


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

    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="gone@example.org")
    NotificationPreference.objects.create(user=user, category="PLANNING", delivery="DIGEST")
    item = notify(user, key="planning-test:10", title="Plan", message="m", link="/manage/")

    def refused(*args, **kwargs):
        raise SMTPRecipientsRefused({"gone@example.org": (550, b"No such user")})

    monkeypatch.setattr("django.core.mail.backends.locmem.EmailBackend.send_messages", refused)
    assert send_notification_digests({}) == {"digests": 0}
    item.refresh_from_db()
    assert item.email_state == "FAILED"


def test_event_level_overrides_take_precedence_over_category_default(client, user_factory):
    from core.models import (
        EmailDelivery,
        EmailState,
        NotificationEventPreference,
        NotificationEventType,
        NotificationUserSettings,
    )

    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="person@example.org")
    user.refresh_from_db()
    client.force_login(user)

    url = reverse("management:notification-settings")
    # Mute the WORK area by default, but keep new tasks immediate and due-soon as daily digest.
    response = client.post(
        url,
        {
            "task_due_soon_days": "5",
            "WORK": EmailDelivery.OFF,
            f"event:{NotificationEventType.WORK_TASK_ASSIGNED}": EmailDelivery.IMMEDIATE,
            f"event:{NotificationEventType.WORK_TASK_DUE_SOON}": EmailDelivery.DIGEST,
            f"event:{NotificationEventType.DISCUSSION_MENTION}": EmailDelivery.IMMEDIATE,
        },
    )
    assert response.status_code == 302
    assert NotificationUserSettings.objects.get(user=user).task_due_soon_days == 5
    assert dict(
        NotificationEventPreference.objects.filter(user=user).values_list("event_type", "delivery")
    ) == {
        NotificationEventType.WORK_TASK_ASSIGNED: EmailDelivery.IMMEDIATE,
        NotificationEventType.WORK_TASK_DUE_SOON: EmailDelivery.DIGEST,
        NotificationEventType.DISCUSSION_MENTION: EmailDelivery.IMMEDIATE,
    }

    assigned = notify(
        user,
        key="work:task:t1:assigned:2026-11-24T10:00:00",
        title="New task",
        message="Work item",
        link="/manage/tasks/1/",
    )
    due_soon = notify(
        user,
        key="work:due_date:t1:2026-11-29:D-5:1",
        title="Task due in 5 days",
        message="Work item",
        link="/manage/tasks/1/",
    )
    status_change = notify(
        user,
        key="work:task:t1:blocked:2026-11-24T10:00:00:1",
        title="Task blocked",
        message="Work item",
        link="/manage/tasks/1/",
    )
    risk_mention = notify(
        user,
        key="risk:r1:comment:c1:mention:1",
        title="Mentioned",
        message="@person check this",
        link="/manage/governance/risks/1/",
    )

    assert (assigned.event_type, assigned.email_state) == (
        NotificationEventType.WORK_TASK_ASSIGNED,
        EmailState.PENDING,
    )
    assert (due_soon.event_type, due_soon.email_state) == (
        NotificationEventType.WORK_TASK_DUE_SOON,
        EmailState.DIGEST,
    )
    assert (status_change.event_type, status_change.email_state) == (
        NotificationEventType.WORK_TASK_STATUS,
        EmailState.SKIPPED,
    )
    assert (risk_mention.event_type, risk_mention.email_state) == (
        NotificationEventType.DISCUSSION_MENTION,
        EmailState.PENDING,
    )

    # Resetting an event override to blank ("Follow area default") deletes the override row.
    client.post(
        url,
        {
            "WORK": EmailDelivery.OFF,
            f"event:{NotificationEventType.WORK_TASK_ASSIGNED}": "",
        },
    )
    assert not NotificationEventPreference.objects.filter(
        user=user, event_type=NotificationEventType.WORK_TASK_ASSIGNED
    ).exists()

    # Invalid lead days returns HTTP 400 with validation error.
    bad = client.post(url, {"task_due_soon_days": "99"})
    assert bad.status_code == 400


def test_per_user_task_due_soon_lead_time_in_deadline_alerts(unit, user_factory):
    from datetime import date, timedelta

    from core.models import NotificationEventType, NotificationUserSettings
    from work.services import create_task, emit_deadline_alerts

    manager = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    alice = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    bob = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    NotificationUserSettings.objects.create(user=alice, task_due_soon_days=5)
    # bob uses default (3 days)

    today = date(2026, 11, 24)
    task_in_5 = create_task(
        actor=manager,
        unit=unit,
        title="Alice 5-day task",
        assignee=alice,
        due_date=today + timedelta(days=5),
    )
    task_in_3_alice = create_task(
        actor=manager,
        unit=unit,
        title="Alice 3-day task",
        assignee=alice,
        due_date=today + timedelta(days=3),
    )
    task_in_3_bob = create_task(
        actor=manager,
        unit=unit,
        title="Bob 3-day task",
        assignee=bob,
        due_date=today + timedelta(days=3),
    )

    result = emit_deadline_alerts(today=today)
    assert result == {"sent": 2}
    # Second run on the same day is deduplicated.
    assert emit_deadline_alerts(today=today) == {"sent": 0}

    alice_notice = Notification.objects.get(
        recipient=alice,
        dedup_key=f"work:due_date:{task_in_5.pk}:{(today + timedelta(days=5)).isoformat()}:D-5:{alice.pk}",
    )
    assert alice_notice.event_type == NotificationEventType.WORK_TASK_DUE_SOON
    assert "5 days" in alice_notice.display_title
    # Alice did NOT get a D-3 alert because she configured D-5.
    assert (
        not Notification.objects.filter(recipient=alice, dedup_key__contains=str(task_in_3_alice.pk))
        .exclude(dedup_key__contains=":assigned:")
        .exists()
    )

    bob_notice = Notification.objects.get(
        recipient=bob,
        dedup_key=f"work:due_date:{task_in_3_bob.pk}:{(today + timedelta(days=3)).isoformat()}:D-3:{bob.pk}",
    )
    assert bob_notice.event_type == NotificationEventType.WORK_TASK_DUE_SOON
    assert bob_notice.display_title == "Task time in three days"


def test_notification_preferences_rest_api_and_event_type_filter(client, user_factory):
    from core.models import NotificationEventType

    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="api-user@example.org")
    client.force_login(user)

    res = client.get("/api/v1/notifications/preferences/")
    assert res.status_code == 200
    body = res.json()
    assert body["task_due_soon_days"] == 3
    assert body["email_service_enabled"] is True
    assert len(body["categories"]) == 6
    assert len(body["events"]) == len(NotificationEventType.values)

    updated = client.patch(
        "/api/v1/notifications/preferences/",
        {
            "task_due_soon_days": 7,
            "categories": {"WORK": "DIGEST"},
            "events": {"WORK_TASK_ASSIGNED": "IMMEDIATE", "WORK_TASK_STATUS": "OFF"},
        },
        content_type="application/json",
    )
    assert updated.status_code == 200
    data = updated.json()
    assert data["task_due_soon_days"] == 7
    events_by_code = {item["event_type"]: item for item in data["events"]}
    assert events_by_code["WORK_TASK_ASSIGNED"]["delivery"] == "IMMEDIATE"
    assert events_by_code["WORK_TASK_ASSIGNED"]["effective_delivery"] == "IMMEDIATE"
    assert events_by_code["WORK_TASK_DUE_SOON"]["delivery"] == "INHERIT"
    assert events_by_code["WORK_TASK_DUE_SOON"]["effective_delivery"] == "DIGEST"
    assert events_by_code["WORK_TASK_STATUS"]["delivery"] == "OFF"

    notify(user, key="work:task:x:assigned:1", title="Assigned item", message="m", link="")
    notify(user, key="work:task:x:blocked:1:1", title="Blocked item", message="m", link="")
    filtered = client.get(f"/api/v1/notifications/?event_type={NotificationEventType.WORK_TASK_ASSIGNED}")
    assert filtered.status_code == 200
    items = filtered.json()["results"]
    assert [item["title"] for item in items] == ["Assigned item"]
    assert items[0]["event_type"] == NotificationEventType.WORK_TASK_ASSIGNED


def test_shared_discussion_defaults_match_actual_notification_delivery(client, user_factory):
    user = user_factory()
    client.force_login(user)
    url = "/api/v1/notifications/preferences/"
    saved = client.patch(
        url, {"categories": {"WORK": "OFF", "CONTRACTS": "DIGEST"}}, content_type="application/json"
    )
    event = next(row for row in saved.json()["events"] if row["event_type"] == "DISCUSSION_COMMENT")
    assert event["category"] is None and event["effective_delivery"] is None
    assert event["effective_delivery_by_category"]["WORK"] == "OFF"
    assert event["effective_delivery_by_category"]["CONTRACTS"] == "DIGEST"
    for prefix, state in (("work:task", "SKIPPED"), ("contract", "DIGEST")):
        notice = notify(
            user, key=f"{prefix}:ab:comment:cd:follower:ef", title="Comment", message="m", link=""
        )
        assert notice.email_state == state
    notice = notify(user, key="version-approval:123", title="Review", message="m", link="")
    assert (notice.category, notice.email_state) == ("WORK", "SKIPPED")
    page = client.get(reverse("management:notification-settings"))
    discussions = next(group for group in page.context["groups"] if group["category"] is None)
    assert "digest" in discussions["events"][0]["default_label"].lower()
    assert "in-app" in discussions["events"][0]["default_label"]


@pytest.mark.parametrize("invalid", [{"task_due_soon_days": "99"}, {"event:WORK_TASK_STATUS": "INVALID"}])
def test_rejected_preferences_do_not_apply_other_changes(client, user_factory, invalid):
    from core.models import NotificationEventPreference, NotificationUserSettings

    user = user_factory()
    client.force_login(user)
    res = client.post(
        reverse("management:notification-settings"),
        {
            "task_due_soon_days": "7",
            "WORK": "OFF",
            "event:WORK_TASK_ASSIGNED": "DIGEST",
            **invalid,
        },
    )
    assert res.status_code == 400
    assert not NotificationUserSettings.objects.filter(user=user).exists()
    assert not NotificationPreference.objects.filter(user=user).exists()
    assert not NotificationEventPreference.objects.filter(user=user).exists()
