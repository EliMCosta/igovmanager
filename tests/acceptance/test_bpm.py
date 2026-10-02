import json

import pytest
from django.urls import reverse

from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve as approve
from tests.support.bpm import designed as designed
from tests.support.bpm import process as _fixture_process
from tests.support.bpm import start as start

actors = _fixture_actors


process = _fixture_process


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_bpm_browser(actors, process, client, live_server):
    import subprocess
    from pathlib import Path

    from core.models import UserIdentity

    actor = actors[0]
    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    cycle = start(actor, process)
    revision = cycle.revisions.get()
    # The delivery task needs an authorized plan action before it can start (work/execution.py).
    from governance.services import bpm
    from tests.support.planning_helpers import plan_execution

    delivery = bpm.refer(actor, cycle, kind="task", reason="Implement the approved procedure", create=True)
    plan_execution(task=delivery.task)
    client.force_login(actor)
    from django.test import Client

    reviewer_client = Client()
    UserIdentity.objects.filter(user=actors[1]).update(preferred_language="en")
    reviewer_client.force_login(actors[1])
    artifacts = Path("/tmp/govtic-bpm-browser")
    artifacts.mkdir(exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "reviewerSession": reviewer_client.session.session_key,
        "artifacts": str(artifacts),
        "model": reverse("management:bpm-model", args=[revision.pk]),
        "cycle": reverse("management:bpm-cycle", args=[cycle.pk]),
        "edit": reverse("management:bpm-edit", args=[cycle.pk]),
        "workspace": reverse("management:bpm-workspace", args=[process.pk]),
        "referral": reverse("management:bpm-referral", args=[cycle.pk, "change"]),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/bpm.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    revision.refresh_from_db()
    assert "Latest accepted draft edit" in revision.xml
    delivery.task.refresh_from_db()
    assert delivery.task.status == "DONE"
