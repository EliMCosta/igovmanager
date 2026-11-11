import ast
import html
import json
import re
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import pgettext

from core.models import AuditEvent, ModuleConfiguration, Role
from governance import process_reference as reference
from governance.models import ITProcess
from governance.services import bpm, bpmn_ids
from governance.services.process_reference import adopt
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve as approve
from tests.support.bpm import start as start
from tests.support.it_processes import make_process
from tests.support.work import deferred_responsibility_sync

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
    assert response.status_code == 302
    assert ITProcess.objects.count() == len(
        reference.ancestors(process.reference_key) + reference.branch(process.reference_key)
    )
    assert not ITProcess.objects.filter(unit=other_unit).exists()
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    assert client.get(reverse("management:process-reference-list")).status_code == 200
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
    assert b"Adopt into my unit" not in response.content
    assert all(not destination["allowed"] for destination in response.context["reference_destinations"])
    # Activity decomposition has its own BPMN without granting workflow execution rights.
    response = client.get(
        reverse("management:process-reference-detail", args=["measurement-approval-prepare"])
    )
    assert response.status_code == 200 and response.context["reference_document"]["xml"]


def test_every_reference_destination_has_a_read_rule(monkeypatch):
    # A destination the permission map does not know would show as plain text even to its readers.
    import compliance.permissions
    from governance import process_reference_views as views

    granted = lambda *args, **kwargs: True  # noqa: E731
    for module, name in (
        (views, "has_action_capability"),
        (views, "can_read_navigation"),
        (compliance.permissions, "can_access_compliance"),
    ):
        monkeypatch.setattr(module, name, granted)
    routes = {d["route"] for entry in reference.entries().values() for d in entry.get("destinations", [])}
    assert [route for route in sorted(routes) if not views.destination_allowed(None, route)] == []


def test_destination_only_reader_keeps_the_reference_list(client, unit, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment

    role = AccessRole.objects.create(code="CONTRACT_WATCHER", name="Contract watcher")
    role.capabilities.add(Capability.objects.get(code="contracts.inspection.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    response = client.get(reverse("management:process-reference-list"), {"q": "tactical"})
    assert response.status_code == 200 and "process_count" in response.context


def test_reference_detail_shows_purpose_only_when_it_adds_text(client, actors):
    client.force_login(actors[0])
    for entry in reference.entries().values():
        if entry["level"] != "PROCESS":
            continue
        response = client.get(reverse("management:process-reference-detail", args=[entry["key"]]))
        local = response.context["entry"]
        assert (local["purpose"] == local["description"]) == (
            "<h2>Purpose</h2>" not in response.content.decode()
        )
        assert b'aria-label="Process hierarchy"' not in response.content
        assert response.context["breadcrumb_ancestors"][0]["label"] == "iGovManager workflows"


def test_reference_outline_shows_shared_parent_instruction_once_and_keeps_frozen_content(
    client, actors, unit
):
    actor = actors[0]
    client.force_login(actor)
    sentence = "Validate the source, content and designated reviewer before submission."
    response = client.get(reverse("management:process-reference-detail", args=["guiding-documents"]))
    outline = response.content.decode().split('id="reference-steps"', 1)[1].split("</section>", 1)[0]
    assert outline.count(sentence) == 1
    assert reverse("management:process-reference-detail", args=["guiding-documents-submit"]) in outline
    assert reverse("management:process-reference-detail", args=["guiding-documents-submit-1"]) in outline
    assert (
        sentence
        in client.get(
            reverse("management:process-reference-detail", args=["guiding-documents-submit-1"])
        ).content.decode()
    )

    process, _ = adoption(actor, unit, "guiding-documents")
    saved = deepcopy(process.reference_snapshot)
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert response.status_code == 200
    frozen_outline = response.content.decode().split('id="reference-steps"', 1)[1].split("</section>", 1)[0]
    assert frozen_outline.count(sentence) == 1
    process.refresh_from_db()
    assert process.reference_snapshot == saved


def test_outline_does_not_hide_a_similar_instruction_from_a_different_parent(client, actors):
    from governance.process_reference_views import document_context

    client.force_login(actors[0])
    request = client.get(
        reverse("management:process-reference-detail", args=["guiding-documents"])
    ).wsgi_request
    document = {
        "outline": [
            {"key": "activity", "level": "ACTIVITY", "element_id": "A", "description": "Same text"},
            {"key": "child", "parent": "activity", "level": "TASK", "instructions": "Same text"},
            {"key": "different", "parent": "other", "level": "TASK", "instructions": "Same text"},
            {"key": "unique", "parent": "activity", "level": "TASK", "instructions": "Another text"},
        ]
    }
    original = deepcopy(document)
    steps = document_context(document, request)["reference_document"]["outline"]
    assert [step["repeats_parent_instruction"] for step in steps] == [False, True, False, False]
    assert document == original


def test_reference_pages_search_download_and_legacy_adoption_redirect(client, actors, unit):
    client.force_login(actors[0])
    url = reverse("management:process-reference-list")
    # Catalog readers use the one iGovManager workflow list inside the managed processes screen.
    response = client.get(url, {"q": "tactical"})
    assert response.status_code == 302
    assert response.url.startswith(reverse("management:process-list") + "?origin=platform&q=tactical")
    response = client.get(reverse("management:process-list"), {"origin": "platform", "q": "tactical"})
    assert response.status_code == 200 and response.context["platform_count"] >= 1
    response = client.get(reverse("management:process-list"), {"origin": "platform", "q": "unmatched-query"})
    assert response.context["platform_count"] == 0
    for entry in reference.entries().values():
        if entry["level"] not in {"PROCESS", "CATEGORY", "PROCESS_GROUP"}:
            continue
        response = client.get(reverse("management:process-reference-detail", args=[entry["key"]]))
        assert response.status_code == 200, entry["key"]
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
    assert not ITProcess.objects.exists()
    process, _ = adoption(actors[0], unit, key)
    response = client.get(reverse("management:process-detail", args=[process.pk]))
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


def test_improvement_starts_from_frozen_reference_and_approved_baseline(actors, unit):
    process, _ = adoption(actors[0], unit)
    cycle = start(actors[0], process)
    revision = cycle.revisions.get()
    assert revision.state == "DRAFT" and revision.purpose == "AS_IS"
    # The reference keeps its ids; its copy in the model is coded from the process sequence.
    assert revision.xml == bpmn_ids.assign(process.reference_snapshot["xml"], counter=1, known=set())[0]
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
    # This checks the complete adopted catalog; intermediate task history is irrelevant.
    with deferred_responsibility_sync(actors[0]):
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
    content = response.content.decode()
    assert expected in content
    # The catalog keeps its English source; readers get its text in their language.
    source = reference.get("task-execution-assign-claim")
    translated = reference.localized(source)
    for field in ("name", "instructions"):
        assert translated[field] != source[field]
        assert escape(translated[field]) in content


@pytest.mark.locale("pt-br")
def test_reference_diagram_labels_are_translated():
    xml = reference.localized(reference.snapshot("guiding-documents"))["xml"]
    assert 'name="Prepare source and content"' not in xml
    names = {
        html.unescape(name)
        for key, entry in reference.entries().items()
        if entry["level"] in {"PROCESS", "ACTIVITY"}
        for name in re.findall(r'\bname="([^"]*)"', reference.diagram(key))
    }
    untranslated = {name for name in names if pgettext(reference.TRANSLATION_CONTEXT, name) == name}
    # Proper nouns and words spelled the same in pt-BR; extend only with such names.
    assert untranslated <= {"iGovManager", "API", "Editor", "Executor"}
    # Every diagram label reaches makemessages, and downloads keep the canonical English BPMN.
    assert names <= set(reference.display_strings())
    assert 'name="Prepare source and content"' in reference.diagram("guiding-documents")


@pytest.mark.locale("pt-br")
def test_every_reference_text_reads_in_the_reader_language():
    # Pages read rules, tasks and labels with the "process reference" context; a catalog text
    # translated only without that context still shows in English.
    untranslated = {
        text for text in reference.display_strings() if pgettext(reference.TRANSLATION_CONTEXT, text) == text
    }
    assert untranslated <= {"iGovManager", "Editor", "Executor"}


def test_process_adopted_from_a_dropped_reference_keeps_its_snapshot_without_a_dead_link(
    client, actors, unit
):
    process, _ = adoption(actors[0], unit)
    # A reference dropped from the catalog after adoption, such as the former platform-mechanics processes.
    ITProcess.objects.filter(pk=process.pk).update(reference_key="imports-exports")
    client.force_login(actors[0])
    response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert response.status_code == 200
    assert response.context["reference_document"]
    assert (
        reverse("management:process-reference-detail", args=["imports-exports"])
        not in response.content.decode()
    )
