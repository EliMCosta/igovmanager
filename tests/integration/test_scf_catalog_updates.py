"""End-to-end tests for SCF catalog updates, logical active edition UX, and low-friction adoption."""

from __future__ import annotations

import json
import sys
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from openpyxl import Workbook

from compliance.forms import BaselineCreateForm
from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceProgram,
    ControlCadence,
    ControlTest,
    ControlTestRevision,
    ExecutionMode,
    RequirementClass,
    SCFCatalogRelease,
    SCFReferenceEdition,
    SCFRiskCatalogEntry,
)
from compliance.reference_data import extract_scf_edition as extractor
from compliance.reference_data.extract_scf_edition import (
    SOURCE_REPOSITORY,
    extract_edition,
    summarize_bundle_diff,
)
from compliance.scf_versioning import parse_scf_version
from compliance.services.procedures import approval_context, approved_procedure, procedure_requires_rereview
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    baseline_diff,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.scf_loader import (
    active_reference_edition,
    active_scf_release,
    available_bundled_editions,
    check_scf_catalogs,
    sync_scf_edition,
)
from compliance.services.scf_references import _stored_bundle, bundle, edition_bundle, entry_controls
from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent, Role, RoleAssignment
from governance.forms import GuidingDocumentRevisionForm
from governance.models import (
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
)
from governance.services.guiding_documents import (
    approve_revision,
    create_revision,
    submit_revision,
)
from tests.support.compliance import approve_test, plan_execution


def _build_scf_workbook(
    path: Path,
    *,
    version: str,
    controls: list[dict],
    risks: list[tuple[str, str, str, str]] = (
        ("Access Control", "R-AC-1", "Unauthorized access", "Access without authorization."),
    ),
    threats: list[tuple[str, str, str, str]] = (
        ("Natural Threat", "NT-1", "Extreme weather", "Severe weather disruption."),
    ),
) -> Path:
    """Create a minimal structurally valid official SCF Excel workbook."""
    wb = Workbook()
    ws_risks = wb.active
    ws_risks.title = "Risk Catalog"
    ws_risks.append(
        [
            "Risk Grouping",
            "Risk #",
            "Old Risk #",
            "Risk",
            "Risk Description",
            "NIST CSF Function",
            "Pre-Tax Income",
            "Total Assets",
            "Total Equity",
            "Total Revenue",
        ]
    )
    for group, code, title, desc in risks:
        ws_risks.append([group, code, "", title, desc, "Protect", "Unknown", "Unknown", "Unknown", "Unknown"])

    ws_threats = wb.create_sheet("Threat Catalog")
    ws_threats.append(
        [
            "Threat Grouping",
            "Threat #",
            "Threat",
            "Threat Description",
            "Pre-Tax Income",
            "Total Assets",
            "Total Equity",
            "Total Revenue",
        ]
    )
    for group, code, title, desc in threats:
        ws_threats.append([group, code, title, desc, "Unknown", "Unknown", "Unknown", "Unknown"])

    ws_scf = wb.create_sheet(f"SCF {version}")
    headers = [
        "SCF Domain",
        "SCF Control",
        "SCF #",
        "Secure Controls Framework (SCF) Control Description",
        "Conformity Validation Cadence",
        "Evidence Request List (ERL) #",
        "SCF Control Question",
        "Relative Control Weighting",
        "PPTDF Applicability",
        "NIST CSF Function Grouping",
        "Possible Solutions & Considerations - Micro-Small Business",
        "Possible Solutions & Considerations - Small Business",
        "Possible Solutions & Considerations - Medium Business",
        "Possible Solutions & Considerations - Large Business",
        "Possible Solutions & Considerations - Enterprise",
        "SCRM Focus - Tier 1 Strategic",
        "SCRM Focus - Tier 2 Operational",
        "SCRM Focus - Tier 3 Tactical",
        "SCR-CMM Level 0",
        "SCR-CMM Level 1",
        "SCR-CMM Level 2",
        "SCR-CMM Level 3",
        "SCR-CMM Level 4",
        "SCR-CMM Level 5",
        "SCF Community Derived",
        "SCF Profile Example",
        "ISO 27001\nInternational standard",
        "Minimum Security Requirements",
        "Risk Threat Summary",
        "Control Threat Summary",
        *(f"Risk\n{r[1]}" for r in risks),
        *(f"Threat\n{t[1]}" for t in threats),
        f"Errata {version}",
    ]
    ws_scf.append(headers)

    ws_ao = wb.create_sheet(f"Assessment Objectives {version}")
    ws_ao.append(
        [
            "SCF #",
            "SCF AO #",
            "SCF Assessment Objective",
            "Reciprocal Objectives",
            "Parameters",
            "Applicability",
            "Rigor",
            "Origins",
            "Notes",
            "Legacy Control",
            "CMMC L1",
            "NIST 800-53A",
            "NIST 800-171A",
            "NIST 800-171A R3",
            "NIST 800-172A",
        ]
    )

    for ctrl in controls:
        row = [
            ctrl.get("domain", "Governance"),
            ctrl["title"],
            ctrl["code"],
            ctrl["description"],
            ctrl.get("cadence", "Annual"),
            ctrl.get("erl", "ERL-01"),
            ctrl.get("question", "Is the control implemented?"),
            str(ctrl.get("weight", 5)),
            "People",
            "Govern",
            "Micro",
            "Small",
            "Medium",
            "Large",
            "Enterprise",
            "x",
            "",
            "",
            "L0",
            "L1",
            "L2",
            "L3",
            "L4",
            "L5",
            "SCF-C",
            "P-01",
            ctrl.get("iso_mapping", "A.5.1"),
            "",
            "\n".join(r[1] for r in risks),
            "\n".join(t[1] for t in threats),
            *(ctrl.get("risk_rating", "Likely") for _ in risks),
            *(ctrl.get("threat_rating", "Possible") for _ in threats),
            ctrl.get("errata", ""),
        ]
        ws_scf.append(row)
        for ao_code, ao_statement in ctrl.get(
            "objectives", [(f"{ctrl['code']}_A01", f"Verify {ctrl['code']}.")]
        ):
            ws_ao.append([ctrl["code"], ao_code, ao_statement] + [None] * 12)

    wb.save(path)
    wb.close()
    return path


def _sample_controls_2026_4() -> list[dict]:
    """Synthetic 2026.4 controls exercising unchanged, metadata-only, requirement-changed, deprecated, and new."""
    return [
        {
            "code": "GOV-01",
            "title": "Cybersecurity & Data Protection Governance Program",
            "description": "Mechanisms exist to facilitate the implementation of cybersecurity controls.",
            "objectives": [("GOV-01_A01", "Governance program is documented.")],
        },
        {
            "code": "GOV-02",
            "title": "Publishing Cybersecurity Policies",
            "description": "Mechanisms exist to publish cybersecurity policies.",
            "iso_mapping": "A.5.1\nA.5.2\nA.5.99",  # metadata/mapping change only
            "errata": "Added ISO mapping",
            "objectives": [("GOV-02_A01", "Policies are published.")],
        },
        {
            "code": "GOV-03",
            "title": "Periodic Review of Policies",
            "description": "Mechanisms exist to review policies annually.",
            "objectives": [
                ("GOV-03_A01", "Policies are reviewed semi-annually with board sign-off.")
            ],  # AO changed
        },
        {
            "code": "GOV-04",
            "title": "Governance Oversight",
            "description": "Mechanisms exist to provide governance oversight.",
            "objectives": [("GOV-04_A01", "Oversight is performed.")],
        },
        {
            "code": "GOV-05",
            "title": "Legacy Control",
            "description": "[Deprecated] Replaced by GOV-06.",
            "objectives": [("GOV-05_A01", "Deprecated objective.")],
        },
        {
            "code": "GOV-06",
            "title": "New AI Governance Control",
            "description": "Mechanisms exist to govern AI models.",
            "objectives": [("GOV-06_A01", "AI inventory is maintained.")],
        },
    ]


def test_extract_scf_edition_and_diff_summary(tmp_path):
    base_controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity & Data Protection Governance Program",
            "description": "Mechanisms exist to facilitate the implementation of cybersecurity controls.",
            "objectives": [("GOV-01_A01", "Governance program is documented.")],
        },
        {
            "code": "GOV-02",
            "title": "Publishing Cybersecurity Policies",
            "description": "Mechanisms exist to publish cybersecurity policies.",
            "iso_mapping": "A.5.1",
            "objectives": [("GOV-02_A01", "Policies are published.")],
        },
        {
            "code": "GOV-03",
            "title": "Periodic Review of Policies",
            "description": "Mechanisms exist to review policies annually.",
            "objectives": [("GOV-03_A01", "Policies are reviewed annually.")],
        },
        {
            "code": "GOV-05",
            "title": "Legacy Control",
            "description": "Mechanisms exist for legacy governance.",
            "objectives": [("GOV-05_A01", "Legacy objective.")],
        },
        {
            "code": "GOV-99",
            "title": "Removed Control",
            "description": "To be removed.",
            "objectives": [("GOV-99_A01", "Removed objective.")],
        },
    ]
    wb_old = _build_scf_workbook(tmp_path / "scf-2026-3.xlsx", version="2026.3", controls=base_controls)
    wb_new = _build_scf_workbook(
        tmp_path / "scf-2026-4.xlsx", version="2026.4", controls=_sample_controls_2026_4()
    )

    extract_edition(wb_old, output_dir=tmp_path / "2026.3")
    manifest, _, _, new_controls, _ = extract_edition(wb_new, output_dir=tmp_path / "2026.4")

    assert manifest["schema_version"] == 2
    assert manifest["version"] == "2026.4"
    assert (manifest["version_year"], manifest["version_minor"]) == (2026, 4)
    assert manifest["source_repository"] == SOURCE_REPOSITORY
    assert manifest["counts"]["controls"] == 6
    assert manifest["counts"]["assessment_objectives"] == 6
    assert not (tmp_path / "2026.4" / "source.xlsx").exists()  # omitted by default for lean bundles

    diff = summarize_bundle_diff(tmp_path / "2026.3", new_controls)
    assert diff["unchanged"] == ["GOV-01"]
    assert diff["metadata_only_changed"] == ["GOV-02"]
    assert set(diff["requirement_changed"]) == {"GOV-03", "GOV-05"}
    assert diff["newly_deprecated"] == ["GOV-05"]
    assert diff["removed"] == ["GOV-99"]
    assert diff["added"] == ["GOV-04", "GOV-06"]


def test_semantic_version_ordering_handles_double_digit_minors(tmp_path):
    for ver in ("2026.3", "2026.10", "2026.4", "2025.4"):
        (tmp_path / ver).mkdir()
        (tmp_path / ver / "manifest.json").write_text(json.dumps({"version": ver}))
    assert available_bundled_editions(root=tmp_path) == ["2026.10", "2026.4", "2026.3", "2025.4"]
    assert parse_scf_version("2026.10") > parse_scf_version("2026.4") > parse_scf_version("2026.3")


@pytest.mark.parametrize("extra_args", [[], ["--version", "2026.4"], ["--output", "existing"]])
def test_extract_command_preserves_existing_edition(tmp_path, monkeypatch, extra_args):
    edition = tmp_path / ("existing" if "--output" in extra_args else "2026.4")
    edition.mkdir()
    workbook = _build_scf_workbook(
        edition / "source.xlsx", version="2026.4", controls=_sample_controls_2026_4()
    )
    manifest = edition / "manifest.json"
    manifest.write_text("original manifest")
    original = workbook.read_bytes()
    monkeypatch.setattr(extractor, "__file__", str(tmp_path / "extract_scf_edition.py"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["extract_scf_edition", str(workbook), *extra_args])

    with pytest.raises(SystemExit, match="2"):
        extractor.main()

    assert workbook.read_bytes() == original
    assert manifest.read_text() == "original manifest"
    assert list(tmp_path.iterdir()) == [edition]


@pytest.mark.django_db
def test_sync_scf_edition_idempotent_self_contained_and_tamper_safe(tmp_path):
    wb = _build_scf_workbook(
        tmp_path / "scf-2026-4.xlsx", version="2026.4", controls=_sample_controls_2026_4()
    )
    bundle_dir = tmp_path / "2026.4"
    extract_edition(wb, output_dir=bundle_dir)

    result = sync_scf_edition("2026.4", root=tmp_path)
    assert result["status"] == "installed"
    assert SCFCatalogRelease.objects.filter(is_builtin=True, version="2026.3").exists()
    assert SCFCatalogRelease.objects.filter(is_builtin=True, version="2026.4").exists()
    assert active_scf_release().version == "2026.4"
    assert active_reference_edition().version == "2026.4"
    assert AuditEvent.objects.filter(action="SCF_CATALOG_EDITION_INSTALLED").exists()
    chain = verify_chain()

    # Re-running sync is idempotent and does not append duplicate audit events.
    second = sync_scf_edition("2026.4", root=tmp_path)
    assert second["status"] == "unchanged"
    assert verify_chain()["head_hash"] == chain["head_hash"]

    # Self-contained DB payloads work even if disk bundle is removed.
    edition_2026_4 = SCFReferenceEdition.objects.get(version="2026.4")
    assert edition_2026_4.catalog_payload and edition_2026_4.matrix_payload
    for child in bundle_dir.iterdir():
        child.unlink()
    bundle_dir.rmdir()
    _stored_bundle.cache_clear()
    bundle.cache_clear()
    _, catalog, matrix, _ = edition_bundle(edition_2026_4)
    assert catalog["version"] == "2026.4"
    assert "GOV-01" in matrix["R-AC-1"]["Likely"]
    risk = SCFRiskCatalogEntry.objects.get(edition=edition_2026_4, code="R-AC-1")
    assert any(row["code"] == "GOV-01" for row in entry_controls(risk))

    # Tampered bundle fails closed before any DB writes.
    wb_bad = _build_scf_workbook(
        tmp_path / "scf-2026-5.xlsx", version="2026.5", controls=_sample_controls_2026_4()
    )
    extract_edition(wb_bad, output_dir=tmp_path / "2026.5")
    (tmp_path / "2026.5" / "controls.json.gz").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash mismatch"):
        sync_scf_edition("2026.5", root=tmp_path)
    assert not SCFCatalogRelease.objects.filter(version="2026.5").exists()


@pytest.mark.django_db
def test_logical_active_edition_ux_defaults_and_no_duplicate_risks(tmp_path, client, user_factory, unit):
    wb = _build_scf_workbook(
        tmp_path / "scf-2026-4.xlsx", version="2026.4", controls=_sample_controls_2026_4()
    )
    extract_edition(wb, output_dir=tmp_path / "2026.4")
    sync_scf_edition("2026.4", root=tmp_path)

    release_old = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    release_new = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=manager, role=Role.COMPLIANCE_MANAGER)
    client.force_login(manager)

    # Risk catalog defaults to active edition (2026.4) without duplicating 2026.3 rows.
    resp_default = client.get(reverse("management:scf-reference-list"))
    assert resp_default.status_code == 200
    assert resp_default.context["selected_edition"] == "2026.4"
    assert resp_default.context["page"].paginator.count == 1
    assert all(row.edition.version == "2026.4" for row in resp_default.context["page"])

    # Historical edition remains explicitly filterable.
    resp_old = client.get(reverse("management:scf-reference-list") + "?edition=2026.3")
    assert resp_old.status_code == 200
    assert resp_old.context["page"].paginator.count == 65
    assert all(row.edition.version == "2026.3" for row in resp_old.context["page"])

    # Explicit "all" shows both editions.
    resp_all = client.get(reverse("management:scf-reference-list") + "?edition=all")
    assert resp_all.status_code == 200
    assert resp_all.context["page"].paginator.count == 66

    # Catalog list orders 2026.4 first as Current and marks 2026.3 as Historical.
    resp_cat = client.get(reverse("compliance:catalog-list"))
    assert resp_cat.status_code == 200
    listed = list(resp_cat.context["releases"])
    assert listed[0].pk == release_new.pk
    assert resp_cat.context["active_release"].pk == release_new.pk

    # Forms default to active edition (2026.4) for new baselines & guiding documents.
    program = ComplianceProgram.objects.create(code="ORG-01", name="Org Compliance")
    baseline_form = BaselineCreateForm(program=program)
    assert baseline_form.fields["release"].initial == release_new.pk

    doc = GuidingDocument.objects.create(
        code="POL-01",
        kind=GuidingDocumentKind.POLICY,
        owner=manager,
    )
    doc_form = GuidingDocumentRevisionForm(instance=GuidingDocumentRevision(document=doc))
    assert doc_form.initial["catalog_release"] == release_new.pk

    # Program running on 2026.3 shows non-blocking banner about 2026.4 availability.
    baseline_old = BaselineRevision.objects.create(
        program=program, release=release_old, revision=1, created_by=manager, semver="1.0.0"
    )
    BaselineDirectControl.objects.create(
        baseline=baseline_old, control=release_old.controls.get(code="GOV-01")
    )
    rebuild_baseline_controls(baseline_old)
    pc = baseline_old.controls.get()
    pc.owner = manager
    pc.target_maturity = 3
    pc.cadence = ControlCadence.ANNUAL
    pc.execution_mode = ExecutionMode.LOCAL
    pc.save()
    plan_execution(baseline=baseline_old)
    activate_baseline(baseline_old, manager)

    resp_prog = client.get(reverse("compliance:program-detail", args=[program.pk]))
    assert resp_prog.status_code == 200
    assert resp_prog.context["newer_catalog_release"].pk == release_new.pk
    assert "SCF 2026.4" in resp_prog.text


@pytest.mark.django_db
def test_low_friction_upgrade_normative_remap_auto_adopt_and_procedure_reuse(
    tmp_path, client, user_factory, unit
):
    # Create two controlled built-in editions (2026.4 -> 2026.5) with known deltas.
    controls_v1 = [
        {
            "code": "GOV-01",
            "title": "Governance Program",
            "description": "Maintain governance program.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        },
        {
            "code": "GOV-02",
            "title": "Policy Publication",
            "description": "Publish policies.",
            "iso_mapping": "A.5.1",
            "objectives": [("GOV-02_A01", "Policies are published.")],
        },
        {
            "code": "GOV-03",
            "title": "Policy Review",
            "description": "Review policies annually.",
            "objectives": [("GOV-03_A01", "Policies are reviewed annually.")],
        },
        {
            "code": "GOV-04",
            "title": "Governance Oversight",
            "description": "Provide governance oversight.",
            "objectives": [("GOV-04_A01", "Oversight is performed.")],
        },
        {
            "code": "GOV-05",
            "title": "Legacy Control",
            "description": "Legacy governance mechanism.",
            "objectives": [("GOV-05_A01", "Legacy objective.")],
        },
    ]
    controls_v2 = [
        controls_v1[0],  # GOV-01: identical
        {
            **controls_v1[1],
            "iso_mapping": "A.5.1\nA.5.99",  # GOV-02: mapping/errata only (same requirement_hash)
            "errata": "Added external mapping",
        },
        {
            **controls_v1[2],
            "objectives": [("GOV-03_A01", "Policies are reviewed semi-annually.")],  # GOV-03: AO changed
        },
        controls_v1[3],  # GOV-04: unchanged control, but its normative URL will change
        {
            **controls_v1[4],
            "description": "[Deprecated] Replaced by GOV-06.",  # GOV-05: deprecated
        },
    ]
    extract_edition(
        _build_scf_workbook(tmp_path / "v4.xlsx", version="2026.4", controls=controls_v1),
        output_dir=tmp_path / "2026.4",
    )
    extract_edition(
        _build_scf_workbook(tmp_path / "v5.xlsx", version="2026.5", controls=controls_v2),
        output_dir=tmp_path / "2026.5",
    )
    sync_scf_edition("2026.4", root=tmp_path)
    rel_v4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")

    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    RoleAssignment.objects.create(user=manager, role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    RoleAssignment.objects.create(user=reviewer, role=Role.GOVERNANCE_MANAGER)

    # Create two approved normatives on 2026.4.
    doc_stable = GuidingDocument.objects.create(code="NORM-1", kind=GuidingDocumentKind.POLICY, owner=manager)
    rev_stable_1 = create_revision(
        GuidingDocumentRevision(
            document=doc_stable,
            title="Security Policy",
            summary="Core policy",
            issuer="Board",
            reference="POL-001",
            catalog_release=rel_v4,
            semver="1.0.0",
        ),
        manager,
        controls=list(rel_v4.controls.filter(code__in=["GOV-01", "GOV-02", "GOV-03"])),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/pol-001",
    )
    submit_revision(rev_stable_1, manager, reviewer)
    approve_revision(rev_stable_1, reviewer)

    doc_changed_url = GuidingDocument.objects.create(
        code="NORM-2", kind=GuidingDocumentKind.POLICY, owner=manager
    )
    rev_url_1 = create_revision(
        GuidingDocumentRevision(
            document=doc_changed_url,
            title="Oversight Norm",
            summary="Oversight policy",
            issuer="Board",
            reference="POL-002",
            catalog_release=rel_v4,
            semver="1.0.0",
        ),
        manager,
        controls=[rel_v4.controls.get(code="GOV-04")],
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/pol-002-v1",
    )
    submit_revision(rev_url_1, manager, reviewer)
    approve_revision(rev_url_1, reviewer)

    # Build active baseline on 2026.4 with both normatives + direct control GOV-05.
    program = ComplianceProgram.objects.create(code="ORG-UPG", name="Upgrade Program")
    baseline_v4, _ = create_next_baseline(program, rel_v4, manager, semver="1.0.0")
    add_normative_requirement(
        baseline_v4,
        rev_stable_1,
        classification=RequirementClass.MCR,
        rationale="Mandatory policy",
    )
    add_normative_requirement(
        baseline_v4,
        rev_url_1,
        classification=RequirementClass.MCR,
        rationale="Oversight policy",
    )
    BaselineDirectControl.objects.create(
        baseline=baseline_v4, control=rel_v4.controls.get(code="GOV-05"), rationale="Direct"
    )
    rebuild_baseline_controls(baseline_v4)
    for pc in baseline_v4.controls.all():
        pc.owner = manager
        pc.target_maturity = 3
        pc.cadence = ControlCadence.ANNUAL
        pc.execution_mode = ExecutionMode.LOCAL
        pc.save()
    plan_execution(baseline=baseline_v4)
    activate_baseline(baseline_v4, manager)

    # Approve a test procedure for GOV-01..GOV-04.
    tests_v4: dict[str, ControlTest] = {}
    for code in ("GOV-01", "GOV-02", "GOV-03", "GOV-04"):
        pc = baseline_v4.controls.get(control__code=code)
        test = ControlTest.objects.create(
            program_control=pc,
            name=f"Check {code}",
            objective=f"Verify {code}",
            procedure=f"Inspect {code}",
            expected_result="Documented evidence exists.",
        )
        approve_test(test)
        tests_v4[code] = test

    # Simulate GOV-01 having been approved under legacy approval_context v3 prior to this upgrade.
    gov01_rev = tests_v4["GOV-01"].approved_revision
    v3_ctx = approval_context(tests_v4["GOV-01"], content=gov01_rev, version=3)
    ControlTestRevision.objects.filter(pk=gov01_rev.pk).update(approval_context=v3_ctx)

    # Now install 2026.5!
    sync_scf_edition("2026.5", root=tmp_path)
    rel_v5 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.5")

    # Verify the guiding document UI exposes "Prepare revision for SCF 2026.5" and pre-maps controls.
    client.force_login(manager)
    doc_detail = client.get(reverse("management:guiding-document-detail", args=[doc_stable.pk]))
    assert doc_detail.status_code == 200
    assert doc_detail.context["upgrade_catalog_release"].pk == rel_v5.pk

    prep_url = (
        reverse("management:guiding-document-revision-create", args=[doc_stable.pk])
        + f"?target_release={rel_v5.pk}"
    )
    prep_resp = client.get(prep_url)
    assert prep_resp.status_code == 200
    form = prep_resp.context["form"]
    assert form.initial["catalog_release"].pk == rel_v5.pk
    assert sorted(ctrl.code for ctrl in form.initial["controls"]) == ["GOV-01", "GOV-02", "GOV-03"]

    # Approve 2026.5 revisions for both normatives, including changed scope at the same URL.
    rev_stable_2 = create_revision(
        GuidingDocumentRevision(
            document=doc_stable,
            title="Security Policy",
            summary="Core policy",
            issuer="Board",
            reference="POL-001",
            catalog_release=rel_v5,
            semver="1.1.0",
        ),
        manager,
        controls=list(rel_v5.controls.filter(code__in=["GOV-01", "GOV-02", "GOV-03"])),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/pol-001",
    )
    submit_revision(rev_stable_2, manager, reviewer)
    approve_revision(rev_stable_2, reviewer)

    rev_url_2 = create_revision(
        GuidingDocumentRevision(
            document=doc_changed_url,
            title="Oversight Norm",
            summary="Quarterly oversight of outsourced services",
            issuer="External regulator",
            reference="POL-002-R2",
            catalog_release=rel_v5,
            semver="2.0.0",
        ),
        manager,
        controls=[rel_v5.controls.get(code="GOV-04")],
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/pol-002-v1",
    )
    submit_revision(rev_url_2, manager, reviewer)
    approve_revision(rev_url_2, reviewer)

    # Create next baseline on 2026.5!
    baseline_v5, warnings = create_next_baseline(program, rel_v5, manager, semver="2.0.0")

    # Both approved 2026.5 normatives were auto-adopted (not dropped!).
    adopted_source_ids = set(baseline_v5.requirements.values_list("source_revision_id", flat=True))
    assert adopted_source_ids == {rev_stable_2.pk, rev_url_2.pk}
    assert any("GOV-05" in w and "deprecated" in w.lower() for w in warnings)

    # Diff distinguishes substantive requirement changes from metadata-only changes.
    diff = baseline_diff(baseline_v5)
    assert diff["changed_metadata"] == ["GOV-02"]
    assert set(diff["changed_requirements"]) == {"GOV-03", "GOV-05"}

    # Procedure reuse checks:
    t_gov01 = baseline_v5.controls.get(control__code="GOV-01").tests.get()
    t_gov02 = baseline_v5.controls.get(control__code="GOV-02").tests.get()
    t_gov03 = baseline_v5.controls.get(control__code="GOV-03").tests.get()
    t_gov04 = baseline_v5.controls.get(control__code="GOV-04").tests.get()

    # GOV-01 (unchanged, legacy v3 approval) and GOV-02 (metadata-only) auto-reused!
    assert approved_procedure(t_gov01) is not None and not procedure_requires_rereview(t_gov01)
    assert approved_procedure(t_gov02) is not None and not procedure_requires_rereview(t_gov02)

    # GOV-03 (AO changed) and GOV-04 (normative scope changed) require independent review.
    assert approved_procedure(t_gov03) is None and procedure_requires_rereview(t_gov03)
    assert approved_procedure(t_gov04) is None and procedure_requires_rereview(t_gov04)


@pytest.mark.django_db
def test_sync_scf_catalogs_command_check():
    out = StringIO()
    call_command("sync_scf_catalogs", "--check", stdout=out)
    payload = json.loads(out.getvalue())
    assert payload["status"] == "ok"
    assert payload["database_checked"] is True
    assert "2026.3" in payload["editions"]
    assert check_scf_catalogs(offline=True) == []
    assert check_scf_catalogs(offline=False) == []

    with pytest.raises(CommandError, match="Use either --all or --edition"):
        call_command("sync_scf_catalogs", "--all", "--edition", "2026.3")
