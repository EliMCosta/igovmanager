import pytest

from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.project_workspace import offered_transition as offered_transition
from tests.support.project_workspace import okr_for as okr_for
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for

project_setup = _fixture_project_setup


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_project_view_modes(project_setup, client, live_server, settings):
    import json
    import subprocess

    settings.SECURE_SSL_REDIRECT = False
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    actor, project = project_setup
    project.task_workflow["transitions"]["IN_PROGRESS"]["WAITING"] = "reason"
    project.save(update_fields=["task_workflow"])
    task = task_for(actor, project, "Tarefa do workspace")
    for index in range(5):
        task_for(actor, project, f"Tarefa de apoio {index + 1}", position=index + 1)
    client.force_login(actor)
    root = REPO_ROOT
    artifacts = ARTIFACTS / "acceptance" / "project-view-integrated"
    artifacts.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["node", "tests/acceptance/project-view-modes.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "session": client.session.session_key,
                "project": str(project.pk),
                "task": str(task.pk),
                "artifacts": str(artifacts),
            }
        ),
        cwd=root,
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    task.refresh_from_db()
    assert task.title == "Tarefa editada no diálogo"
    assert task.status == "WAITING"
