"""End-to-end tests for UI .xlsx SCF imports, hardening, header mapping, and content-equal auto-copy."""

from __future__ import annotations

import io
import zipfile
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from compliance.models import (
    BaselineDirectControl,
    CatalogImportFormat,
    CatalogImportStatus,
    ComplianceProgram,
    ConformityResult,
    ControlCadence,
    ControlResponsibility,
    ControlTest,
    EquivalenceMatchKind,
    ExecutionMode,
    ObjectiveResult,
    RequirementClass,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControlEquivalence,
    SCFObjectiveEquivalence,
)
from compliance.services.assessment_objectives import previous_equivalent_objective_results
from compliance.services.dashboard import latest_approved_assessments
from compliance.services.procedures import approved_procedure, procedure_requires_rereview
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    create_next_baseline,
    prior_active_exceptions_for_draft,
    rebuild_baseline_controls,
)
from compliance.services.scf_loader import active_scf_release
from compliance.services.scf_xlsx_guard import validate_safe_xlsx
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    request_exception,
    start_campaign,
    submit_assessment,
)
from core.jobs import handlers, load_handlers
from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent, BackgroundJob, Role, RoleAssignment
from governance.models import (
    GovernanceRiskControl,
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
from tests.support.compliance import approve_test, evidence_file, plan_execution
from tests.support.risk_governance import create_risk
from tests.support.scf_workbooks import build_scf_workbook as _build_scf_workbook


def _xlsx_upload(path, name="scf-official.xlsx") -> SimpleUploadedFile:
    return SimpleUploadedFile(
        name,
        path.read_bytes(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def test_xlsx_guard_blocks_unsafe_archives():
    with pytest.raises(ValidationError, match="\\.xlsx"):
        validate_safe_xlsx(b"plain text", filename="catalog.csv")
    with pytest.raises(ValidationError, match="valid \\.xlsx"):
        validate_safe_xlsx(b"not a zip", filename="bad.xlsx")

    # Path traversal entry
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
        zf.writestr("../escape.xml", "<x/>")
    with pytest.raises(ValidationError, match="unsafe entry paths"):
        validate_safe_xlsx(buf.getvalue(), filename="traversal.xlsx")

    # XXE / DOCTYPE declaration inside XML
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<!DOCTYPE foo [<!ENTITY xxe 'boom'>]><workbook/>")
    with pytest.raises(ValidationError, match="DOCTYPE"):
        validate_safe_xlsx(buf.getvalue(), filename="xxe.xlsx")

    # Simulated zip bomb (high compression ratio on >1 MB member)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
        zf.writestr("xl/worksheets/sheet1.xml", b"A" * (2 * 1024 * 1024))
    with pytest.raises(ValidationError, match="compression ratio"):
        validate_safe_xlsx(buf.getvalue(), filename="bomb.xlsx")


@pytest.mark.django_db
def test_ui_xlsx_import_happy_path_single_global_admin_and_permissions(tmp_path, client, user_factory, unit):
    controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity Program",
            "description": "Maintain cybersecurity governance program.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        }
    ]
    wb_path = _build_scf_workbook(tmp_path / "scf-2026-4.xlsx", version="2026.4", controls=controls)

    # Unit-scoped manager and viewer cannot import catalogs.
    unit_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(unit_mgr)
    assert client.get(reverse("compliance:catalog-import-create")).status_code == 403
    assert (
        client.post(reverse("compliance:catalog-import-create"), {"file": _xlsx_upload(wb_path)}).status_code
        == 403
    )

    # Global governance manager uploads, validates, and confirms publication (same user permitted).
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(admin)
    resp_list = client.get(reverse("compliance:catalog-list"))
    assert resp_list.status_code == 200 and resp_list.context["can_import"] is True

    resp_up = client.post(
        reverse("compliance:catalog-import-create"),
        {"file": _xlsx_upload(wb_path, "scf-2026-4.xlsx")},
    )
    assert resp_up.status_code == 302
    batch = SCFCatalogImport.objects.get(import_format=CatalogImportFormat.XLSX)
    assert batch.status == CatalogImportStatus.UPLOADED
    assert BackgroundJob.objects.filter(job_type="compliance.catalog.validate_xlsx").exists()

    # Run validation job in worker.
    load_handlers()
    val_res = handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(batch.pk)})
    assert val_res["status"] == "VALIDATED"
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.VALIDATED
    assert batch.detected_version == "2026.4"
    assert batch.summary["controls"] == 1
    assert batch.staged_bundle

    # Detail page displays preview and confirm button.
    detail_resp = client.get(reverse("management:scf-import-detail", args=[batch.pk]))
    assert detail_resp.status_code == 200
    assert b"Confirm and publish edition" in detail_resp.content

    # Same global admin confirms publication.
    resp_confirm = client.post(reverse("compliance:catalog-import-confirm", args=[batch.pk]))
    assert resp_confirm.status_code == 302
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.PROCESSING
    assert batch.confirmed_by_id == admin.pk

    # Run installation job in worker.
    inst_res = handlers["compliance.catalog.install_xlsx"]({"batch_id": str(batch.pk)})
    assert inst_res["status"] == "COMPLETED"
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.COMPLETED
    assert batch.installed_release.version == "2026.4"
    assert batch.staged_bundle is None
    assert active_scf_release().version == "2026.4"
    assert AuditEvent.objects.filter(action="SCF_CATALOG_EDITION_IMPORTED").exists()
    assert verify_chain()["head_hash"]

    # A worker may recover the job after publication committed and before queue acknowledgement.
    install_job = BackgroundJob.objects.get(job_type="compliance.catalog.install_xlsx")
    replay = handlers[install_job.job_type](install_job.payload)
    assert replay == inst_res
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.COMPLETED
    assert not batch.error
    assert AuditEvent.objects.filter(action="SCF_CATALOG_EDITION_IMPORTED").count() == 1

    # Re-uploading identical workbook is rejected cleanly.
    resp_dup = client.post(
        reverse("compliance:catalog-import-create"),
        {"file": _xlsx_upload(wb_path, "scf-2026-4-copy.xlsx")},
    )
    assert resp_dup.status_code == 200
    assert b"already been installed" in resp_dup.content


@pytest.mark.django_db
def test_ui_xlsx_import_preserves_mapping_across_multiple_steps(tmp_path, client, user_factory):
    controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity Program",
            "description": "Maintain cybersecurity governance program.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        }
    ]
    wb_path = _build_scf_workbook(tmp_path / "scf-2026-4.xlsx", version="2026.4", controls=controls)
    # Simulate SCF Council renaming "Conformity Validation Cadence" -> "Validation Cadence".
    book = load_workbook(wb_path)
    ws = book["SCF 2026.4"]
    ws.title = "Controls"
    for col_idx in range(1, ws.max_column + 1):
        if ws.cell(1, col_idx).value == "Conformity Validation Cadence":
            ws.cell(1, col_idx).value = "Validation Cadence"
    book.save(wb_path)
    book.close()

    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(admin)
    resp = client.post(
        reverse("compliance:catalog-import-create"),
        {"file": _xlsx_upload(wb_path, "scf-2026-4-renamed.xlsx")},
    )
    assert resp.status_code == 302
    batch = SCFCatalogImport.objects.get(import_format=CatalogImportFormat.XLSX)

    load_handlers()
    val_res = handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(batch.pk)})
    assert val_res["status"] == "NEEDS_MAPPING"
    batch.refresh_from_db()
    assert [sheet["key"] for sheet in batch.summary["mapping_state"]["missing_sheets"]] == ["scf"]
    assert (
        client.post(
            reverse("compliance:catalog-import-map", args=[batch.pk]),
            {"sheet_scf": "Controls"},
        ).status_code
        == 302
    )
    assert (
        handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(batch.pk)})["status"] == "NEEDS_MAPPING"
    )
    batch.refresh_from_db()
    assert batch.summary["mapping_state"]["missing_columns"] == [
        {"key": "cadence", "label": "Conformity Validation Cadence"}
    ]

    # Detail page renders mapping form for only the renamed column.
    detail = client.get(reverse("management:scf-import-detail", args=[batch.pk]))
    assert detail.status_code == 200
    assert b"col_cadence" in detail.content and b"Validation Cadence" in detail.content

    # Submit header override and re-validate -> succeeds!
    map_resp = client.post(
        reverse("compliance:catalog-import-map", args=[batch.pk]),
        {"col_cadence": "Validation Cadence"},
    )
    assert map_resp.status_code == 302
    val_res_2 = handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(batch.pk)})
    assert val_res_2["status"] == "VALIDATED"

    client.post(reverse("compliance:catalog-import-confirm", args=[batch.pk]))
    inst_res = handlers["compliance.catalog.install_xlsx"]({"batch_id": str(batch.pk)})
    assert inst_res["status"] == "COMPLETED"
    assert SCFCatalogRelease.objects.filter(version="2026.4", is_builtin=True).exists()


@pytest.mark.django_db
def test_publication_requires_fresh_confirmation_when_predecessor_changes(tmp_path, client, user_factory):
    from compliance.reference_data.extract_scf_edition import extract_edition_bytes
    from compliance.services.scf_loader import install_verified_bundle

    def workbook(version, code):
        return _build_scf_workbook(
            tmp_path / f"{version}.xlsx",
            version=version,
            controls=[
                {
                    "code": code,
                    "title": "Policy review",
                    "description": "Review the policy.",
                    "objectives": [(f"{code}_A01", "The policy is current.")],
                }
            ],
        )

    install_verified_bundle(extract_edition_bytes(workbook("2026.4", "GOV-90").read_bytes()))
    newer = workbook("2026.6", "GOV-93")
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    client.post(reverse("compliance:catalog-import-create"), {"file": _xlsx_upload(newer)})
    batch = SCFCatalogImport.objects.get(import_format=CatalogImportFormat.XLSX)
    confirm_url = reverse("compliance:catalog-import-confirm", args=[batch.pk])
    load_handlers()
    validate = handlers["compliance.catalog.validate_xlsx"]
    publish = handlers["compliance.catalog.install_xlsx"]
    assert validate({"batch_id": str(batch.pk)})["status"] == "VALIDATED"
    batch.refresh_from_db()
    assert batch.diff["renamed_controls"][0]["old_code"] == "GOV-90"
    client.post(confirm_url)
    original_job = BackgroundJob.objects.get(job_type="compliance.catalog.install_xlsx")

    install_verified_bundle(extract_edition_bytes(workbook("2026.5", "GOV-92").read_bytes()))
    assert publish(original_job.payload)["status"] == "REVALIDATION_QUEUED"
    batch.refresh_from_db()
    assert batch.confirmed_at is None and batch.staged_bundle is None
    assert not SCFCatalogRelease.objects.filter(version="2026.6").exists()

    assert validate({"batch_id": str(batch.pk)})["status"] == "VALIDATED"
    batch.refresh_from_db()
    assert batch.diff["from_version"] == "2026.5"
    assert batch.diff["renamed_controls"][0]["old_code"] == "GOV-92"
    client.post(confirm_url)
    new_job = BackgroundJob.objects.filter(job_type=original_job.job_type).exclude(pk=original_job.pk).get()
    assert publish(original_job.payload)["status"] == "IGNORED"
    assert publish(new_job.payload)["status"] == "COMPLETED"
    assert SCFControlEquivalence.objects.filter(
        source_control__code="GOV-92", target_control__code="GOV-93", content_equal=True
    ).exists()


@pytest.mark.django_db
def test_content_equal_auto_copy_across_renamed_control_and_renumbered_aos(
    tmp_path, client, user_factory, unit
):
    controls_v4 = [
        {
            "code": "GOV-05",
            "title": "AI Governance Policy",
            "description": "Mechanisms exist to govern AI models and lifecycle risks.",
            "objectives": [
                ("GOV-05_A01", "AI model inventory is maintained."),
                ("GOV-05_A02", "AI risk review is documented before release."),
            ],
        },
        {
            "code": "GOV-06",
            "title": "Third-Party Review",
            "description": "Mechanisms exist to review third-party suppliers.",
            "objectives": [("GOV-06_A01", "Suppliers are reviewed annually.")],
        },
    ]
    controls_v5 = [
        {
            "code": "AI-05",  # Renamed control with identical content and renumbered AOs!
            "title": "AI Governance Policy",
            "description": "Mechanisms exist to govern AI models and lifecycle risks.",
            "objectives": [
                ("AI-05_A01", "AI risk review is documented before release."),
                ("AI-05_A02", "AI model inventory is maintained."),
            ],
        },
        {
            "code": "GOV-06",  # Same code, but AO statement changed -> content_equal=False
            "title": "Third-Party Review",
            "description": "Mechanisms exist to review third-party suppliers.",
            "objectives": [("GOV-06_A01", "Suppliers are reviewed semi-annually with security attestation.")],
        },
    ]
    wb_v4 = _build_scf_workbook(tmp_path / "v4.xlsx", version="2026.4", controls=controls_v4)
    wb_v5 = _build_scf_workbook(tmp_path / "v5.xlsx", version="2026.5", controls=controls_v5)

    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=admin, role=Role.COMPLIANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=reviewer, role=Role.COMPLIANCE_MANAGER)
    unit_manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unit_manager, role=Role.GOVERNANCE_MANAGER, unit=unit)

    load_handlers()
    client.force_login(admin)

    # Publish 2026.4 through UI import.
    client.post(reverse("compliance:catalog-import-create"), {"file": _xlsx_upload(wb_v4, "v4.xlsx")})
    b4 = SCFCatalogImport.objects.get(original_name="v4.xlsx")
    assert handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(b4.pk)})["status"] == "VALIDATED"
    client.post(reverse("compliance:catalog-import-confirm", args=[b4.pk]))
    assert handlers["compliance.catalog.install_xlsx"]({"batch_id": str(b4.pk)})["status"] == "COMPLETED"
    rel_v4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")

    # Approved normative on 2026.4 referencing GOV-06, plus direct DSR control GOV-05.
    doc = GuidingDocument.objects.create(code="POL-TP", kind=GuidingDocumentKind.POLICY, owner=admin)
    rev1 = create_revision(
        GuidingDocumentRevision(
            document=doc,
            title="Third-Party Policy",
            summary="Supplier controls",
            issuer="Board",
            reference="TP-01",
            catalog_release=rel_v4,
            semver="1.0.0",
        ),
        admin,
        controls=[rel_v4.controls.get(code="GOV-06")],
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/tp-01",
    )
    submit_revision(rev1, admin, reviewer)
    approve_revision(rev1, reviewer)

    # Active organizational baseline on 2026.4 with GOV-05 (DSR) + GOV-06 (MCR via normative).
    org_program = ComplianceProgram.objects.create(code="ORG-AI", name="Organizational Program")
    b_org_v4, _ = create_next_baseline(org_program, rel_v4, admin, semver="1.0.0")
    add_normative_requirement(b_org_v4, rev1, classification=RequirementClass.MCR, rationale="Required")
    BaselineDirectControl.objects.create(
        baseline=b_org_v4, control=rel_v4.controls.get(code="GOV-05"), rationale="AI governance"
    )
    rebuild_baseline_controls(b_org_v4)
    due_date = timezone.localdate() + timedelta(days=90)
    for pc in b_org_v4.controls.all():
        pc.owner = admin
        pc.target_maturity = 3
        pc.cadence = ControlCadence.ANNUAL
        pc.next_due = due_date
        pc.execution_mode = ExecutionMode.LOCAL
        pc.local_title = f"Local {pc.control.code}"
        pc.save()
        ControlResponsibility.objects.get_or_create(
            program_control=pc, user=reviewer, responsibility=ResponsibilityKind.CONSULTED
        )
    plan_execution(baseline=b_org_v4)
    activate_baseline(b_org_v4, admin)

    # Approve procedures on both controls.
    pc_gov05 = b_org_v4.controls.get(control__code="GOV-05")
    pc_gov06 = b_org_v4.controls.get(control__code="GOV-06")
    for pc in (pc_gov05, pc_gov06):
        test = ControlTest.objects.create(
            program_control=pc,
            name=f"Test {pc.control.code}",
            objective="Verify",
            procedure="Check evidence",
            expected_result="Evidence present",
        )
        approve_test(test)

    # Complete an approved assessment on GOV-05 with objective results keyed on GOV-05_A01 / _A02.
    campaign = start_campaign(
        program=org_program,
        name="Cycle 2026.4",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        controls=[pc_gov05],
    )
    assessment = campaign.assessments.get()
    from compliance.services.evidence import create_evidence

    create_evidence(
        actor=admin,
        program=org_program,
        assessment=assessment,
        title="AI inventory evidence",
        upload=evidence_file("AI model inventory export"),
    )
    assessment.examination_notes = "Examined AI inventory and risk reviews."
    assessment.test_runs.update(result="PASS")
    assessment.objective_results = [
        {
            "code": "GOV-05_A01",
            "result": ObjectiveResult.MET,
            "notes": "Inventory verified.",
            "methods": ["EXAMINE"],
            "test_executions": [],
        },
        {
            "code": "GOV-05_A02",
            "result": ObjectiveResult.MET,
            "notes": "Pre-release risk review verified.",
            "methods": ["EXAMINE"],
            "test_executions": [],
        },
    ]
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.save()
    submit_assessment(assessment, admin)
    approve_assessment(assessment, reviewer)

    # Unit program inheriting b_org_v4 with an active approved DSR exception on GOV-05.
    unit_program = ComplianceProgram.objects.create(
        code="UNIT-AI", name="Unit Program", unit=unit, parent=org_program
    )
    b_unit_v4, _ = create_next_baseline(
        unit_program, rel_v4, unit_manager, parent_revision=b_org_v4, semver="1.0.0"
    )
    for pc in b_unit_v4.controls.all():
        pc.owner = unit_manager
        pc.target_maturity = 3
        pc.cadence = ControlCadence.ANNUAL
        pc.save()
    plan_execution(baseline=b_unit_v4)
    activate_baseline(b_unit_v4, unit_manager)
    b_unit_v4.refresh_from_db()
    unit_pc_gov05 = b_unit_v4.controls.select_related("baseline").get(control__code="GOV-05")
    risk = create_risk(unit, unit_manager)
    GovernanceRiskControl.objects.create(risk=risk, program_control=unit_pc_gov05, linked_by=unit_manager)
    exc = request_exception(
        unit_pc_gov05,
        unit_manager,
        justification="Temporary compensating control",
        compensating_controls="Manual board review",
        valid_until=timezone.localdate() + timedelta(days=120),
    )
    decide_exception(exc, reviewer, approve=True, notes="Approved for 120 days")

    # Now publish 2026.5 through UI import!
    client.post(reverse("compliance:catalog-import-create"), {"file": _xlsx_upload(wb_v5, "v5.xlsx")})
    b5 = SCFCatalogImport.objects.get(original_name="v5.xlsx")
    assert handlers["compliance.catalog.validate_xlsx"]({"batch_id": str(b5.pk)})["status"] == "VALIDATED"
    b5.refresh_from_db()
    assert b5.diff["controls_renamed_identical"] == 1
    assert b5.diff["objectives_renumbered"] == 2
    assert b5.diff["renamed_controls"][0]["old_code"] == "GOV-05"
    assert b5.diff["renamed_controls"][0]["new_code"] == "AI-05"

    client.post(reverse("compliance:catalog-import-confirm", args=[b5.pk]))
    assert handlers["compliance.catalog.install_xlsx"]({"batch_id": str(b5.pk)})["status"] == "COMPLETED"
    rel_v5 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.5")

    # Persisted equivalences exist for GOV-05 -> AI-05 and renumbered AOs.
    eq = SCFControlEquivalence.objects.get(
        source_release=rel_v4, target_release=rel_v5, source_control__code="GOV-05"
    )
    assert eq.target_control.code == "AI-05"
    assert eq.match_kind == EquivalenceMatchKind.CONTENT_EXACT
    assert eq.content_equal is True
    ao_eqs = dict(
        SCFObjectiveEquivalence.objects.filter(control_equivalence=eq).values_list(
            "source_objective__code", "target_objective__code"
        )
    )
    assert ao_eqs == {"GOV-05_A01": "AI-05_A02", "GOV-05_A02": "AI-05_A01"}

    # Approve 2026.5 normative for GOV-06 and upgrade organizational baseline to 2026.5.
    rev2 = create_revision(
        GuidingDocumentRevision(
            document=doc,
            title="Third-Party Policy",
            summary="Supplier controls",
            issuer="Board",
            reference="TP-01",
            catalog_release=rel_v5,
            semver="1.1.0",
        ),
        admin,
        controls=[rel_v5.controls.get(code="GOV-06")],
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://example.org/tp-01",
    )
    submit_revision(rev2, admin, reviewer)
    approve_revision(rev2, reviewer)

    b_org_v5, warnings = create_next_baseline(org_program, rel_v5, admin, semver="2.0.0")
    assert any("GOV-05" in w and "AI-05" in w for w in warnings)

    # AI-05 automatically inherited owner, local_title, next_due, RASCI, AND approved procedure!
    pc_gov05.refresh_from_db()
    pc_ai05 = b_org_v5.controls.get(control__code="AI-05")
    assert pc_ai05.owner_id == admin.pk
    assert pc_ai05.local_title == "Local GOV-05"
    assert pc_ai05.next_due == pc_gov05.next_due
    assert pc_ai05.responsibilities.filter(
        user=reviewer, responsibility=ResponsibilityKind.CONSULTED
    ).exists()

    t_ai05 = pc_ai05.tests.get()
    assert approved_procedure(t_ai05) is not None and not procedure_requires_rereview(t_ai05)

    # GOV-06 (changed AO statement) copied test but requires independent review.
    pc_gov06_v5 = b_org_v5.controls.get(control__code="GOV-06")
    t_gov06_v5 = pc_gov06_v5.tests.get()
    assert approved_procedure(t_gov06_v5) is None and procedure_requires_rereview(t_gov06_v5)

    # Activate 2026.5 organizational baseline -> posture carries over across renamed code!
    plan_execution(baseline=b_org_v5)
    activate_baseline(b_org_v5, admin)

    latest = latest_approved_assessments([pc_ai05])
    assert pc_ai05.pk in latest and latest[pc_ai05.pk][0].pk == assessment.pk

    # Starting a new campaign on AI-05 can trace renumbered AOs back to GOV-05_A01 / GOV-05_A02.
    camp_v5 = start_campaign(
        program=org_program,
        name="Cycle 2026.5",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        controls=[pc_ai05],
    )
    assess_v5 = camp_v5.assessments.get()
    prev_ao_results = previous_equivalent_objective_results(assess_v5)
    assert prev_ao_results["AI-05_A02"]["previous_code"] == "GOV-05_A01"
    assert prev_ao_results["AI-05_A01"]["previous_code"] == "GOV-05_A02"

    # Unit draft baseline adopting b_org_v5 surfaces explicit exception renewal alert & shortcut!
    b_unit_v5, unit_warnings = create_next_baseline(
        unit_program, rel_v5, unit_manager, parent_revision=b_org_v5, semver="2.0.0"
    )
    assert any("AI-05" in w and "exception" in w.lower() for w in unit_warnings)
    reminders = prior_active_exceptions_for_draft(b_unit_v5)
    assert len(reminders) == 1
    assert reminders[0]["old_code"] == "GOV-05" and reminders[0]["new_code"] == "AI-05"
    assert reminders[0]["renamed"] is True and reminders[0]["content_equal"] is True

    client.force_login(unit_manager)
    draft_resp = client.get(reverse("compliance:baseline-detail", args=[b_unit_v5.pk]))
    assert draft_resp.status_code == 200
    assert b"Active exceptions from the previous revision" in draft_resp.content
    assert b"AI-05" in draft_resp.content
    assert (
        reverse("compliance:exception-create", args=[reminders[0]["program_control"].pk]).encode()
        in draft_resp.content
    )

    # Activating the unit baseline reconnects risk link GOV-05 -> AI-05 automatically without false removal alert!
    plan_execution(baseline=b_unit_v5)
    activate_baseline(b_unit_v5, unit_manager)
    unit_pc_ai05 = b_unit_v5.controls.get(control__code="AI-05")
    assert GovernanceRiskControl.objects.filter(risk=risk, program_control=unit_pc_ai05).exists()
    assert not AuditEvent.objects.filter(
        action="RISK_CONTROL_REMOVED_FROM_BASELINE", object_id=str(risk.pk)
    ).exists()


def test_xlsx_guard_blocks_forged_file_size_and_utf16_xxe():
    # UTF-16LE XML containing <!DOCTYPE should be caught even without ASCII bytes.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><workbook/>'.encode(
                "utf-16-le"
            ),
        )
    with pytest.raises(ValidationError, match="entity|DOCTYPE"):
        validate_safe_xlsx(buf.getvalue(), filename="utf16-xxe.xlsx")

    # Forged ZIP header declaring a tiny file_size to hide <!DOCTYPE past byte 16.
    buf = io.BytesIO()
    payload = b"<workbook>" + (b" " * 128) + b"<!DOCTYPE evil><x/></workbook>"
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", payload)
    raw = bytearray(buf.getvalue())
    # Tamper both local and central directory uncompressed size fields for xl/workbook.xml to 16 bytes.
    real_size_le = len(payload).to_bytes(4, "little")
    forged_size_le = (16).to_bytes(4, "little")
    assert raw.count(real_size_le) >= 2
    tampered = bytes(raw).replace(real_size_le, forged_size_le)
    with pytest.raises(ValidationError):
        validate_safe_xlsx(tampered, filename="forged-size.xlsx")


@pytest.mark.django_db
def test_ui_import_rejects_oversized_upload_before_reading_and_marks_malformed_failed(user_factory, tmp_path):
    from compliance.reference_data.extract_scf_edition import inspect_workbook_headers
    from compliance.services.scf_ui_import import enqueue_xlsx_import, run_validate_xlsx_job
    from compliance.services.scf_xlsx_guard import MAX_XLSX_BYTES

    admin = user_factory(role=Role.GOVERNANCE_MANAGER)

    class _HugeUpload:
        name = "huge.xlsx"
        size = MAX_XLSX_BYTES + 1
        read_called = False

        def read(self, *_args, **_kwargs):
            self.read_called = True
            return b""

    huge = _HugeUpload()
    with pytest.raises(ValidationError, match="maximum allowed size"):
        enqueue_xlsx_import(huge, admin)
    assert huge.read_called is False

    base_controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity Program",
            "description": "Maintain cybersecurity governance program.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        }
    ]

    # Renamed SCR-CMM maturity column must enter NEEDS_MAPPING instead of failing later.
    wb_path = _build_scf_workbook(
        tmp_path / "scf-renamed-maturity.xlsx", version="2026.7", controls=base_controls
    )
    book = load_workbook(wb_path)
    scf_ws = book["SCF 2026.7"]
    for cell in scf_ws[1]:
        if isinstance(cell.value, str) and cell.value.startswith("SCR-CMM Level 0"):
            cell.value = "Maturity Tier Zero"
            break
    book.save(wb_path)
    book.close()

    header_info = inspect_workbook_headers(wb_path.read_bytes())
    assert header_info["ready"] is False
    assert any(item["key"] == "maturity.0" for item in header_info["missing_columns"])

    # Malformed Risk Catalog sheet (missing "Risk #" header) must cleanly mark batch FAILED, not stay VALIDATING.
    bad_path = _build_scf_workbook(
        tmp_path / "scf-malformed-risks.xlsx", version="2026.8", controls=base_controls
    )
    bad_book = load_workbook(bad_path)
    risk_ws = bad_book["Risk Catalog"]
    for row in risk_ws.iter_rows():
        for cell in row:
            if cell.value == "Risk #":
                cell.value = "Broken Header"
    bad_book.save(bad_path)
    bad_book.close()

    batch = enqueue_xlsx_import(_xlsx_upload(bad_path, "scf-malformed-risks.xlsx"), admin)
    result = run_validate_xlsx_job(str(batch.pk))
    batch.refresh_from_db()
    assert result["status"] == "FAILED"
    assert batch.status == CatalogImportStatus.FAILED
    assert "Unexpected header" in batch.error


@pytest.mark.django_db
def test_multihop_equivalence_no_overshoot_and_no_backwards_sync(tmp_path):
    from compliance.models import SCFControl
    from compliance.reference_data.extract_scf_edition import extract_edition_bytes
    from compliance.services.scf_equivalence import equivalent_control_ancestors, resolve_target_control
    from compliance.services.scf_loader import install_verified_bundle

    # Install 2026.4 -> 2026.5 -> 2026.6 where GOV-01 changes in 2026.4->2026.5 (content_equal=False)
    # and stays identical in 2026.5->2026.6 (content_equal=True).
    v4_controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity Program",
            "description": "Original v4 description.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        }
    ]
    v5_controls = [
        {
            "code": "GOV-01",
            "title": "Cybersecurity Program",
            "description": "Revised v5 description.",
            "objectives": [("GOV-01_A01", "Program is documented.")],
        }
    ]
    wb_v4 = _build_scf_workbook(tmp_path / "v4.xlsx", version="2026.4", controls=v4_controls)
    wb_v5 = _build_scf_workbook(tmp_path / "v5.xlsx", version="2026.5", controls=v5_controls)
    wb_v6 = _build_scf_workbook(tmp_path / "v6.xlsx", version="2026.6", controls=v5_controls)

    install_verified_bundle(extract_edition_bytes(wb_v4.read_bytes(), version="2026.4"), record_audit=False)
    install_verified_bundle(extract_edition_bytes(wb_v5.read_bytes(), version="2026.5"), record_audit=False)
    install_verified_bundle(extract_edition_bytes(wb_v6.read_bytes(), version="2026.6"), record_audit=False)

    rel_v4 = SCFCatalogRelease.objects.get(version="2026.4", is_builtin=True)
    rel_v5 = SCFCatalogRelease.objects.get(version="2026.5", is_builtin=True)
    rel_v6 = SCFCatalogRelease.objects.get(version="2026.6", is_builtin=True)

    c4 = SCFControl.objects.get(release=rel_v4, code="GOV-01")
    c5 = SCFControl.objects.get(release=rel_v5, code="GOV-01")
    c6 = SCFControl.objects.get(release=rel_v6, code="GOV-01")

    # Multi-hop 2026.4 -> 2026.6 via 2026.5 must report content_equal=False because hop 1 changed content.
    resolved_v6, eq_v6 = resolve_target_control(c4, rel_v6)
    assert resolved_v6 is not None and resolved_v6.pk == c6.pk
    assert eq_v6 is not None and eq_v6.content_equal is False

    # Even with a direct 2026.4 -> 2026.6 edge, resolving 2026.4 -> 2026.5 must not overshoot.
    SCFControlEquivalence.objects.create(
        source_release=rel_v4,
        target_release=rel_v6,
        source_control=c4,
        target_control=c6,
        match_kind=EquivalenceMatchKind.EXACT_CODE,
        content_equal=False,
    )
    resolved_v5, eq_v5 = resolve_target_control(c4, rel_v5)
    assert resolved_v5 is not None and resolved_v5.pk == c5.pk
    assert eq_v5 is not None and eq_v5.content_equal is False

    # Installing an older edition (2026.2) after 2026.6 must NOT create backwards equivalences (2026.6 -> 2026.2).
    wb_v2 = _build_scf_workbook(tmp_path / "v2.xlsx", version="2026.2", controls=v4_controls)
    install_verified_bundle(extract_edition_bytes(wb_v2.read_bytes(), version="2026.2"), record_audit=False)
    rel_v2 = SCFCatalogRelease.objects.get(version="2026.2", is_builtin=True)
    assert not SCFControlEquivalence.objects.filter(source_release=rel_v6, target_release=rel_v2).exists()
    assert not SCFControlEquivalence.objects.filter(target_release=rel_v2).exists()

    # A content-equivalent rename followed by a same-code edge must reach the oldest identity.
    renamed_code = "GOV-02"
    renamed = [
        {
            **v5_controls[0],
            "code": renamed_code,
            "objectives": [(f"{renamed_code}_A01", "Program is documented.")],
        }
    ]
    for version in ("2026.7", "2026.8"):
        workbook = _build_scf_workbook(tmp_path / f"{version}.xlsx", version=version, controls=renamed)
        install_verified_bundle(extract_edition_bytes(workbook.read_bytes()), record_audit=False)
    target = SCFControl.objects.get(release__version="2026.8", code=renamed_code)
    ancestors = equivalent_control_ancestors([target, c6])
    assert {c5.pk, c6.pk} <= ancestors[target.pk]
    assert c4.pk not in ancestors[target.pk]
    assert c5.pk in ancestors[c6.pk]
