import json
import os
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from core.models import Role, UserIdentity
from tests.security import test_unit_scope
from tests.support.paths import REPO_ROOT

scope_tree = test_unit_scope.scope_tree


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.locale("en")
def test_analysis_scope_browsers(client, user_factory, scope_tree, live_server):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    from core.models import RoleAssignment

    RoleAssignment.objects.create(user=actor, role=Role.SERVICE_ARCHITECT)
    services = test_unit_scope.services_for_tree(scope_tree)
    test_unit_scope.indicator_at(None, actor)
    test_unit_scope.indicator_at(scope_tree["tic"], actor)
    scope_tree["tic"].name = "Tecnologia da Informação, Comunicação, Inovação e Transformação Digital"
    scope_tree["tic"].save(update_fields=["name"])
    UserIdentity.objects.filter(user=actor).update(preferred_language="")
    client.force_login(actor)
    output = REPO_ROOT / "artifacts/tests/analysis-scope"
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "units": {key: str(unit.pk) for key, unit in scope_tree.items()},
        "services": reverse("management:service-list"),
        "detail": reverse("management:service-detail", args=[services["adm"].pk]),
        "edit": reverse("management:service-edit", args=[services["adm"].pk]),
        "indicators": reverse("management:indicator-list"),
    }
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--shm-size=1g",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{output}:/screenshots",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "/app/tests/acceptance/analysis-scope.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=600,
    )
    Path(output / "browser.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
