import pytest
from django.urls import reverse

from governance import models as m
from tests.support.bpm import approve as approve
from tests.support.bpm import start as start
from tests.support.it_processes import make_process as make_process
from tests.support.process_monitoring import context as _fixture_context
from tests.support.process_monitoring import measure as measure

context = _fixture_context

pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_monitoring_browser(context, client, live_server):
    import json
    import subprocess
    from pathlib import Path

    from core.models import UserIdentity

    author, _, process, _ = context
    UserIdentity.objects.filter(user=author).update(preferred_language="en")
    measure(context, age=90, value="10")
    origin = measure(context, age=60, value="8")
    stream = m.ValueStream.objects.create(
        unit=process.unit,
        owner=author,
        title="Citizen service",
        beneficiaries="Citizens",
        expected_outcome="Faster service",
        description="Service flow",
    )
    stream.processes.add(process)
    client.force_login(author)
    artifacts = Path("/tmp/govtic-process-monitoring")
    artifacts.mkdir(exist_ok=True)
    payload = {
        "base": live_server.url,
        "process": reverse("management:process-detail", args=[process.pk]),
        "session": client.session.session_key,
        "stream": stream.title,
        "artifacts": str(artifacts),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/process-monitoring.browser.cjs"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cycle = process.bpm_cycles.get()
    assert cycle.origin_measurement == origin
    assert cycle.priority == "HIGH"
    assert cycle.deliveries.get().readiness_area == "TRAINING"
