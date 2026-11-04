"""Usability plan M1–M7 (2026-10-31 report): guidance discovery, palette dead
end, empty-state hints, finance signalling, notification triage."""

import re

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, NotificationSeverity
from tests.support.frontend import Elements
from tests.support.project_workspace import project_setup as _fixture_project_setup
from work.project_services import create_baseline

project_setup = _fixture_project_setup


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_notification_read_all_can_scope_to_severity(client, user_factory):
    owner, other = user_factory(), user_factory()
    critical = Notification.objects.create(
        recipient=owner, title="Critical one", severity=NotificationSeverity.CRITICAL, dedup_key="c1"
    )
    info = Notification.objects.create(
        recipient=owner, title="Info one", severity=NotificationSeverity.INFO, dedup_key="i1"
    )
    foreign = Notification.objects.create(
        recipient=other, title="Other", severity=NotificationSeverity.CRITICAL, dedup_key="c2"
    )
    client.force_login(owner)
    endpoint = reverse("management:notification-read-all")
    assert client.post(endpoint, {"severity": "CRITICAL"}).status_code in (200, 302)
    critical.refresh_from_db()
    info.refresh_from_db()
    foreign.refresh_from_db()
    assert critical.read_at is not None
    assert info.read_at is None  # other severities stay unread
    assert foreign.read_at is None  # never another recipient's
    # An unknown severity falls back to marking everything (previous behaviour).
    assert client.post(endpoint, {"severity": "NOPE"}).status_code in (200, 302)
    info.refresh_from_db()
    assert info.read_at is not None


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_notification_drawer_offers_severity_triage(client, user_factory):
    owner = user_factory()
    Notification.objects.create(
        recipient=owner, title="Critical one", severity=NotificationSeverity.CRITICAL, dedup_key="d1"
    )
    client.force_login(owner)
    response = client.get(reverse("management:notification-list") + "?_fragment=drawer")
    html = response.content.decode()
    assert "data-notification-filter" in html
    assert 'data-filter-value="CRITICAL"' in html
    assert 'data-severity="CRITICAL"' in html
    assert "data-read-all-severity" in html


@pytest.mark.django_db
def test_action_filter_drawer_and_bulk_read_share_returned_warning_rules(client, user_factory):
    owner, other = user_factory(), user_factory()
    action = Notification.objects.create(
        recipient=owner, title="Action", severity="ACTION", dedup_key="action"
    )
    returned = Notification.objects.create(
        recipient=owner,
        title="Return",
        severity="WARNING",
        about="governance.governancerisk:1",
        dedup_key="returned",
    )
    plain = Notification.objects.create(
        recipient=owner, title="Warning", severity="WARNING", dedup_key="plain"
    )
    info = Notification.objects.create(recipient=owner, title="Info", dedup_key="info")
    already_read = Notification.objects.create(
        recipient=owner,
        title="Read return",
        severity="WARNING",
        about="governance.governancerisk:2",
        read_at=timezone.now(),
        dedup_key="read-return",
    )
    foreign = Notification.objects.create(
        recipient=other,
        title="Other return",
        severity="WARNING",
        about="governance.governancerisk:3",
        dedup_key="foreign-return",
    )
    client.force_login(owner)
    listing = reverse("management:notification-list")
    response = client.get(listing, {"severity": "ACTION"})
    assert {item.pk for item in response.context["page"]} == {action.pk, returned.pk}
    response = client.get(listing, {"_fragment": "drawer"})
    flagged = {item.pk for item in response.context["notifications"] if item.action_required}
    assert flagged == {action.pk, returned.pk}
    articles = [attrs for tag, attrs in Elements(response.text).elements if tag == "article"]
    assert sum("data-action-required" in attrs for attrs in articles) == 2
    original_read_at = already_read.read_at

    response = client.post(
        reverse("management:notification-read-all"), {"severity": "ACTION"}, HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 200
    for item in (action, returned, plain, info, already_read, foreign):
        item.refresh_from_db()
    assert action.read_at is not None and returned.read_at is not None
    assert plain.read_at is None and info.read_at is None and foreign.read_at is None
    assert already_read.read_at == original_read_at
    flagged = {item.pk for item in response.context["notifications"] if item.action_required}
    assert flagged == {action.pk}  # A read warning no longer asks for action.


@pytest.mark.django_db
@pytest.mark.parametrize("selected", [False, True])
def test_baseline_comparison_stays_open_after_selection(client, project_setup, selected):
    actor, project = project_setup
    baseline = create_baseline(actor=actor, project=project, title="Comparison", justification="Review")
    client.force_login(actor)
    response = client.get(
        reverse("management:project-workspace", args=[project.pk, "gantt"]),
        {"baseline": str(baseline.pk)} if selected else {},
    )
    assert response.status_code == 200
    match = re.search(r"(<details\b[^>]*>)\s*<summary>Comparison with baseline</summary>", response.text)
    assert match is not None
    assert ("open" in Elements(match[1]).elements[0][1]) is selected
    if selected:
        assert response.context["baseline"] == baseline


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_page_help_starts_closed_and_retains_a_real_guide_destination(client, user_factory):
    viewer = user_factory()
    client.force_login(viewer)
    response = client.get(reverse("management:task-list"))
    html = response.content.decode()
    dialog = next(
        attrs for tag, attrs in Elements(html).elements if tag == "dialog" and attrs.get("id") == "page-help"
    )
    assert "open" not in dialog
    opener = next(
        attrs for _, attrs in Elements(html).elements if attrs.get("data-dialog-open") == "page-help"
    )
    from urllib.parse import parse_qs, urlsplit

    destination = urlsplit(opener["href"])
    assert destination.path == reverse("management:help")
    assert destination.fragment == "work"
    assert parse_qs(destination.query)["scope_content"] == ["local"]
    assert opener["aria-haspopup"] == "dialog"
    assert "Receive, perform and follow work" in html.split('id="page-help"', 1)[1].split("</dialog>", 1)[0]
    assert 'class="journey-guide"' not in html.split('<main id="content"', 1)[1]


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_help_center_has_subject_filter(client, user_factory):
    viewer = user_factory()
    client.force_login(viewer)
    response = client.get(reverse("management:help"))
    html = response.content.decode()
    assert "data-help-filter" in html
    assert "data-help-empty" in html


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_command_palette_links_help_for_empty_results(client, user_factory):
    viewer = user_factory()
    client.force_login(viewer)
    response = client.get(reverse("management:task-list"))
    html = response.content.decode()
    assert 'data-help-url="' in html  # the palette offers Help when a search finds nothing
