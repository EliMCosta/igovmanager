"""Localized multipart (HTML + plain-text) rendering for transactional notification e-mails."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from urllib.parse import urljoin

from django.conf import settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, ngettext

from core.email_transport import TransactionalEmail
from core.forms import person_label
from core.localization import organization_locale, organization_settings, user_language
from core.models import EmailServiceConfiguration, Notification, NotificationSeverity

SEVERITY_COLORS: dict[str, tuple[str, str]] = {
    NotificationSeverity.CRITICAL: ("#b91c1c", "#fef2f2"),
    NotificationSeverity.WARNING: ("#b45309", "#fffbeb"),
    NotificationSeverity.ACTION: ("#1d4ed8", "#eff6ff"),
    NotificationSeverity.INFO: ("#334155", "#f1f5f9"),
}


def _absolute_url(path: str) -> str:
    if not path:
        return ""
    return urljoin(settings.GOVTIC_PUBLIC_URL, path)


def _organization_name() -> str:
    return organization_settings().organization_name or "iGovManager"


def _recipient_name(user) -> str:
    full_name = user.get_full_name().strip() if hasattr(user, "get_full_name") else ""
    return full_name or getattr(user, "username", "")


def render_notification_email(notification: Notification) -> TransactionalEmail:
    """Render an immediate single-event notification as plain text and responsive HTML."""
    recipient = notification.recipient
    org_name = _organization_name()
    link = _absolute_url(notification.link)
    notifications_url = _absolute_url(reverse("management:notification-list"))
    preferences_url = _absolute_url(reverse("management:notification-settings"))
    fg, bg = SEVERITY_COLORS.get(notification.severity, SEVERITY_COLORS[NotificationSeverity.INFO])

    with organization_locale(language=user_language(recipient)):
        title = notification.display_title
        message = notification.display_message
        subject = gettext("[%(organization_name)s] %(title)s") % {
            "organization_name": org_name,
            "title": title,
        }
        event_label = (
            str(notification.get_event_type_display())
            if notification.event_type
            else str(notification.get_category_display())
        )
        context = {
            "organization_name": org_name,
            "recipient_name": _recipient_name(recipient),
            "title": title,
            "message": message,
            "link": link,
            "severity": notification.severity,
            "severity_label": str(notification.get_severity_display()),
            "severity_fg": fg,
            "severity_bg": bg,
            "category_label": str(notification.get_category_display()),
            "event_label": event_label,
            "notifications_url": notifications_url,
            "preferences_url": preferences_url,
            "footer_reason": gettext("You received this message because of your role in %(organization_name)s.")
            % {"organization_name": org_name},
        }
        text_body = render_to_string("emails/notification.txt", context).strip()
        html_body = render_to_string("emails/notification.html", context)

    return TransactionalEmail(
        to_email=recipient.email,
        to_name=_recipient_name(recipient),
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        idempotency_key=f"notification:{notification.pk}",
        metadata={
            "kind": "notification",
            "notification_id": str(notification.pk),
            "category": notification.category,
            "event_type": notification.event_type,
            "severity": notification.severity,
        },
    )


def render_digest_email(recipient, items: list[Notification]) -> TransactionalEmail:
    """Render a daily digest grouping notifications by domain category."""
    org_name = _organization_name()
    notifications_url = _absolute_url(reverse("management:notification-list"))
    preferences_url = _absolute_url(reverse("management:notification-settings"))

    with organization_locale(language=user_language(recipient)):
        subject = ngettext(
            "[%(organization_name)s] %(count)s notification today",
            "[%(organization_name)s] %(count)s notifications today",
            len(items),
        ) % {
            "organization_name": org_name,
            "count": len(items),
        }
        grouped: OrderedDict[str, list[dict[str, str]]] = OrderedDict()
        flat_items: list[dict[str, str]] = []
        for item in items:
            category_label = str(item.get_category_display())
            fg, bg = SEVERITY_COLORS.get(item.severity, SEVERITY_COLORS[NotificationSeverity.INFO])
            entry = {
                "title": item.display_title,
                "message": item.display_message,
                "link": _absolute_url(item.link),
                "severity_label": str(item.get_severity_display()),
                "severity_fg": fg,
                "severity_bg": bg,
                "event_label": str(item.get_event_type_display()) if item.event_type else category_label,
            }
            grouped.setdefault(category_label, []).append(entry)
            flat_items.append(entry)

        context = {
            "organization_name": org_name,
            "recipient_name": _recipient_name(recipient),
            "heading": ngettext(
                "You have %(count)s notification today",
                "You have %(count)s notifications today",
                len(items),
            )
            % {"count": len(items)},
            "count": len(items),
            "groups": list(grouped.items()),
            "items": flat_items,
            "notifications_url": notifications_url,
            "preferences_url": preferences_url,
            "footer_reason": gettext("You receive this digest because of your notification settings."),
        }
        text_body = render_to_string("emails/digest.txt", context).strip()
        html_body = render_to_string("emails/digest.html", context)

    batch = hashlib.sha256(",".join(str(item.pk) for item in items).encode()).hexdigest()
    today = items[-1].created_at.date().isoformat()
    return TransactionalEmail(
        to_email=recipient.email,
        to_name=_recipient_name(recipient),
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        idempotency_key=f"digest:{recipient.pk}:{batch}",
        metadata={
            "kind": "digest",
            "count": len(items),
            "date": today,
        },
    )


def render_test_email(
    config: EmailServiceConfiguration, *, recipient_email: str, actor
) -> TransactionalEmail:
    """Render an administrator test e-mail verifying transactional delivery."""
    org_name = _organization_name()
    settings_url = _absolute_url(reverse("management:email-settings"))
    notifications_url = _absolute_url(reverse("management:notification-list"))
    preferences_url = _absolute_url(reverse("management:notification-settings"))

    with organization_locale(language=user_language(actor)):
        subject = gettext("[%(organization_name)s] Test e-mail") % {"organization_name": org_name}
        context = {
            "organization_name": org_name,
            "title": gettext("Transactional e-mail test succeeded"),
            "transport_label": config.summary_label,
            "from_email": config.effective_from_email,
            "actor_label": person_label(actor) if actor else "",
            "sent_at": timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M %Z"),
            "settings_url": settings_url,
            "notifications_url": notifications_url,
            "preferences_url": preferences_url,
            "footer_reason": gettext(
                "This test message was sent from the e-mail service settings of %(organization_name)s."
            )
            % {"organization_name": org_name},
        }
        text_body = render_to_string("emails/test_email.txt", context).strip()
        html_body = render_to_string("emails/test_email.html", context)

    return TransactionalEmail(
        to_email=recipient_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        metadata={"kind": "test", "transport": config.transport},
    )
