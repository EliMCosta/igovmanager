import json
import os
import subprocess

import pytest
from django.urls import reverse

from tests.support.paths import ARTIFACTS, REPO_ROOT
from tests.support.planning_workspace import planning_case as _fixture_planning_case

planning_case = _fixture_planning_case


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_planning_roadmap_keyboard_revision_and_accessibility(planning_case, live_server, client):
    manager, _, _, _, _, revision, _ = planning_case
    client.force_login(manager)
    output = ARTIFACTS / "acceptance" / "planning-roadmap-review"
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "revision": str(revision.pk),
        "url": reverse("management:planning-tactical-detail", args=[revision.plan_id])
        + f"?revision={revision.pk}&tab=plan",
    }
    program = """
const fs = require('node:fs');
const {chromium} = require('@playwright/test');
const {checkRoadmap} = require('./tests/acceptance/planning-roadmap.browser.cjs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({baseURL:data.base, reducedMotion:'reduce'});
    await context.addCookies([{name:'sessionid',value:data.session,url:data.base}]);
    const page = await context.newPage();
    await checkRoadmap(page, data.url, data.revision, '/artifacts');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
"""
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{output}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "-e",
            program,
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((output / "results.json").read_text())["revisionPreserved"]
