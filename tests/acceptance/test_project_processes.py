import json
import subprocess
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse

from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import run_jobs
from tests.support.project_processes import available, begin, model, step_task
from tests.support.project_processes import world as _fixture_world

actors = _fixture_actors
process = _fixture_process
world = _fixture_world


def browse(payload, step):
    result = subprocess.run(
        ["node", "tests/acceptance/project-processes.browser.cjs"],
        input=json.dumps({**payload, "step": step}),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_project_processes_browser(world, actors, client, live_server):
    from core.models import UserIdentity

    w = world
    UserIdentity.objects.filter(user__in=[w.manager, w.member]).update(preferred_language="en")
    client.force_login(w.manager)
    artifacts = Path("/tmp/govtic-project-processes-browser")
    artifacts.mkdir(exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "artifacts": str(artifacts),
        "executor": f"user:{w.member.pk}",
        "processes": reverse("management:project-processes", args=[w.project.pk]),
    }
    browse(payload, "start")
    instance = w.project.process_instances.get()
    assert (instance.business_key, instance.responsibilities["executor"]) == (
        "Product X",
        f"user:{w.member.pk}",
    )
    run_jobs()
    assert step_task(instance, "Prepare").assignee == w.member
    # A second process asks for evidence to finish its first step, which a board move can't send.
    evidence = another(w.process, "BPX")
    available(actors, evidence, model(w.template, govtic__evidenceRequired="true"))
    prepare = step_task(begin(w, process=evidence, business_key="Product Y"), "Prepare")
    member = Client()
    member.force_login(w.member)
    browse(
        {
            **payload,
            "session": member.session.session_key,
            "task": str(prepare.pk),
            "kanban": reverse("management:project-workspace", args=[w.project.pk, "kanban"]),
            "gantt": reverse("management:project-workspace", args=[w.project.pk, "gantt"]),
        },
        "board",
    )
    prepare.refresh_from_db()
    assert prepare.status == "TODO"
