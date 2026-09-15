from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services import architecture as arch

pytestmark = pytest.mark.django_db


@pytest.fixture
def architect(user_factory, unit):
    actor = user_factory()
    RoleAssignment.objects.create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    return actor


def element(actor, unit, code="P1", **values):
    return arch.save_record(
        actor,
        m.ArchitectureElement(),
        {
            "unit": unit,
            "owner": actor,
            "title": code,
            "code": code,
            "kind": "PROCESS",
            "description": "Institutional case handling",
            "source_evidence": "Process owner interview",
            "next_review": timezone.localdate() + timedelta(days=90),
            **values,
        },
    )


def test_verified_baseline_does_not_follow_draft_changes(architect, unit):
    item = element(architect, unit)
    item = arch.verify(architect, item, "Verified with the responsible unit")
    baseline = arch.capture(architect, unit, "Current architecture")
    assert arch.is_current(item)
    item = arch.save_record(architect, item, {"description": "Proposed changed process"})
    assert not arch.is_current(item)
    assert item.current_snapshot["definition"]["description"] == "Institutional case handling"
    baseline.refresh_from_db()
    assert baseline.content["elements"][0]["definition"]["description"] == "Institutional case handling"
    with pytest.raises(ValidationError):
        baseline.save()


def test_hierarchy_rejects_cycles_but_enterprise_flows_allow_them(architect, unit):
    parent = element(architect, unit)
    child = element(architect, unit, "P2", parent=parent)
    with pytest.raises(ValidationError):
        arch.save_record(architect, parent, {"parent": child})
    one = element(architect, unit, "I1", kind="INTERFACE")
    two = element(architect, unit, "I2", kind="INTERFACE")
    for source, target in ((one, two), (two, one)):
        arch.save_record(
            architect,
            m.ArchitectureRelation(),
            {
                "unit": unit,
                "owner": architect,
                "title": "Exchange",
                "source": source,
                "target": target,
                "kind": "INTEGRATES",
                "rationale": "Bidirectional information flow",
            },
        )
    assert m.ArchitectureRelation.objects.count() == 2
    assert not m.TopologyEdge.objects.exists()


def test_scope_and_csv_preview_are_enforced(architect, unit, other_unit):
    with pytest.raises(PermissionDenied):
        element(architect, other_unit)
    content = "kind,code,title,description,source_evidence,next_review\nPROCESS,P1,Case handling,Handle cases,Owner interview,2030-01-01\n"
    assert not arch.preview_csv(architect, unit, content)[0]["errors"]
    with pytest.raises(ValidationError):
        arch.import_csv(architect, unit, content, "changed")
    rows = arch.import_csv(architect, unit, content, arch.digest(content))
    assert len(rows) == 1 and rows[0].state == "DRAFT"


def test_forms_api_and_readonly_snapshot_surface(architect, unit, client):
    item = element(architect, unit)
    client.force_login(architect)
    for route, args in (
        ("architecture", []),
        ("architecture-detail", ["elements", item.pk]),
        ("architecture-edit", ["elements", item.pk]),
        ("architecture-matrices", []),
        ("architecture-import", []),
    ):
        assert client.get(reverse("management:" + route, args=args)).status_code == 200
    api = APIClient()
    api.force_authenticate(architect)
    result = api.post(
        reverse("architecture-elements-verify", args=[item.pk]), {"evidence": "Acceptance record"}
    )
    assert result.status_code == 200, result.data


@pytest.mark.django_db(transaction=True)
def test_browser_architecture_forms_import_and_accessibility(architect, unit, client, live_server):
    import json
    import os
    import subprocess
    from pathlib import Path

    if os.environ.get("GOVTIC_ARCHITECTURE_BROWSER") != "1":
        pytest.skip("Enable the Podman architecture browser journey")
    item = element(architect, unit)
    from core.models import UserIdentity

    UserIdentity.objects.filter(user=architect).update(preferred_language="")
    client.force_login(architect)
    root = Path(__file__).resolve().parents[1]
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", "/tmp/govtic-test-results")) / "architecture"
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
            "acceptance/architecture.browser.cjs",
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


def test_frozen_reference_is_hidden_after_scope_revocation(architect, unit, other_unit, client):
    assignment = RoleAssignment.objects.create(
        user=architect, role_id=Role.SERVICE_ARCHITECT, unit=other_unit
    )
    parent = element(architect, other_unit, "PRIVATE-PARENT", visibility="RESTRICTED")
    child = element(architect, unit, "CHILD", parent=parent)
    arch.verify(architect, parent, "Parent verified")
    arch.verify(architect, child, "Child verified")
    baseline = arch.capture(architect, unit, "Previous scope")
    assignment.delete()
    assert not arch.visible(architect, m.ArchitectureSnapshot).filter(pk=baseline.pk).exists()
    exported = arch.repository(architect, unit)
    assert str(parent.pk) not in str(exported)
    assert exported["elements"][0]["pending"]["references_omitted"]
    client.force_login(architect)
    response = client.get(reverse("management:architecture-matrices"))
    assert response.status_code == 200
    assert parent.title.encode() not in response.content


def test_verified_information_cycle_has_bounded_explained_impact(architect, unit):
    one = arch.verify(architect, element(architect, unit, "I1", kind="INTERFACE"), "Interface contract")
    two = arch.verify(architect, element(architect, unit, "I2", kind="INTERFACE"), "Interface contract")
    for source, target in ((one, two), (two, one)):
        relationship = arch.save_record(
            architect,
            m.ArchitectureRelation(),
            {
                "unit": unit,
                "owner": architect,
                "title": "Information exchange",
                "source": source,
                "target": target,
                "kind": "INTEGRATES",
                "rationale": "Request and response contract",
            },
        )
        arch.verify(architect, relationship, "Integration confirmed")
    impact = arch.impact(architect, one)
    assert len(impact["paths"]) == 2 and not impact["truncated"]
    assert impact["paths"][1]["path"][0]["relation"] == "INTEGRATES"
    assert not m.TopologyEdge.objects.exists()


def test_retired_relation_keeps_confirmed_history_without_active_coverage(architect, unit):
    one = arch.verify(architect, element(architect, unit, "I1", kind="INTERFACE"), "Verified")
    two = arch.verify(architect, element(architect, unit, "I2", kind="INTERFACE"), "Verified")
    relation = arch.save_record(
        architect,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": architect,
            "title": "Exchange",
            "source": one,
            "target": two,
            "kind": "INTEGRATES",
            "rationale": "Interface contract",
        },
    )
    relation = arch.verify(architect, relation, "Integration confirmed")
    baseline = arch.capture(architect, unit, "Before retirement")
    relation = arch.retire_relation(architect, relation, "Integration removed and verified")
    assert relation.state == "RETIRED" and arch.is_current(relation)
    assert len(arch.impact(architect, one)["paths"]) == 1
    baseline.refresh_from_db()
    assert baseline.content["relations"][0]["state"] == "VERIFIED"


def test_repository_definition_queries_do_not_grow_per_element(architect, unit, django_assert_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    item = element(architect, unit)
    arch.verify(architect, item, "Verified")
    with CaptureQueriesContext(connection) as queries:
        first = arch.repository(architect)
    count = len(queries)
    for index in range(5):
        item = element(architect, unit, f"BULK-{index}")
        arch.verify(architect, item, "Verified")
    with django_assert_num_queries(count):
        result = arch.repository(architect)
    assert len(result["elements"]) == len(first["elements"]) + 5
    assert result["pending"] == 0


def test_bulk_definitions_preserve_canonical_content_and_detect_source_changes(
    user_factory, unit, django_assert_num_queries
):
    actor = user_factory(superuser=True)
    service = m.Service.objects.create(
        name="Canonical service", service_type="BUSINESS", unit=unit, owner=actor, description="Original"
    )
    node = m.TopologyNode.objects.get(service=service)
    item = m.ArchitectureElement.objects.create(
        unit=unit,
        owner=actor,
        title="Catalog resource",
        code="RESOURCE",
        kind="RESOURCE",
        resource=node,
        description="Canonical service",
        source_evidence="Catalog owner confirmation",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    expected = arch.definition(m.ArchitectureElement.objects.get(pk=item.pk))
    m.ArchitectureElement.objects.filter(pk=item.pk).update(
        state="VERIFIED",
        current_snapshot={"definition": expected},
    )
    loaded = arch.with_definitions(m.ArchitectureElement.objects.all()).get(pk=item.pk)
    with django_assert_num_queries(0):
        assert arch.definition(loaded) == expected
        assert arch.is_current(loaded)
    service.name = "Updated canonical service"
    service.save()
    loaded = arch.with_definitions(m.ArchitectureElement.objects.all()).get(pk=item.pk)
    with django_assert_num_queries(0):
        assert not arch.is_current(loaded)
        assert arch.definition(loaded)["canonical"]["label"] == str(service)
