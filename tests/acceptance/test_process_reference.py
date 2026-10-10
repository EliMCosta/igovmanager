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
def test_workflow_links_and_monitoring_browser(actors, unit, client, live_server):
    from core.models import AccessRole, Capability, RoleAssignment
    from work.flow_models import FlowTemplate, FlowTemplateStep

    author, reviewer = actors
    role = AccessRole.objects.create(code="FLOW_DOC_BROWSER", name="Read flow documentation")
    role.capabilities.add(Capability.objects.get(code="settings.flows.read"))
    RoleAssignment.objects.create(user=author, role=role)
    template = FlowTemplate.objects.create(flow_type="contract-renewal", name="Renewal <review> & evidence")
    first = FlowTemplateStep.objects.create(
        template=template,
        code="start",
        position=1,
        title='Collect <documents> & "evidence"',
        description="Gather the current terms.",
        assignee=author,
        duration_days=2,
    )
    second = FlowTemplateStep.objects.create(
        template=template,
        code="assess",
        position=2,
        title="Assess the need",
        description="Record an independent assessment.",
        assignee=reviewer,
        duration_days=3,
    )
    final = FlowTemplateStep.objects.create(
        template=template,
        code="end",
        position=3,
        title="Record the decision",
        description="Use both completed inputs.",
        assignee=reviewer,
        duration_days=1,
    )
    final.predecessors.add(first, second)
    follow_up = FlowTemplateStep.objects.create(
        template=template,
        code="follow",
        position=4,
        title="Follow up on the collected evidence",
        assignee=author,
        duration_days=1,
    )
    follow_up.predecessors.add(first)
    client.force_login(author)
    artifacts = Path("artifacts/tests/process-reference/browser").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "artifacts": str(artifacts),
        "owner": str(author.pk),
        "unit": str(unit.pk),
        "list": reverse("management:process-list"),
        "reference": reverse("management:process-reference-list"),
        "create": reverse("management:process-create"),
        "indicators": reverse("management:indicator-list"),
        "template": reverse("management:flow-template-detail", args=[template.pk]),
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

    browse("link")
    process = m.ITProcess.objects.get(code="ORG-MEASURES")
    indicator = process.indicators.get(code="REF-QUEUE")
    assert not process.bpm_cycles.exists()
    assert process.workflow_keys == ["measurement-approval"]
    assert process.reference_snapshot == {}
    assert m.ITProcess.objects.count() == 1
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
    assert cycle.revisions.get().xml
    assert process.reference_snapshot == {}
    assert cycle.due_date > timezone.localdate() - timedelta(days=1)
