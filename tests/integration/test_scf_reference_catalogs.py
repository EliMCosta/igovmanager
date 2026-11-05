"""Source parity, reference-only risk changes and the shared UI/API boundaries."""

import hashlib
import importlib
import json
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from django.utils.html import escape
from drf_spectacular.generators import SchemaGenerator
from openpyxl import load_workbook

from compliance.models import (
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
    SCFReferenceEdition,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.reference_data.extract_scf_catalog import encode, extract
from compliance.services.scf_references import (
    RATINGS,
    ROOT,
    bundle,
    control_references,
    edition_bundle,
    entry_controls,
    link_controls,
)
from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent, ModuleConfiguration, Role
from core.module_access import ModuleAvailability
from governance.services.risks import record_risk_snapshot
from tests.support.access_tokens import mcp_key, rpc, tool_request
from tests.support.risk_governance import create_risk, risk_payload

API = "/api/v1/management/risks/catalog/"


def test_entire_bundled_source_is_reproducible_and_preserves_every_cell():
    root = ROOT / "2026.3"
    manifest, catalog, matrix, inverse = bundle("2026.3")
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
    regenerated, ratings = extract(root / "source.xlsx")
    assert encode(regenerated) == (root / "catalog.json").read_bytes()
    assert encode(ratings) == (root / "matrix.json").read_bytes()
    assert [len(catalog[k]) for k in ("risks", "threats")] == [65, 45]
    assert len(inverse) == 1591
    assert sum(len(v) for v in inverse.values()) == 175010
    book = load_workbook(root / "source.xlsx", read_only=True, data_only=True)
    try:
        for kind, sheet, title, description, offset in (
            ("risks", "Risk Catalog", 3, 4, 6),
            ("threats", "Threat Catalog", 2, 3, 4),
        ):
            rows = list(book[sheet].iter_rows(values_only=True))
            for entry in catalog[kind]:
                row = rows[entry["source_row"] - 1]
                assert (entry["code"], entry["title"], entry["description"]) == (
                    row[1],
                    row[title],
                    row[description],
                )
                # Every grouping must come from the closest non-empty source grouping.
                assert entry["grouping"] == next(
                    r[0] for r in reversed(rows[7 : entry["source_row"]]) if r[0]
                )
                assert list(entry["materiality"].values()) != []
                assert set(entry["materiality"].values()) == set(row[offset : offset + 4]) == {"Unknown"}
                if kind == "risks":
                    assert entry["old_code"] == (row[2] or "")
                    assert entry["nist_function"] == row[5]
        rows = book["SCF 2026.3"].iter_rows(values_only=True)
        headers = next(rows)
        columns = {
            i: h.splitlines()[-1]
            for i, h in enumerate(headers)
            if isinstance(h, str) and h.startswith(("Risk\nR-", "Threat\nNT-", "Threat\nMT-"))
        }
        assert len(columns) == 110
        for row in rows:
            if not row[2]:
                continue
            assert catalog["controls"][row[2]] == row[1]
            for index, code in columns.items():
                assert inverse[row[2]][code] == row[index]
    finally:
        book.close()


@pytest.mark.django_db
def test_seed_is_idempotent_and_published_editions_are_immutable():
    assert SCFRiskCatalogEntry.objects.count() == 65
    assert SCFThreatCatalogEntry.objects.count() == 45
    before = list(SCFRiskCatalogEntry.objects.values())
    seed = importlib.import_module("compliance.migrations.0006_seed_scf_reference_2026_3").seed
    seed(apps, SimpleNamespace(connection=connection))
    assert list(SCFRiskCatalogEntry.objects.values()) == before
    for entry in (
        SCFReferenceEdition.objects.get(),
        SCFRiskCatalogEntry.objects.first(),
        SCFThreatCatalogEntry.objects.first(),
    ):
        with pytest.raises(ValidationError):
            entry.save()
        with pytest.raises(ValidationError):
            entry.delete()
    edition = SCFReferenceEdition.objects.get()
    edition.matrix_hash = "0" * 64
    with pytest.raises(ImproperlyConfigured):
        edition_bundle(edition)


@pytest.mark.django_db
def test_catalog_pages_and_api_work_without_imported_controls(client, user_factory, unit):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(actor)
    assert not SCFCatalogRelease.objects.filter(is_builtin=False).exists()
    for kind, count in (("risks", 65), ("threats", 45)):
        result = client.get(API + kind + "/")
        assert result.status_code == 200, result.content
        assert result.json()["count"] == count
        assert result.json()["results"][0]["source"]["license"] == "CC BY-ND 4.0"
        page = client.get(reverse("management:scf-reference-kind-list", args=[kind]))
        assert page.status_code == 200
        assert client.post(reverse("management:scf-reference-kind-list", args=[kind]), {}).status_code == 405
        entry = result.json()["results"][0]
        detail = client.get(reverse("management:scf-reference-detail", args=[kind, entry["id"]]))
        assert detail.status_code == 200
        assert escape(entry["title"]) in detail.text
        controls = client.get(API + f"{kind}/{entry['id']}/controls/").json()
        assert controls["count"] == 1591
        assert all(r["control_id"] and r["url"] for r in controls["results"])
        for rating in RATINGS:
            filtered = client.get(API + f"{kind}/{entry['id']}/controls/", {"likelihood": rating})
            assert filtered.status_code == 200
            assert all(row["likelihood"] == rating for row in filtered.json()["results"])
        assert client.get(API + kind + "/", {"q": "zz-no-such-reference"}).json()["count"] == 0
        assert client.get(API + kind + "/", {"edition": "2026.2"}).json()["count"] == 0
        assert (
            client.get(API + f"{kind}/{entry['id']}/controls/", {"likelihood": "invented"}).status_code == 400
        )
        assert client.post(API + kind + "/", {}).status_code == 405
        assert (
            client.patch(
                API + f"{kind}/{entry['id']}/",
                json.dumps({"title": "changed"}),
                content_type="application/json",
            ).status_code
            == 405
        )
        assert client.delete(API + f"{kind}/{entry['id']}/").status_code == 405


@pytest.mark.django_db
def test_risk_reference_web_and_api_updates_preserve_assessment(client, user_factory, unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)
    source_risk = SCFRiskCatalogEntry.objects.first()
    threat = SCFThreatCatalogEntry.objects.first()
    client.force_login(owner)
    before = {key: getattr(risk, key) for key in ("probability", "impact", "response", "treatment_plan")}
    assessments = risk.assessments.count()
    url = reverse("management:risk-edit", args=[risk.pk])
    result = client.post(
        url,
        risk_payload(
            risk,
            next_review=risk.next_review.isoformat(),
            residual_probability=risk.residual_probability,
            residual_impact=risk.residual_impact,
            scf_risks=[source_risk.pk],
            scf_threats=[threat.pk],
        ),
    )
    assert result.status_code == 302, (
        result.context["form"].errors if result.status_code == 200 else result.content
    )
    risk.refresh_from_db()
    assert risk.assessments.count() == assessments
    assert {key: getattr(risk, key) for key in before} == before
    assert list(risk.scf_risks.all()) == [source_risk]
    assert list(risk.scf_threats.all()) == [threat]
    events = AuditEvent.objects.filter(object_id=str(risk.pk), action="M2M_ADD")
    assert events.filter(actor=owner, metadata__related_model="compliance.scfriskcatalogentry").exists()
    detail = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert detail.status_code == 200
    assert escape(source_risk.title) in detail.text
    api = f"/api/v1/management/risks/{risk.pk}/"
    assert client.get(api).json()["scf_risk_ids"] == [str(source_risk.pk)]
    assert (
        client.patch(
            api, json.dumps({"observations": "reference-only change"}), content_type="application/json"
        ).status_code
        == 200
    )
    assert risk.scf_risks.count() == 1
    # Wrong-type IDs and partially invalid changes roll back both reference collections.
    assert (
        client.patch(
            api,
            json.dumps({"scf_risk_ids": [str(threat.pk)], "scf_threat_ids": []}),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert risk.scf_threats.count() == 1
    for _ in range(2):
        assert (
            client.patch(
                api, json.dumps({"scf_risk_ids": [str(source_risk.pk)] * 2}), content_type="application/json"
            ).status_code
            == 200
        )
        assert risk.scf_risks.count() == 1
    assert (
        client.patch(
            api, json.dumps({"scf_risk_ids": [], "scf_threat_ids": []}), content_type="application/json"
        ).status_code
        == 200
    )
    assert not risk.scf_risks.exists() and not risk.scf_threats.exists()
    assert risk.assessments.count() == assessments
    assert verify_chain()["status"] == "ok"


@pytest.mark.django_db
def test_new_risk_can_link_both_catalogs(client, user_factory, unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(owner)
    ref = SCFRiskCatalogEntry.objects.first()
    threat = SCFThreatCatalogEntry.objects.first()
    result = client.post(
        reverse("management:risk-create"),
        risk_payload(unit=unit.pk, owner=owner.pk, scf_risks=[ref.pk], scf_threats=[threat.pk]),
    )
    assert result.status_code == 302
    from governance.models import GovernanceRisk

    risk = GovernanceRisk.objects.get(code="R-WEB")
    assert list(risk.scf_risks.all()) == [ref]
    assert list(risk.scf_threats.all()) == [threat]
    assert risk.assessments.count() == 1


@pytest.mark.django_db
def test_links_require_matching_edition_and_control_and_preserve_imported_data(user_factory, unit):
    actor = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    request = RequestFactory().get("/")
    request.user = actor
    request.module_availability = ModuleAvailability()
    entry = SCFRiskCatalogEntry.objects.first()
    rows = entry_controls(entry)
    source = rows[0]
    for version, digest in (("2026.2", "a"), ("2026.3", "b")):
        release = SCFCatalogRelease.objects.create(
            version=version, source_hash=digest * 64, source_name="legacy.csv", imported_by=actor, summary={}
        )
        domain = SCFDomain.objects.create(release=release, code="GOV", name="Original")
        control = SCFControl.objects.create(
            release=release,
            domain=domain,
            code=source["code"],
            title="Original",
            description="Original",
            weight=5,
            content_hash="c" * 64,
        )
        original = SCFControl.objects.values().get(pk=control.pk)
        linked = link_controls([source], entry.edition, request)[0]
        assert (
            linked["control_id"]
            == SCFControl.objects.get(
                release__is_builtin=True, release__version=entry.edition.version, code=source["code"]
            ).pk
        )
        assert bool(control_references(control)) == (version == "2026.3")
        assert SCFControl.objects.values().get(pk=control.pk) == original
    request.module_availability = ModuleAvailability(["guiding_documents"])
    assert not link_controls([source], entry.edition, request)[0]["url"]


@pytest.mark.django_db
def test_read_write_and_disabled_module_boundaries(client, user_factory, unit, other_unit):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    risk = create_risk(other_unit, owner)
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(actor)
    assert client.patch(
        f"/api/v1/management/risks/{risk.pk}/",
        json.dumps({"scf_risk_ids": []}),
        content_type="application/json",
    ).status_code in (403, 404)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    assert client.get(API + "risks/").status_code == 200
    assert client.patch(
        f"/api/v1/management/risks/{risk.pk}/",
        json.dumps({"scf_risk_ids": []}),
        content_type="application/json",
    ).status_code in (403, 404)
    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(API + "risks/").status_code == 403
    assert client.get(reverse("management:scf-reference-list")).status_code == 403
    client.force_login(actor)
    ModuleConfiguration.objects.create(disabled_keys=["risks"])
    assert client.get(API + "risks/").status_code == 403
    assert client.get(reverse("management:scf-reference-list")).status_code == 403


@pytest.mark.django_db
def test_openapi_and_mcp_discover_and_read_catalogs(client, user_factory, unit):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    schema = SchemaGenerator().get_schema(public=True)
    assert API + "risks/" in schema["paths"]
    assert API + "threats/{id}/controls/" in schema["paths"]
    properties = schema["components"]["schemas"]["GovernanceRisk"]["properties"]
    assert properties["scf_risk_ids"]["type"] == "array"
    _, raw = mcp_key(actor)
    collections = rpc(client, raw, "tools/call", {"name": "list_collections", "arguments": {}})
    assert collections.status_code == 200
    assert "management/risks/catalog/risks" in collections.content.decode()
    status, result = tool_request(client, raw, "GET", "management/risks/catalog/threats")
    assert status == 200 and result["count"] == 45
    filtered = rpc(
        client,
        raw,
        "tools/call",
        {
            "name": "get",
            "arguments": {
                "path": f"management/risks/catalog/threats/{result['results'][0]['id']}/controls",
                "query": {"likelihood": "Unlikely"},
            },
        },
    )
    result = filtered.json()["result"]
    assert not result["isError"], result
    status, _, content = result["content"][0]["text"].partition("\n")
    assert status == "HTTP 200"
    assert all(row["likelihood"] == "Unlikely" for row in json.loads(content)["results"])
