import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process

actors = _fixture_actors
process = _fixture_process


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_process_steps_browser(actors, process, client, live_server):
    from core.models import UserIdentity
    from governance import models as m
    from governance.services import bpm, bpm_steps

    owner, _author = actors
    UserIdentity.objects.filter(user__in=actors).update(preferred_language="en")
    client.force_login(owner)
    artifacts = Path("/tmp/govtic-process-steps-browser")
    artifacts.mkdir(exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "artifacts": str(artifacts),
        "create": reverse("management:process-create"),
        "category": str(process.category_id),
        "unit": str(process.unit_id),
        "owner": owner.pk,
        "review": (timezone.localdate() + timedelta(days=90)).isoformat(),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/process-steps.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    created = m.ITProcess.objects.get(code="LOAN")
    revision = bpm.latest_baseline(created)
    assert revision.state == "APPROVED" and revision.deployment.is_live
    steps = {step["name"]: step for step in bpm_steps.steps_from_xml(revision.xml)[0]}
    receive = steps["Receive request"]["code"]
    assert steps["Check stock"]["predecessors"] == [receive] == steps["Reserve item"]["predecessors"]
    assert (steps["Receive request"]["duration"], steps["Reserve item"]["due_in"]) == (1, "P3D")
    assert created.lifecycle == m.Lifecycle.ACTIVE
