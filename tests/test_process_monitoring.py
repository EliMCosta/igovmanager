from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.services import bpm, process_monitoring
from tests.test_bpm import approve, start
from tests.test_it_processes import make_process
from work import services as work

pytestmark = pytest.mark.django_db


@pytest.fixture
def context(unit, user_factory):
    role = AccessRole.objects.create(code="MONITOR_TEST", name="Monitoring test")
    role.capabilities.add(*Capability.objects.all())
    author, reviewer = user_factory(role=None), user_factory(role=None)
    for actor in (author, reviewer):
        RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    m.ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="OPERATION", defaults={"label": "Operation"}
    )
    m.ReferenceValue.objects.get_or_create(kind="INDICATOR_UNIT", code="HOURS", defaults={"label": "Hours"})
    process = make_process(unit, author)
    indicator = m.PerformanceIndicator.objects.create(
        code="PROC-TIME",
        name="Response time",
        description="Elapsed hours",
        unit=unit,
        process=process,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="HOURS"),
        direction="AT_MOST",
        target_value=Decimal("4"),
        warning_value=Decimal("6"),
        periodicity="MONTHLY",
        calculation_method="Case register",
    )
    return author, reviewer, process, indicator


def measure(context, *, age=0, value="8", approved=True):
    author, reviewer, _, indicator = context
    date = timezone.localdate() - timedelta(days=age)
    row = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=date,
        period_end=date,
        actual_value=Decimal(value),
        measured_by=author,
        legacy_unplanned=True,
        reviewer=reviewer,
        approved_by=reviewer if approved else None,
        approved_at=timezone.now() if approved else None,
    )
    if approved:
        row.state = "APPROVED"
        row.save()
    return row


def test_monitoring_only_approved_past_measurements_and_trend(context):
    author, _, process, _ = context
    measure(context, age=120, value="10")
    latest = measure(context, age=60, value="8")
    measure(context, age=1, value="1", approved=False)
    measure(context, age=-10, value="1")
    dashboard = process_monitoring.workspace(author, process)
    row = dashboard["monitoring_rows"][0]
    assert row["latest"] == latest
    assert len(row["history"]) == 2
    assert row["stale"] and row["deviation"]
    assert dashboard["deviation_count"] == dashboard["measurement_gap_count"] == 1
    assert row["trend"]  # Direction-aware trend is also tested numerically below.


@pytest.mark.parametrize(
    "direction,older,newer,expected",
    [
        ("AT_MOST", "10", "8", "Improving"),
        ("AT_LEAST", "3", "2", "Worsening"),
        ("EXACT", "1", "3", "Improving"),
        ("AT_MOST", "4", "4", "Unchanged"),
    ],
)
def test_monitoring_trend_respects_indicator_direction(context, direction, older, newer, expected):
    from django.utils.translation import override

    author, _, process, indicator = context
    indicator.direction = direction
    indicator.warning_value = None
    indicator.save()
    measure(context, age=30, value=older)
    measure(context, value=newer)
    with override("en"):
        assert process_monitoring.workspace(author, process)["monitoring_rows"][0]["trend"] == expected


def test_measurement_origin_is_bound_authorized_and_preserved(context, client):
    author, _, process, indicator = context
    origin = measure(context)
    client.force_login(author)
    url = reverse("management:bpm-start", args=[process.pk]) + f"?measurement={origin.pk}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"].fields["indicator"].disabled
    assert response.context["form"].initial["indicator"] == indicator.pk
    response = client.post(
        url,
        {
            "title": "Reduce delay",
            "problem": "Late responses",
            "expected_outcome": "Meet target",
            "due_date": process.next_review,
            "priority": "HIGH",
            "priority_reason": "Protect the service commitment",
            "target_value": "4",
            "indicator": "invalid",
        },
    )
    assert response.status_code == 302
    cycle = process.bpm_cycles.get()
    assert cycle.origin_measurement == origin
    assert Decimal(cycle.origin_snapshot["actual"]) == Decimal("8")
    assert cycle.indicator == indicator
    cycle.origin_snapshot = {}
    with pytest.raises(ValidationError):
        cycle.save()


def test_origin_wrong_process_or_inaccessible_is_rejected(context, client, user_factory, other_unit):
    author, reviewer, process, indicator = context
    origin = measure(context)
    other = make_process(process.unit, author, code="SECOND")
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            other,
            title="Wrong",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            origin_measurement=origin,
        )
    client.force_login(user_factory(unit=other_unit))
    assert (
        client.get(reverse("management:bpm-start", args=[process.pk]), {"measurement": origin.pk}).status_code
        == 404
    )
    client.force_login(author)
    draft = measure(context, age=1, approved=False)
    with pytest.raises(PermissionDenied):
        bpm.start(
            author,
            process,
            title="Draft",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            origin_measurement=draft,
        )
    assert (
        client.get(reverse("management:bpm-start", args=[process.pk]), {"measurement": draft.pk}).status_code
        == 404
    )


def test_readiness_work_blocks_adoption_and_preserves_approved_scope(context):
    author, reviewer, process, _ = context
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get())
    cycle.refresh_from_db()
    tasks = [
        bpm.refer(author, cycle, kind="task", reason=area, create=True, readiness_area=area)
        for area in ("PROCEDURE", "TRAINING")
    ]
    assert tasks[0].pk != tasks[1].pk
    assert (
        bpm.refer(author, cycle, kind="task", reason="TRAINING", create=True, readiness_area="TRAINING").pk
        == tasks[1].pk
    )
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    assert len(cycle.approval_snapshot["operational_readiness"]) == 2
    with pytest.raises(ValidationError):
        bpm.transition(author, cycle, "adopt", evidence="Not ready", version=cycle.version)
    with pytest.raises(ValidationError):
        bpm.refer(author, cycle, kind="task", key=tasks[0].key, reason="Changed", readiness_area="TECHNOLOGY")
    for row in tasks:
        task = work.transition_task(actor=author, task=row.task, target_status="IN_PROGRESS")
        work.transition_task(actor=author, task=task, target_status="DONE")
    cycle = bpm.transition(
        author, cycle, "adopt", evidence="Procedures delivered and staff trained", version=cycle.version
    )
    assert cycle.state == "MEASURE"


def test_priority_and_value_stream_validate_and_order(context):
    author, _, process, _ = context
    normal = start(author, process)
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            process,
            title="Urgent",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            priority="HIGH",
        )
    stream = m.ValueStream.objects.create(
        unit=process.unit,
        owner=author,
        title="Public value",
        beneficiaries="Citizens",
        expected_outcome="Faster service",
        description="Service flow",
    )
    with pytest.raises(ValidationError):
        bpm.start(
            author,
            process,
            title="Unlinked",
            problem="x",
            expected_outcome="y",
            due_date=process.next_review,
            value_stream=stream,
        )
    stream.processes.add(process)
    critical = bpm.start(
        author,
        process,
        title="Critical",
        problem="x",
        expected_outcome="y",
        due_date=process.next_review,
        value_stream=stream,
        priority="CRITICAL",
        priority_reason="Critical public service impact",
    )
    assert process_monitoring.workspace(author, process)["priorities"] == [critical, normal]
    assert "alignment" not in bpm.design_snapshot(normal)
    assert "operational_readiness" not in bpm.design_snapshot(normal)
    stream.processes.remove(process)
    critical.refresh_from_db()
    # Removing a planning association must not destroy or prevent closing cycle history.
    bpm.transition(author, critical, "cancel", evidence="Reprioritized", version=critical.version)


@pytest.mark.django_db(transaction=True)
def test_monitoring_browser(context, client, live_server):
    import json
    import os
    import subprocess
    from pathlib import Path

    if os.environ.get("GOVTIC_BPM_BROWSER") != "1":
        pytest.skip("Enable the process monitoring browser journey")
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
        ["node", "acceptance/process-monitoring.browser.cjs"],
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


def test_origin_permission_revocation_hides_copied_evidence(context, user_factory, client):
    author, _, process, _ = context
    origin = measure(context)
    cycle = bpm.start(
        author,
        process,
        title="Restricted observation",
        problem="Sensitive finding",
        expected_outcome="Outcome",
        due_date=process.next_review,
        origin_measurement=origin,
    )
    role = AccessRole.objects.create(code="PROCESS_ONLY", name="Process access")
    role.capabilities.add(*Capability.objects.filter(code__startswith="portfolio.processes."))
    viewer = user_factory(role=None)
    RoleAssignment.objects.create(user=viewer, role=role, unit=process.unit)
    assert not bpm.visible(viewer).filter(pk=cycle.pk).exists()
    with pytest.raises(PermissionDenied):
        bpm.transition(viewer, cycle, "cancel", evidence="Forbidden", version=cycle.version)
    client.force_login(viewer)
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert response.status_code == 200
    assert "Restricted observation" not in response.content.decode()
    assert "Sensitive finding" not in response.content.decode()


def test_value_stream_creation_context_and_priority_catalog(context, client):
    author, _, process, _ = context
    client.force_login(author)
    url = reverse("management:planning-value-create", args=["streams"]) + f"?process={process.pk}"
    response = client.get(url)
    assert response.context["form"].fields["processes"].disabled
    assert response.context["cancel_url"] == reverse("management:process-detail", args=[process.pk])
    response = client.post(
        url,
        {
            "title": "Accessible service",
            "description": "Flow",
            "expected_outcome": "Reduce waits",
            "beneficiaries": "Citizens",
            "owner": author.pk,
            "unit": process.unit_id,
        },
    )
    assert response.status_code == 302
    stream = m.ValueStream.objects.get(title="Accessible service")
    assert list(stream.processes.all()) == [process]
    bpm.start(
        author,
        process,
        title="Priority",
        problem="x",
        expected_outcome="y",
        due_date=process.next_review,
        priority="HIGH",
        priority_reason="Protect public service",
        value_stream=stream,
    )
    response = client.get(reverse("management:process-list"), {"focus": "priority", "lifecycle": ""})
    assert list(response.context["page"]) == [process]
