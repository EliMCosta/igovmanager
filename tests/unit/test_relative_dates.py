from datetime import timedelta

import pytest
from django.utils import timezone

from governance.templatetags.igovmanager import ago, day_heading, due_hint


@pytest.mark.locale("en")
def test_due_hint_names_overdue_and_the_coming_week_only():
    today = timezone.localdate()
    assert due_hint(today - timedelta(days=5)) == '<span class="due-hint is-overdue">5 days overdue</span>'
    assert due_hint(today - timedelta(days=1)) == '<span class="due-hint is-overdue">1 day overdue</span>'
    assert due_hint(today) == '<span class="due-hint is-soon">Due today</span>'
    assert due_hint(today + timedelta(days=1)) == '<span class="due-hint is-soon">Due tomorrow</span>'
    assert due_hint(today + timedelta(days=7)) == '<span class="due-hint is-upcoming">Due in 7 days</span>'
    assert due_hint(today + timedelta(days=8)) == ""
    assert due_hint(None) == ""


@pytest.mark.locale("en")
def test_notification_times_read_relative_within_a_day():
    now = timezone.now()
    assert ago(now - timedelta(seconds=20)) == "Just now"
    assert ago(now - timedelta(minutes=5)).replace("\xa0", " ") == "5 minutes ago"
    assert ago(now - timedelta(days=3)) != ago(now - timedelta(days=3), "time")
    assert day_heading(now) == "Today"
    assert day_heading(now - timedelta(days=1)) == "Yesterday"
    assert day_heading("not a moment") == ""
