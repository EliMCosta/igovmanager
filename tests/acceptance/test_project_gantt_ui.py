"""Rendered schedule controls against a disposable database and the real Django views."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from django.test import Client

from core.models import UserIdentity
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work.models import ProjectMember

project_setup = _fixture_project_setup


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_project_gantt_ui(project_setup, client, live_server, settings, engine, user_factory):
    settings.SECURE_SSL_REDIRECT = False
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    actor, project = project_setup
    for index in range(22):
        task_for(actor, project, f"Validate project delivery and integration {index + 1}")
    client.force_login(actor)
    manager_session = client.session.session_key
    reader = user_factory()
    UserIdentity.objects.filter(user=reader).update(preferred_language="pt-br")
    ProjectMember.objects.create(project=project, user=reader, added_by=actor)
    reader_client = Client()
    reader_client.force_login(reader)
    artifacts = Path("artifacts/tests/project-gantt-ui").resolve() / engine
    artifacts.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["node", "tests/acceptance/project-gantt-ui.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "session": manager_session,
                "reader_session": reader_client.session.session_key,
                "project": str(project.pk),
                "engine": engine,
                "baseline": bool(os.environ.get("GANTT_UI_BASELINE")),
                "artifacts": str(artifacts),
            }
        ),
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
