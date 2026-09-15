import pytest
from django.urls import reverse

from governance import models as m
from tests.support.architecture import architect as _fixture_architect
from tests.support.architecture import element as element
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT

architect = _fixture_architect


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_architecture_forms_import_and_accessibility(architect, unit, client, live_server):
    import json
    import os
    import subprocess
    from pathlib import Path

    item = element(architect, unit)
    from core.models import UserIdentity

    UserIdentity.objects.filter(user=architect).update(preferred_language="")
    client.force_login(architect)
    root = REPO_ROOT
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", ARTIFACTS / "acceptance")) / "architecture"
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "unit": str(unit.pk),
        "list": reverse("management:architecture"),
        "detail": reverse("management:architecture-detail", args=["elements", item.pk]),
        "verify": reverse("management:architecture-command", args=["elements", item.pk, "verify"]),
        "edit": reverse("management:architecture-edit", args=["elements", item.pk]),
        "import": reverse("management:architecture-import"),
        "matrices": reverse("management:architecture-matrices"),
    }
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
            f"{root}:/app:ro",
            "-v",
            f"{artifacts}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/architecture.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    item.refresh_from_db()
    assert item.state == "VERIFIED"
    assert m.ArchitectureElement.objects.get(code="CSV-BROWSER").state == "DRAFT"
