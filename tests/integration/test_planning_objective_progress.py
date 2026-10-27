import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import UserIdentity
from governance import models as m
from tests.support.planning import _strategic_content

pytestmark = pytest.mark.django_db


@pytest.fixture
def progress_case(planning_case, client):
    manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    objective = m.ICTStrategicObjectiveVersion.objects.get(plan_revision=revision)
    other, _ = _strategic_content(revision, manager, code="OBJ-NO-MEASUREMENT")
    commitment = objective.indicator_commitments.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    revision.refresh_from_db()
    today = timezone.localdate()
    period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=revision, period_start=today, period_end=today, due_date=today
    )
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=today,
        period_end=today,
        actual_value="99.45",
        measured_by=manager,
        legacy_unplanned=True,
        state="APPROVED",
        approved_by=manager,
        approved_at=timezone.now(),
    )
    assert objective.key_result_progress(period) == 50
    client.force_login(manager)
    url = reverse("management:planning-monitoring-update-create", args=[period.pk, "objective"])
    return manager, objective, other, period, measurement, url


def test_progress_reference_without_target_and_with_preselection(client, progress_case):
    _manager, objective, other, _period, _measurement, url = progress_case
    response = client.get(url)
    assert response.status_code == 200
    assert "Select an objective to see its calculated progress." in response.content.decode()
    assert f'"{objective.pk}": 50' in response.content.decode()
    assert f'"{other.pk}": null' in response.content.decode()
    assert response.context["form"]["progress_percent"].value() is None

    response = client.get(url, {"target": objective.pk})
    form = response.context["form"]
    assert form["progress_percent"].value() == 50
    assert "<span data-progress-value>50</span>%" in response.content.decode()
    assert "data-progress-delta>0</strong>" in response.content.decode()


def test_reported_progress_is_preserved_and_deviation_is_validated(client, progress_case):
    _manager, objective, _other, period, _measurement, url = progress_case
    payload = {
        "objective_version": str(objective.pk),
        "status": "ACTIVE",
        "progress_percent": 56,
        "narrative": "Delivered ahead of the indicator measurement.",
    }
    response = client.post(url, payload)
    assert response.status_code == 200
    assert "deviation_reason" in response.context["form"].errors
    assert response.context["form"]["progress_percent"].value() == "56"
    assert "data-progress-delta>6</strong>" in response.content.decode()
    assert not period.objective_updates.exists()
    payload["progress_percent"] = 55
    assert client.post(url, payload).status_code == 302
    update = period.objective_updates.get()
    assert (update.progress_percent, update.computed_progress_percent, update.deviation_reason) == (
        55,
        50,
        "",
    )


def test_unavailable_progress_allows_reporting_without_justification(client, progress_case):
    _manager, _objective, other, period, _measurement, url = progress_case
    response = client.get(url, {"target": other.pk})
    assert "data-progress-unavailable>" in response.content.decode()
    assert response.context["form"]["progress_percent"].value() is None
    assert (
        client.post(
            url,
            {
                "objective_version": str(other.pk),
                "status": "ACTIVE",
                "progress_percent": 80,
                "narrative": "Report.",
            },
        ).status_code
        == 302
    )
    assert period.objective_updates.get().computed_progress_percent is None


def test_edit_preview_uses_current_calculation_and_locked_objective(client, progress_case):
    manager, objective, other, period, measurement, _url = progress_case
    update = m.PlanningObjectiveUpdate.objects.create(
        period=period,
        objective_version=objective,
        updated_by=manager,
        status="ACTIVE",
        progress_percent=50,
        narrative="Initial report.",
    )
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(actual_value="99.63")
    url = reverse("management:planning-monitoring-update-edit", args=[period.pk, "objective", update.pk])
    response = client.get(url, {"target": other.pk})
    assert response.status_code == 200
    assert response.context["form"]["progress_percent"].value() == 50
    assert "<span data-progress-value>70</span>%" in response.content.decode()
    assert "data-progress-delta>20</strong>" in response.content.decode()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_objective_progress(progress_case, client, live_server):
    manager, objective, other, period, _measurement, url = progress_case
    UserIdentity.objects.filter(user=manager).update(preferred_language="pt-br")
    artifacts = Path("artifacts/tests/objective-progress").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "url": url,
        "session": client.session.session_key,
        "objective": str(objective.pk),
        "other": str(other.pk),
        "artifacts": str(artifacts),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/planning-objective-progress.browser.cjs"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    update = period.objective_updates.get(objective_version=objective)
    assert (update.progress_percent, update.computed_progress_percent) == (70, 50)
    assert update.deviation_reason == "Delivery preceded the measurement."
