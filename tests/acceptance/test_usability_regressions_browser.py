"""Real browser regressions for search, notification triage and schedule comparison."""

import json
import subprocess

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from tests.support.project_workspace import project_setup as _fixture_project_setup
from work.project_services import create_baseline

project_setup = _fixture_project_setup


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_usability_regressions_in_browser(
    client, project_setup, user_factory, live_server, settings, tmp_path, engine
):
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    actor, project = project_setup
    baseline = create_baseline(actor=actor, project=project, title="Comparison", justification="Review")
    items = {}
    for key, severity, about, read_at in (
        ("critical_one", "CRITICAL", "", None),
        ("critical_two", "CRITICAL", "", None),
        ("info", "INFO", "", None),
        ("action", "ACTION", "", None),
        ("returned", "WARNING", f"work.project:{project.pk}", None),
        ("warning", "WARNING", "", None),
        ("read_return", "WARNING", f"work.project:{project.pk}", timezone.now()),
    ):
        items[key] = Notification.objects.create(
            recipient=actor, title=key, severity=severity, about=about, read_at=read_at, dedup_key=key
        )
    foreign = Notification.objects.create(
        recipient=user_factory(), title="Other recipient", severity="CRITICAL", dedup_key="foreign"
    )
    client.force_login(actor)
    result = subprocess.run(
        ["node", "tests/acceptance/usability-regressions.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "session": client.session.session_key,
                "engine": engine,
                "tasks": reverse("management:task-list"),
                "search": reverse("management:global-search"),
                "project": reverse("management:project-detail", args=[project.pk]),
                "projectTitle": project.title,
                "gantt": reverse("management:project-workspace", args=[project.pk, "gantt"]),
                "baseline": str(baseline.pk),
                "readAll": reverse("management:notification-read-all"),
                "readOne": {
                    key: reverse("management:notification-read", args=[item.pk])
                    for key, item in items.items()
                },
                "artifacts": str(tmp_path),
            }
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for key, item in items.items():
        item.refresh_from_db()
        assert (item.read_at is not None) is (key not in {"info", "warning"}), key
    foreign.refresh_from_db()
    assert foreign.read_at is None
