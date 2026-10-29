"""Real recalculation/review/application against an explicitly disposable PostgreSQL."""

import json
import os
import subprocess
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from core.models import UserIdentity
from tests.acceptance.runtime import browser_runtime
from tests.support.planning_helpers import save_reviewed_dependency
from tests.support.project_workspace import make_project_setup, task_for
from work.gantt_services import editor_data
from work.models import ProjectActivity
from work.project_services import WorkCalendar
from work.services import transition_task, update_task


@pytest.fixture
def recalculation_project(user_factory, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.PRIVATE_MEDIA_ROOT = tmp_path / "private-media"
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    return make_project_setup(user_factory)


@pytest.mark.browser
@pytest.mark.postgres
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_recalculation_reviews_and_applies_real_indirect_impacts(
    recalculation_project, client, live_server, engine
):
    actor, project = recalculation_project
    UserIdentity.objects.filter(user=actor).update(preferred_language="pt-br")
    calendar = WorkCalendar(project)
    today = calendar.next_working(timezone.localdate())
    start = calendar.add(today, -6)
    delivery = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
    package = task_for(
        actor,
        project,
        "Pacote de integração",
        structure_type="PACKAGE",
        parent=delivery,
        acceptance_criteria="Integração validada",
    )
    first = task_for(
        actor,
        project,
        "Recalcular preparação",
        parent=package,
        scheduling_mode="AUTO",
        working_duration=5,
        earliest_start=start,
        start_date=start,
        due_date=calendar.add(start, 4),
    )
    successor_start = calendar.next_working(first.due_date + timedelta(days=1))
    successor = task_for(
        actor,
        project,
        "Validar integração dependente",
        parent=package,
        scheduling_mode="AUTO",
        working_duration=2,
        earliest_start=successor_start,
        start_date=successor_start,
        due_date=calendar.add(successor_start, 1),
    )
    save_reviewed_dependency(actor=actor, predecessor=first, successor=successor, dependency_type="FS")
    other_delivery = task_for(
        actor,
        project,
        "Entrega independente",
        structure_type="PACKAGE",
        parent=None,
        acceptance_criteria="Entrega independente validada",
    )
    fixed_start = calendar.add(today, 15)
    fixed = task_for(
        actor,
        project,
        "Atividade manual inalterada",
        parent=other_delivery,
        scheduling_mode="MANUAL",
        start_date=fixed_start,
        due_date=calendar.add(fixed_start, 1),
    )
    first = transition_task(actor=actor, task=first, action="start")
    first = update_task(actor=actor, task=first, percent_complete=40)
    expected_ids = {str(item.pk) for item in (delivery, package, first, successor)}
    before = editor_data(actor=actor, project=project)
    initial = {item["id"]: item for item in before["tasks"]}
    client.force_login(actor)
    artifacts = (
        Path(
            os.environ.get("GANTT_RECALCULATION_ARTIFACTS", "artifacts/tests/gantt-recalculation-positive")
        ).resolve()
        / engine
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    with browser_runtime(engine, artifacts) as runtime:
        result = subprocess.run(
            ["node", "tests/acceptance/gantt-recalculation.browser.cjs"],
            input=json.dumps(
                {
                    "base": live_server.url,
                    "session": client.session.session_key,
                    "engine": engine,
                    "path": reverse("management:project-workspace", args=[project.pk, "gantt"]),
                    "query": first.title,
                    "expected_ids": sorted(expected_ids),
                    "artifacts": str(artifacts),
                }
            ),
            env=os.environ | runtime,
            text=True,
            capture_output=True,
            timeout=180,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((artifacts / "browser-results.json").read_text())
    after = {item["id"]: item for item in editor_data(actor=actor, project=project)["tasks"]}
    changed_ids = {
        key
        for key in initial
        if (initial[key]["start"], initial[key]["end"]) != (after[key]["start"], after[key]["end"])
    }
    assert changed_ids == expected_ids
    for change in evidence["reviewed_changes"]:
        assert (after[change["id"]]["start"], after[change["id"]]["end"]) == (
            change["after"]["start"],
            change["after"]["end"],
        )
    first.refresh_from_db()
    successor.refresh_from_db()
    fixed.refresh_from_db()
    project.refresh_from_db()
    assert first.due_date == calendar.add(today, 2)
    assert first.start_date.isoformat() == initial[str(first.pk)]["start"]
    assert successor.start_date == calendar.next_working(first.due_date + timedelta(days=1))
    assert successor.due_date == calendar.add(successor.start_date, 1)
    assert (fixed.start_date.isoformat(), fixed.due_date.isoformat()) == (
        initial[str(fixed.pk)]["start"],
        initial[str(fixed.pk)]["end"],
    )
    assert not project.schedule_needs_recalculation
    event = ProjectActivity.objects.get(project=project, event_type="GANTT_APPLIED")
    assert event.actor_id == actor.pk
    assert {change["id"] for change in event.metadata["changes"]} == expected_ids
    assert event.metadata["changes"] == evidence["reviewed_changes"]
    audit = StringIO()
    call_command("verify_audit", stdout=audit)
    audit_result = json.loads(audit.getvalue().strip())
    assert audit_result["status"] == "ok"
    (artifacts / "persistence.json").write_text(
        json.dumps(
            {
                "database": "disposable PostgreSQL",
                "changed_ids": sorted(changed_ids),
                "unchanged_manual_task": str(fixed.pk),
                "first_end": first.due_date.isoformat(),
                "successor_start": successor.start_date.isoformat(),
                "successor_end": successor.due_date.isoformat(),
                "schedule_needs_recalculation": project.schedule_needs_recalculation,
                "event": {
                    "id": str(event.pk),
                    "type": event.event_type,
                    "items": len(event.metadata["changes"]),
                },
                "audit": audit_result,
            },
            indent=2,
        )
    )
