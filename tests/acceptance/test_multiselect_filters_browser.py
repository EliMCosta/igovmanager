import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import UserIdentity
from tests.acceptance.runtime import browser_runtime
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import Task


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_multiselect_filters_in_all_browsers(project_setup, client, live_server):  # noqa: F811
    actor, project = project_setup
    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    today = timezone.localdate()
    for title, priority, offset in [
        ("High overdue", "HIGH", -1),
        ("Urgent overdue", "URGENT", -2),
        ("Normal overdue", "NORMAL", -1),
        ("Urgent future", "URGENT", 5),
    ]:
        task = task_for(actor, project, title, priority=priority)
        Task.objects.filter(pk=task.pk).update(
            start_date=today - timedelta(days=10), due_date=today + timedelta(days=offset)
        )
    client.force_login(actor)
    artifacts = Path("artifacts/tests/multiselect-filters").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "path": reverse("management:task-list") + "?tab=managed",
        "session": client.session.session_key,
        "artifacts": str(artifacts),
    }
    with browser_runtime("webkit", artifacts) as runtime:
        result = subprocess.run(
            ["node", "tests/acceptance/multiselect-filters.browser.cjs"],
            input=json.dumps(payload),
            env=os.environ | runtime,
            text=True,
            capture_output=True,
            timeout=240,
        )
    assert result.returncode == 0, result.stdout + result.stderr
