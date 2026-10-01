import ast
import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import AuditEvent, ModuleConfiguration, Role
from governance import process_reference as reference
from governance.models import ITProcess
from governance.services import bpm
from governance.services.process_reference import adopt
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve as approve
from tests.support.bpm import start as start
from tests.support.it_processes import make_process

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]
actors = _fixture_actors


def adoption(actor, unit, key="measurement-approval", **kwargs):
    return adopt(
        actor, key, unit=unit, owner=actor, next_review=timezone.localdate() + timedelta(days=365), **kwargs
    )


def test_reference_coverage_and_renderable_bpmn_contract():
    catalog = reference.catalog()
    entries = reference.entries()
    assert len(entries) == len(catalog["entries"])
    assert len({entry["code"] for entry in entries.values()}) == len(entries)
    levels = ITProcess.ClassificationLevel.values
    processes = [entry for entry in entries.values() if entry["level"] == "PROCESS"]
    inventory = json.loads((reference.ROOT / "coverage.json").read_text())
    assert {p["key"] for p in processes} == {row["workflow"] for row in inventory["business_operations"]}
    assert len(reference.children("")) == 7
    for entry in entries.values():
        assert 0 < len(entry["name"]) <= 180
        assert len(entry["code"]) <= 40
        for field in ("description", "purpose", "inputs", "outputs"):
            assert entry[field].strip()
        if entry["parent"]:
            assert levels.index(entries[entry["parent"]]["level"]) + 1 == levels.index(entry["level"])
        else:
            assert entry["level"] == "CATEGORY"
    for entry in processes:
        xml = reference.diagram(entry["key"])
        outline = bpm.parse_xml(xml, complete=True)
        ids = {row["id"] for row in outline}
        root = ET.fromstring(xml)
        process = root.find("b:process", bpm.NS)
        assert process.get("isExecutable") == "false"
        assert root.findall(".//{http://www.omg.org/spec/BPMN/20100524/DI}BPMNShape")
        assert process.findall("b:laneSet/b:lane/b:flowNodeRef", bpm.NS)
        # Every activity is documented, connected, and can reach a recorded outcome.
        flows = process.findall("b:sequenceFlow", bpm.NS)
        edges = [(flow.get("sourceRef"), flow.get("targetRef")) for flow in flows]
        starts = {node.get("id") for node in process.findall("b:startEvent", bpm.NS)}
        ends = {node.get("id") for node in process.findall("b:endEvent", bpm.NS)}

        def reachable(seeds, pairs):
            seen = set(seeds)
            while True:
                expanded = seen | {b for a, b in pairs if a in seen}
                if expanded == seen:
                    return seen
                seen = expanded

        reachable_from_start = reachable(starts, edges)
        reaches_end = reachable(ends, [(b, a) for a, b in edges])
        for child in reference.children(entry["key"]):
            assert child["element_id"] in ids & reachable_from_start & reaches_end
        for node in process:
            if node.tag.endswith("Task"):
                assert sum(a == node.get("id") for a, _ in edges) == 1
        for destination in entry["destinations"]:
            assert resolve(reverse(destination["route"], args=destination["args"]))
        for source in entry["sources"]:
            filename, _, symbol = source.partition("#")
            path = Path(filename)
            assert path.exists(), source
            if symbol:
                assert symbol in {
                    node.name
                    for node in ast.walk(ast.parse(path.read_text()))
                    if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                }, source
        assert entry["rules"]
        for related in entry["related"]:
            assert entries[related["key"]]["level"] == "PROCESS"
        for call in process.findall("b:callActivity", bpm.NS):
            subprocess_key = call.get("calledElement").removeprefix("Process_")
            assert entries[subprocess_key]["level"] == "ACTIVITY"
            bpm.parse_xml(reference.diagram(subprocess_key), complete=True)
    expected_diagrams = {key for key in entries if reference.diagram(key)}
    assert {path.stem for path in (reference.ROOT / "diagrams").glob("*.bpmn")} == expected_diagrams


def test_adoption_creates_complete_hierarchy_without_approvals(actors, unit):
    process, created = adoption(actors[0], unit)
    assert created
    assert process.reference_version == reference.catalog()["version"]
    assert process.reference_snapshot["xml"] == reference.diagram("measurement-approval")
    assert process.classification_level == "PROCESS"
    assert not process.apqc_element_id
    assert not process.last_review
    assert not process.bpm_cycles.exists()
    assert not process.indicators.exists()
    assert bpm.latest_baseline(process) is None
    expected = reference.ancestors(process.reference_key) + reference.branch(process.reference_key)
    assert ITProcess.objects.count() == len(expected)
    for row in ITProcess.objects.all():
        row.full_clean()
        assert row.unit == unit and row.owner == actors[0]
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PROCESS_REFERENCE_ADOPTED", object_id=str(process.pk)
    ).exists()
    repeated, created = adoption(actors[0], unit)
    assert repeated.pk == process.pk and not created
    assert ITProcess.objects.count() == len(expected)


def test_adoption_reuses_ancestors_and_preserves_local_edits(actors, unit, monkeypatch):
    process, _ = adoption(actors[0], unit)
    frozen = deepcopy(process.reference_snapshot)
    adopted_version = process.reference_version
    process.description = "Institutional interpretation"
    process.save()
    data = deepcopy(reference.catalog())
    data["version"] = "2.0.0"
    monkeypatch.setattr(reference, "catalog", lambda: data)
    same, created = adoption(actors[0], unit)
    assert not created and same.description == "Institutional interpretation"
    assert same.reference_snapshot == frozen and same.reference_version == adopted_version
    sibling, _ = adoption(actors[0], unit, "planning-monitoring")
    assert sibling.parent_id == process.parent_id
    assert sibling.reference_version == "2.0.0"
    assert ITProcess.objects.filter(reference_key="performance").count() == 1
    assert process.parent.reference_version == adopted_version
    process.reference_snapshot = {"xml": "replacement"}
    with pytest.raises(ValidationError, match="immutable"):
        process.save()


def test_conflicts_rollback_entire_adoption(actors, unit):
    row = reference.get("measurement-approval")
    last = reference.branch(row["key"])[-1]
    existing = make_process(unit, actors[0], code=last["code"])
    with pytest.raises(ValidationError, match="already exists"):
        adoption(actors[0], unit)
    assert list(ITProcess.objects.values_list("pk", flat=True)) == [existing.pk]


def test_adoption_and_download_respect_authority(client, actors, unit, other_unit, user_factory):
    actor = actors[0]
    with pytest.raises(PermissionDenied):
        adoption(actor, other_unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    with pytest.raises(PermissionDenied):
        adoption(viewer, unit)
    process, _ = adoption(actor, unit)
    outsider = user_factory(role=Role.SERVICE_ARCHITECT, unit=other_unit)
    client.force_login(outsider)
    assert client.get(reverse("management:process-reference-snapshot", args=[process.pk])).status_code == 404
    client.force_login(actor)
    response = client.post(
        reverse("management:process-reference-adopt", args=[process.reference_key]),
        {
            "unit": other_unit.pk,
            "owner": actor.pk,
            "next_review": (timezone.localdate() + timedelta(days=100)).isoformat(),
        },
    )
    assert response.status_code == 200 and response.context["form"].errors
    assert not ITProcess.objects.filter(unit=other_unit).exists()
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    assert client.get(reverse("management:process-reference-list")).status_code == 403
    with pytest.raises(PermissionDenied):
        adoption(actor, unit)


def test_reference_links_respect_destination_permissions(client, unit, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment

    role = AccessRole.objects.create(code="REFERENCE_READER", name="Process reference reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    response = client.get(reverse("management:process-reference-detail", args=["contract-review"]))
    assert response.status_code == 200
    assert not response.context["can_adopt"]
    assert all(not destination["allowed"] for destination in response.context["reference_destinations"])
    # Activity decomposition has its own BPMN without granting workflow execution rights.
    response = client.get(
        reverse("management:process-reference-detail", args=["measurement-approval-prepare"])
    )
    assert response.status_code == 200 and response.context["reference_document"]["xml"]


def test_reference_pages_search_download_and_adopt(client, actors, unit):
    client.force_login(actors[0])
    url = reverse("management:process-reference-list")
    response = client.get(url)
    assert response.status_code == 200 and response.context["process_count"] == sum(
        entry["level"] == "PROCESS" for entry in reference.entries().values()
    )
    for entry in reference.entries().values():
        if entry["level"] not in {"PROCESS", "CATEGORY", "PROCESS_GROUP"}:
            continue
        response = client.get(reverse("management:process-reference-detail", args=[entry["key"]]))
        assert response.status_code == 200, entry["key"]
    assert client.get(url, {"q": "unmatched-query"}).context["process_count"] == 0
    assert client.get(url, {"q": "tactical"}).context["process_count"] >= 1
    assert client.get(reverse("management:process-reference-detail", args=["unknown"])).status_code == 404
    key = "measurement-approval"
    response = client.get(reverse("management:process-reference-diagram", args=[key]))
    assert response.content.decode() == reference.diagram(key)
    response = client.post(
        reverse("management:process-reference-adopt", args=[key]),
        {
            "unit": unit.pk,
            "owner": actors[0].pk,
            "next_review": (timezone.localdate() + timedelta(days=100)).isoformat(),
        },
    )
    assert response.status_code == 302
    process = ITProcess.objects.get(reference_key=key)
    response = client.get(response.url)
    assert response.status_code == 200
    assert b"Workflow documentation" in response.content
    assert b"Continuous monitoring" in response.content
    assert (
        client.get(reverse("management:process-reference-snapshot", args=[process.pk])).content.decode()
        == process.reference_snapshot["xml"]
    )
    # Provenance is read-only through the existing API, even for a process manager.
    response = client.patch(
        f"/api/v1/portfolio/processes/{process.pk}/",
        {
            "reference_key": "forged",
            "reference_version": "9.0.0",
            "reference_snapshot": {},
            "purpose": "Locally managed purpose",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    process.refresh_from_db()
    assert process.reference_key == key and process.purpose == "Locally managed purpose"


@pytest.mark.parametrize(
    "permissions,global_scope,allowed",
    [
        ((), True, False),
        (("operation.contract-imports.read",), False, False),
        (("operation.contract-imports.read",), True, True),
        (("compliance.catalog.read",), True, False),
        (("compliance.catalog.read", "compliance.catalog.import"), False, False),
        (("compliance.catalog.read", "compliance.catalog.import"), True, True),
    ],
)
def test_reference_import_link_matches_destination_access(
    client, unit, user_factory, permissions, global_scope, allowed
):
    from core.models import AccessRole, Capability, RoleAssignment

    role = AccessRole.objects.create(code="REFERENCE_IMPORT_READER", name="Reference import reader")
    role.capabilities.add(
        *[Capability.objects.get(pk=code) for code in ("portfolio.processes.read", *permissions)]
    )
    actor = user_factory(role=None)
    RoleAssignment.objects.create(user=actor, role=role, unit=None if global_scope else unit)
    client.force_login(actor)

    response = client.get(reverse("management:process-reference-detail", args=["imports-exports"]))
    assert response.status_code == 200
    destination = next(
        item
        for item in response.context["reference_destinations"]
        if item["route"] == "management:import-list"
    )
    assert destination["allowed"] is allowed
    assert client.get(destination["url"]).status_code == (200 if allowed else 403)


def test_improvement_starts_from_frozen_reference_and_approved_baseline(actors, unit):
    process, _ = adoption(actors[0], unit)
    cycle = start(actors[0], process)
    revision = cycle.revisions.get()
    assert revision.state == "DRAFT" and revision.purpose == "AS_IS"
    assert revision.xml == process.reference_snapshot["xml"]
    # Institutional edits and an independent approval supersede the reference for later design.
    edited = revision.xml.replace(
        "Record and approve indicator measurements", "Institutional measurement flow"
    )
    revision = bpm.save_revision(actors[0], revision, xml=edited, version=revision.version)
    approve(actors[0], actors[1], revision)
    cycle.refresh_from_db()
    assert cycle.revisions.get(purpose="TO_BE").xml == edited
    assert process.reference_snapshot["xml"] != edited


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_adoption_creates_one_hierarchy(actors, unit):
    from concurrent.futures import ThreadPoolExecutor
    from importlib import import_module
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections

    from governance.models import ReferenceValue

    # Earlier transactional tests flush migration-seeded rows; restore only the categories adoption reads.
    seeded = import_module("governance.migrations.0003_seed_reference_data").REFERENCE_VALUES
    ReferenceValue.objects.bulk_create(
        [
            ReferenceValue(kind="PROCESS_CATEGORY", code=code, label=label, sort_order=order, active=True)
            for code, label, order in seeded["PROCESS_CATEGORY"]
        ],
        ignore_conflicts=True,
    )

    barrier = Barrier(2)
    actor_id, unit_id = actors[0].pk, unit.pk

    def attempt():
        from core.models import OrganizationUnit

        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=actor_id)
            target_unit = OrganizationUnit.objects.get(pk=unit_id)
            barrier.wait(timeout=10)
            process, created = adoption(actor, target_unit)
            return process.pk, created
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: attempt(), range(2)))
    assert results[0][0] == results[1][0]
    assert sorted(created for _, created in results) == [False, True]
    assert ITProcess.objects.count() == len(reference.ancestors("measurement-approval")) + len(
        reference.branch("measurement-approval")
    )


def test_frozen_navigation_uses_managed_descendants_not_current_catalog(client, actors, unit, monkeypatch):
    process, _ = adoption(actors[0], unit)
    task = ITProcess.objects.get(reference_key="measurement-approval-prepare-2")
    frozen_text = task.reference_snapshot["instructions"]
    current = deepcopy(reference.entries())
    current[task.reference_key].update(name="Changed current task", instructions="New platform procedure")
    monkeypatch.setattr(reference, "entries", lambda: current)
    client.force_login(actors[0])
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    step = next(
        s for s in response.context["reference_document"]["outline"] if s["key"] == task.reference_key
    )
    assert step["url"] == reverse("management:process-detail", args=[task.pk])
    assert "New platform procedure" not in response.content.decode()
    response = client.get(step["url"])
    assert frozen_text in response.content.decode()
    assert response.context["reference_document"]["instructions"] == frozen_text
    assert "Documented performer" in response.content.decode()
    assert "View current platform reference" in response.content.decode()
    process.refresh_from_db()
    assert all("url" not in row for row in process.reference_snapshot["outline"])


def test_unavailable_descendant_retains_frozen_text_without_live_link(client, actors, unit):
    process, _ = adoption(actors[0], unit)
    task = ITProcess.objects.get(reference_key="measurement-approval-prepare-2")
    key, instructions = task.reference_key, task.reference_snapshot["instructions"]
    task.delete()
    client.force_login(actors[0])
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    row = next(s for s in response.context["reference_document"]["outline"] if s["key"] == key)
    assert row["url"] == "" and row["instructions"] == instructions
    assert reverse("management:process-reference-detail", args=[key]) not in response.content.decode()


def test_legacy_snapshot_without_new_task_fields_still_renders(client, actors, unit):
    key = "task-execution-assign-1"
    snapshot = dict(
        key=key,
        level="TASK",
        catalog_version="1.3.0",
        actor="Executor",
        description="Assign or atomically claim this work.",
        inputs="Task pool",
        outputs="Assigned work",
    )
    process = make_process(
        unit, actors[0], reference_key=key, reference_version="1.3.0", reference_snapshot=snapshot
    )
    client.force_login(actors[0])
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert response.status_code == 200
    assert snapshot["description"] in response.content.decode()
    legacy = client.get(reverse("management:process-reference-detail", args=[key]), follow=True)
    assert legacy.redirect_chain[0][1] == 302
    assert legacy.context["entry"]["key"] == "task-execution-assign"
    assert legacy.context["legacy_reference"]["replacements"]
    process.refresh_from_db()
    assert process.reference_snapshot == snapshot


def test_every_current_process_adopts_with_enriched_tasks(actors, unit):
    for process in (e for e in reference.entries().values() if e["level"] == "PROCESS"):
        managed, created = adoption(actors[0], unit, process["key"])
        assert created and managed.reference_snapshot["schema_version"] == 2
    assert ITProcess.objects.count() == len(reference.entries())
    for task in ITProcess.objects.filter(classification_level="TASK"):
        assert task.reference_snapshot["completion_evidence"]
        assert task.reference_snapshot["instructions"]


def test_document_links_do_not_cross_managed_unit_boundaries(client, actors, unit, other_unit, user_factory):
    process, _ = adoption(actors[0], unit)
    outsider = user_factory(role="BPM_TEST", unit=other_unit)
    client.force_login(outsider)
    assert client.get(reverse("management:process-detail", args=[process.pk])).status_code == 404
    child = ITProcess.objects.filter(parent=process).first()
    assert client.get(reverse("management:process-detail", args=[child.pk])).status_code == 404


@pytest.mark.parametrize(
    "expected",
    [
        pytest.param("Responsável pela tarefa documentada", marks=pytest.mark.locale("pt-br")),
        pytest.param("Responsable de la tarea documentada", marks=pytest.mark.locale("es")),
    ],
)
def test_task_documentation_controls_are_localized(client, actors, expected):
    client.force_login(actors[0])
    response = client.get(
        reverse("management:process-reference-detail", args=["task-execution-assign-claim"])
    )
    assert response.status_code == 200
    assert expected in response.content.decode()
    # Canonical process instructions stay in English even when interface controls are translated.
    assert reference.get("task-execution-assign-claim")["instructions"] in response.content.decode()
