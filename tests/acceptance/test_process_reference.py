import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from governance import models as m
from governance.services.oversight import approve_measurement, submit_measurement
from tests.support.bpm import actors as _fixture_actors
from tests.support.planning_helpers import plan_execution

actors = _fixture_actors


@pytest.mark.locale("en")
@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_reference_adoption_and_monitoring_browser(actors, unit, client, live_server):
    author, reviewer = actors
    client.force_login(author)
    artifacts = Path("artifacts/tests/process-reference/browser").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "artifacts": str(artifacts),
        "owner": str(author.pk),
        "unit": str(unit.pk),
        "reference": reverse("management:process-reference-list"),
    }

    def browse(phase):
        result = subprocess.run(
            ["node", "tests/acceptance/process-reference.browser.cjs"],
            input=json.dumps({**payload, "phase": phase}),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    browse("adopt")
    process = m.ITProcess.objects.get(reference_key="measurement-approval")
    indicator = process.indicators.get(code="REF-QUEUE")
    assert not process.bpm_cycles.exists()
    plan_execution(indicator=indicator)
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        measured_by=author,
        period_start=timezone.localdate(),
        period_end=timezone.localdate(),
        actual_value="3",
        source_reference="Reference acceptance register",
    )
    submit_measurement(measurement, author, reviewer)
    measurement.refresh_from_db()
    approve_measurement(measurement, reviewer)
    payload["process"] = reverse("management:process-detail", args=[process.pk])
    browse("monitor")
    cycle = process.bpm_cycles.get()
    assert cycle.origin_measurement_id == measurement.pk
    assert cycle.revisions.get().xml == process.reference_snapshot["xml"]
    assert cycle.due_date > timezone.localdate() - timedelta(days=1)
