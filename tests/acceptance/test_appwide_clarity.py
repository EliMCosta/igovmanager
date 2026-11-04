"""Exercise compact navigation and reflow with actual, authorized records."""

import json
import os
import subprocess

import pytest
from django.urls import reverse

from core.models import AccessRole, AuditEvent, Capability, GovernanceSettings, RoleAssignment
from governance.models import ConfigurationItem, RelationKind, Service, ServiceType, TopologyEdge
from tests.support.bpm import actors as _actors
from tests.support.bpm import process as _process
from tests.support.paths import REPO_ROOT

actors = _actors
process = _process


@pytest.mark.browser
@pytest.mark.locale("en")
@pytest.mark.django_db(transaction=True)
def test_compact_navigation_and_responsive_workflows(
    client, user_factory, unit, process, live_server, tmp_path
):
    user = user_factory(superuser=True)
    user.set_unusable_password()
    user.save(update_fields=["password"])
    role = AccessRole.objects.create(code="CLARITY_REVIEW", name="Clear navigation reviewer")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)
    service = Service.objects.create(
        name="Example service",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
        owner=user,
    )
    for index in range(3):
        target = ConfigurationItem.objects.create(
            name=f"Component {index}", description="Component", unit=unit
        )
        TopologyEdge.objects.create(
            source=service.topology_node, target=target.topology_node, relation=RelationKind.DEPENDS_ON
        )
    event = AuditEvent.append(
        action="CREATE", object_type="governance.service", object_id=str(service.pk), actor=user
    )
    GovernanceSettings.load()
    GovernanceSettings.objects.update(organization_name="Organization of Public Digital Services")
    client.force_login(user)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "help": reverse("management:help"),
        "services": reverse("management:service-list"),
        "processes": reverse("management:process-list"),
        "process": reverse("management:process-detail", args=[process.pk]),
        "serviceManagement": reverse("management:service-management"),
        "role": reverse("management:access-role-detail", args=[role.code]),
        "matrix": reverse("management:topology-matrix"),
        "audit": reverse("management:audit-detail", args=[event.pk]),
        "financeImport": reverse("management:finance-import"),
        "notificationSettings": reverse("management:notification-settings"),
        "public": reverse("public:home"),
    }
    for key in (
        "help",
        "services",
        "processes",
        "process",
        "serviceManagement",
        "role",
        "matrix",
        "audit",
        "financeImport",
        "notificationSettings",
    ):
        assert client.get(payload[key]).status_code == 200, key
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
            f"{tmp_path}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/appwide-clarity.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=360,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((tmp_path / "appwide-clarity.json").read_text())["engines"] == [
        "chromium",
        "firefox",
        "webkit",
    ]
