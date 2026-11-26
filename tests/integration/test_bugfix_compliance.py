"""Regression tests for confirmed compliance bugs."""

from __future__ import annotations

import io
import zipfile
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from compliance.forms import CampaignForm, DirectControlForm
from compliance.models import (
    BaselineDirectControl,
    ComplianceProgram,
    ConformityResult,
    ControlTest,
    ExecutionMode,
    ProgramStatus,
    SCFCatalogRelease,
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
)
from compliance.reference_data.extract_scf_edition import (
    extract_edition_bytes,
    inspect_workbook_headers,
)
from compliance.services.assessment_objectives import previous_equivalent_objective_results
from compliance.services.evidence import MAX_OFFICE_UNCOMPRESSED, _validate_passive_office, create_evidence
from compliance.services.journey import control_readiness, program_journey
from compliance.services.procedures import approved_procedure, procedure_requires_rereview
from compliance.services.programs import (
    activate_baseline,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.scf_loader import install_verified_bundle
from compliance.services.scf_translations import (
    bulk_update_translations,
    initialize_language_translations,
)
from compliance.services.scf_xlsx_guard import validate_safe_xlsx
from compliance.services.workflow import approve_assessment, start_campaign, submit_assessment
from core.models import Role
from tests.support.compliance import approve_test, evidence_file, plan_execution
from tests.support.scf_workbooks import build_scf_workbook


def _corrupt_deflate_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook>" + ("x" * 200) + "</workbook>")
    raw = bytearray(buf.getvalue())
    payload_start = raw.find(b"xl/workbook.xml") + len(b"xl/workbook.xml")
    raw[payload_start : payload_start + 10] = b"\xff\x00\xfe\x01\xfd\x02\xfc\x03\xfb\x04"
    return bytes(raw)


def test_xlsx_guard_and_office_validator_reject_corrupt_streams_utf16_macros_and_forged_sizes():
    corrupt = _corrupt_deflate_xlsx()
    with pytest.raises(ValidationError):
        validate_safe_xlsx(corrupt, filename="corrupt.xlsx")
    with pytest.raises(ValidationError):
        _validate_passive_office(corrupt, ".xlsx")

    # Unsupported ZIP compression method must raise ValidationError, not NotImplementedError.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
    raw_method = bytearray(buf.getvalue())
    lfh = raw_method.find(b"PK\x03\x04", 1)
    cdh = raw_method.find(b"PK\x01\x02", raw_method.find(b"PK\x01\x02") + 1)
    raw_method[lfh + 8 : lfh + 10] = (99).to_bytes(2, "little")
    raw_method[cdh + 10 : cdh + 12] = (99).to_bytes(2, "little")
    with pytest.raises(ValidationError):
        _validate_passive_office(bytes(raw_method), ".xlsx")

    # UTF-16LE [Content_Types].xml declaring macroEnabled must be blocked.
    buf_utf16 = io.BytesIO()
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/></Types>'
    ).encode("utf-16-le")
    with zipfile.ZipFile(buf_utf16, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("xl/workbook.xml", "<workbook/>")
    with pytest.raises(ValidationError, match="macro"):
        _validate_passive_office(buf_utf16.getvalue(), ".xlsx")

    # Forged file_size on a non-XML member exceeding MAX_OFFICE_UNCOMPRESSED must be rejected.
    buf_bomb = io.BytesIO()
    big_bin = b"\x00" * (MAX_OFFICE_UNCOMPRESSED + 1024)
    with zipfile.ZipFile(buf_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
        zf.writestr("xl/media/img.png", big_bin)
    raw_bomb = bytearray(buf_bomb.getvalue())
    lfh_p = raw_bomb.find(b"xl/media/img.png") - 30
    cdh_p = raw_bomb.rfind(b"xl/media/img.png") - 46
    fake = (16).to_bytes(4, "little")
    raw_bomb[lfh_p + 22 : lfh_p + 26] = fake
    raw_bomb[cdh_p + 24 : cdh_p + 28] = fake
    with pytest.raises(ValidationError, match="safe limit|signature"):
        _validate_passive_office(bytes(raw_bomb), ".xlsx")


def test_extract_scf_edition_handles_reordered_columns_and_whitespace_rows(tmp_path):
    ctrls = [
        {
            "code": "GOV-01",
            "title": "Gov Title",
            "description": "Gov Desc",
            "objectives": [("GOV-01_A01", "Stmt 1")],
        }
    ]

    # Reordered SCF # and SCF Control columns: inspect says ready=True and extraction must match.
    reordered = build_scf_workbook(tmp_path / "reordered.xlsx", version="2026.9", controls=ctrls)
    wb = load_workbook(reordered)
    ws = wb["SCF 2026.9"]
    for row in ws.iter_rows():
        row[1].value, row[2].value = row[2].value, row[1].value
    wb.save(reordered)
    wb.close()
    assert inspect_workbook_headers(reordered.read_bytes())["ready"] is True
    extracted = extract_edition_bytes(reordered.read_bytes(), version="2026.9")
    assert extracted["catalog"]["controls"] == {"GOV-01": "Gov Title"}
    assert [c["code"] for c in extracted["controls"]["controls"]] == ["GOV-01"]

    # Trailing row with whitespace-only SCF # must be ignored cleanly.
    ws_path = build_scf_workbook(tmp_path / "ws_row.xlsx", version="2026.9", controls=ctrls)
    wb2 = load_workbook(ws_path)
    wb2["SCF 2026.9"].append(["", "", "   "])
    wb2.save(ws_path)
    wb2.close()
    extracted_ws = extract_edition_bytes(ws_path.read_bytes(), version="2026.9")
    assert extracted_ws["catalog"]["controls"] == {"GOV-01": "Gov Title"}
    assert [c["code"] for c in extracted_ws["controls"]["controls"]] == ["GOV-01"]


@pytest.mark.django_db
def test_direct_control_and_campaign_forms_handle_blank_or_invalid_uuids(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release = SCFCatalogRelease.objects.filter(is_builtin=True).first()
    program = ComplianceProgram.objects.create(
        code="PRG-UUID", name="UUID Program", unit=None, status=ProgramStatus.ACTIVE
    )
    baseline, _ = create_next_baseline(program, release, manager)

    # Blank or malformed control ID must produce normal form validation error, not ValidationError in __init__.
    for bad in ("", "not-a-uuid"):
        form = DirectControlForm({"control": bad, "rationale": "x"}, baseline=baseline)
        assert not form.is_valid()
        assert "control" in form.errors

    ctrl = release.controls.first()
    BaselineDirectControl.objects.create(baseline=baseline, control=ctrl, rationale="direct")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.first()
    pc.owner = manager
    pc.target_maturity = 3
    pc.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    program.refresh_from_db()

    campaign_form = CampaignForm({"controls": ["not-a-uuid", ""]}, program=program)
    assert not campaign_form.is_valid()
    assert "controls" in campaign_form.errors


@pytest.mark.django_db
def test_program_control_search_and_assessment_list_ignore_malformed_uuid_params(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release = SCFCatalogRelease.objects.filter(is_builtin=True).first()
    program = ComplianceProgram.objects.create(
        code="PRG-VUUID", name="View UUID Program", unit=None, status=ProgramStatus.ACTIVE
    )
    baseline, _ = create_next_baseline(program, release, manager)
    ctrl = release.controls.first()
    BaselineDirectControl.objects.create(baseline=baseline, control=ctrl, rationale="direct")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.first()
    pc.owner = manager
    pc.target_maturity = 3
    pc.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    client.force_login(manager)

    search_url = reverse("compliance:program-control-search", args=[program.pk])
    assert client.get(search_url, {"domains": ["not-a-uuid"]}).status_code == 200
    assert client.get(search_url, {"sources": ["not-a-uuid"]}).status_code == 200
    assert client.get(search_url, {"add_all": "1", "controls": ["not-a-uuid"]}).status_code == 200
    assert client.get(reverse("compliance:assessment-list"), {"campaign": "not-a-uuid"}).status_code == 200


@pytest.mark.django_db
def test_previous_equivalent_objective_results_handles_swapped_codes_and_multihop(user_factory, tmp_path):
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)

    wb4 = build_scf_workbook(
        tmp_path / "v4.xlsx",
        version="2026.4",
        controls=[
            {
                "code": "GOV-01",
                "title": "Swap Control",
                "description": "Control with swapped AOs.",
                "objectives": [("GOV-01_A01", "Statement Alpha"), ("GOV-01_A02", "Statement Beta")],
            },
            {
                "code": "GOV-02",
                "title": "Multihop Control",
                "description": "Control moving across 3 editions.",
                "objectives": [("GOV-02_A01", "Hop Statement One"), ("GOV-02_A02", "Hop Statement Two")],
            },
        ],
    )
    wb5 = build_scf_workbook(
        tmp_path / "v5.xlsx",
        version="2026.5",
        controls=[
            {
                "code": "GOV-01",
                "title": "Swap Control",
                "description": "Control with swapped AOs.",
                "objectives": [("GOV-01_A01", "Statement Beta"), ("GOV-01_A02", "Statement Alpha")],
            },
            {
                "code": "AI-02",
                "title": "Multihop Control",
                "description": "Control moving across 3 editions.",
                "objectives": [("AI-02_A01", "Hop Statement Two"), ("AI-02_A02", "Hop Statement One")],
            },
        ],
    )
    wb6 = build_scf_workbook(
        tmp_path / "v6.xlsx",
        version="2026.6",
        controls=[
            {
                "code": "GOV-01",
                "title": "Swap Control",
                "description": "Control with swapped AOs.",
                "objectives": [("GOV-01_A01", "Statement Beta"), ("GOV-01_A02", "Statement Alpha")],
            },
            {
                "code": "AI-99",
                "title": "Multihop Control",
                "description": "Control moving across 3 editions.",
                "objectives": [("AI-99_A01", "Hop Statement Two"), ("AI-99_A02", "Hop Statement One")],
            },
        ],
    )
    for wb in (wb4, wb5, wb6):
        install_verified_bundle(extract_edition_bytes(wb.read_bytes()), actor=admin, source="CLI")

    r4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")
    r5 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.5")
    r6 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.6")

    program = ComplianceProgram.objects.create(
        code="ORG-AO", name="AO Org", unit=None, status=ProgramStatus.ACTIVE
    )
    b4, _ = create_next_baseline(program, r4, admin)
    for code in ("GOV-01", "GOV-02"):
        BaselineDirectControl.objects.create(baseline=b4, control=r4.controls.get(code=code), rationale="d")
    rebuild_baseline_controls(b4)
    for pc in b4.controls.all():
        pc.owner = admin
        pc.target_maturity = 3
        pc.save()
        t = ControlTest.objects.create(
            program_control=pc,
            name="T",
            objective="O",
            procedure="P",
            expected_result="E",
            default_executor=admin,
        )
        approve_test(t)
    plan_execution(baseline=b4)
    activate_baseline(b4, admin)

    camp4 = start_campaign(
        program=program,
        name="C4",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        reviewer=reviewer,
    )
    for a in camp4.assessments.select_related("program_control__control"):
        code = a.program_control.control.code
        create_evidence(
            actor=admin,
            program=program,
            assessment=a,
            title=f"Evidence {code}",
            upload=evidence_file(f"Evidence body {code}"),
        )
        a.examination_notes = "Examined."
        a.result = ConformityResult.PARTIAL
        a.actual_maturity = 2
        a.justification = "Gap in A02."
        a.risk_triage_requested = True
        a.risk_triage_reason = "Pending triage."
        a.risk_triage_due_date = timezone.localdate() + timedelta(days=15)
        a.objective_results = [
            {
                "code": f"{code}_A01",
                "result": "MET",
                "notes": "was A01",
                "methods": ["EXAMINE"],
                "test_executions": [],
            },
            {
                "code": f"{code}_A02",
                "result": "NOT_MET",
                "notes": "was A02",
                "methods": ["EXAMINE"],
                "test_executions": [],
            },
        ]
        a.save()
        for run in a.test_runs.all():
            run.result = "PASS"
            run.executed_by = admin
            run.executed_at = timezone.now()
            run.save()
        submit_assessment(a, admin)
        approve_assessment(a, reviewer)

    # 2026.5: swapped AO codes under the same control code GOV-01 must resolve via AO equivalence first.
    b5, _ = create_next_baseline(program, r5, admin)
    plan_execution(baseline=b5)
    activate_baseline(b5, admin)
    pc_gov01_v5 = b5.controls.get(control__code="GOV-01")
    camp5 = start_campaign(
        program=program,
        name="C5",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        reviewer=reviewer,
        controls=[pc_gov01_v5],
    )
    res5 = previous_equivalent_objective_results(camp5.assessments.get())
    assert res5["GOV-01_A01"]["result"] == "NOT_MET"
    assert res5["GOV-01_A01"]["previous_code"] == "GOV-01_A02"
    assert res5["GOV-01_A02"]["result"] == "MET"
    assert res5["GOV-01_A02"]["previous_code"] == "GOV-01_A01"

    # 2026.6: multi-hop equivalence (GOV-02 -> AI-02 -> AI-99 AND GOV-01 swapped in 2026.5, kept in 2026.6).
    b6, _ = create_next_baseline(program, r6, admin)
    plan_execution(baseline=b6)
    activate_baseline(b6, admin)
    camp6 = start_campaign(
        program=program,
        name="C6",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        reviewer=reviewer,
        controls=[b6.controls.get(control__code="AI-99")],
    )
    res6 = previous_equivalent_objective_results(camp6.assessments.get())
    assert res6["AI-99_A01"]["result"] == "NOT_MET"
    assert res6["AI-99_A01"]["previous_code"] == "GOV-02_A02"
    assert res6["AI-99_A02"]["result"] == "MET"
    assert res6["AI-99_A02"]["previous_code"] == "GOV-02_A01"


@pytest.mark.django_db
def test_journey_marks_control_busy_across_scf_editions(user_factory, tmp_path):
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    ctrls = [
        {
            "code": "GOV-01",
            "title": "Busy Control",
            "description": "Desc",
            "objectives": [("GOV-01_A01", "Stmt")],
        }
    ]
    wb4 = build_scf_workbook(tmp_path / "j4.xlsx", version="2026.4", controls=ctrls)
    wb5 = build_scf_workbook(tmp_path / "j5.xlsx", version="2026.5", controls=ctrls)
    install_verified_bundle(extract_edition_bytes(wb4.read_bytes()), actor=admin, source="CLI")
    install_verified_bundle(extract_edition_bytes(wb5.read_bytes()), actor=admin, source="CLI")
    r4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")
    r5 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.5")

    program = ComplianceProgram.objects.create(
        code="ORG-BUSY", name="Busy", unit=None, status=ProgramStatus.ACTIVE
    )
    b4, _ = create_next_baseline(program, r4, admin)
    BaselineDirectControl.objects.create(baseline=b4, control=r4.controls.get(code="GOV-01"), rationale="d")
    rebuild_baseline_controls(b4)
    pc4 = b4.controls.get()
    pc4.owner = admin
    pc4.target_maturity = 3
    pc4.save()
    t = ControlTest.objects.create(
        program_control=pc4,
        name="T",
        objective="O",
        procedure="P",
        expected_result="E",
        default_executor=admin,
    )
    approve_test(t)
    plan_execution(baseline=b4)
    activate_baseline(b4, admin)

    start_campaign(
        program=program,
        name="Active 2026.4",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        reviewer=reviewer,
    )
    b5, _ = create_next_baseline(program, r5, admin)
    plan_execution(baseline=b5)
    activate_baseline(b5, admin)
    pc5 = b5.controls.get(control__code="GOV-01")

    assert control_readiness(pc5)["reason"] == "busy"
    program.refresh_from_db()
    journey = program_journey(program, admin)
    assert journey["operation"]["controls"][0]["reason"] == "busy"


@pytest.mark.django_db
def test_unit_inherited_direct_control_reuses_approved_procedure_across_parent_upgrade(
    user_factory, unit, tmp_path
):
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    unit_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    ctrls = [
        {
            "code": "GOV-01",
            "title": "Inherited Direct Control",
            "description": "Desc",
            "objectives": [("GOV-01_A01", "Stmt")],
        }
    ]
    wb4 = build_scf_workbook(tmp_path / "u4.xlsx", version="2026.4", controls=ctrls)
    wb5 = build_scf_workbook(tmp_path / "u5.xlsx", version="2026.5", controls=ctrls)
    install_verified_bundle(extract_edition_bytes(wb4.read_bytes()), actor=admin, source="CLI")
    install_verified_bundle(extract_edition_bytes(wb5.read_bytes()), actor=admin, source="CLI")
    r4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")
    r5 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.5")

    org = ComplianceProgram.objects.create(code="ORG-U7", name="Org", unit=None, status=ProgramStatus.ACTIVE)
    b_org4, _ = create_next_baseline(org, r4, admin)
    BaselineDirectControl.objects.create(
        baseline=b_org4, control=r4.controls.get(code="GOV-01"), rationale="Board"
    )
    rebuild_baseline_controls(b_org4)
    pc_org4 = b_org4.controls.get()
    pc_org4.owner = admin
    pc_org4.target_maturity = 3
    pc_org4.execution_mode = ExecutionMode.LOCAL
    pc_org4.save()
    plan_execution(baseline=b_org4)
    activate_baseline(b_org4, admin)

    unit_prog = ComplianceProgram.objects.create(
        code="UNIT-U7", name="Unit", unit=unit, parent=org, status=ProgramStatus.ACTIVE
    )
    b_u4, _ = create_next_baseline(unit_prog, r4, unit_mgr, parent_revision=b_org4)
    pc_u4 = b_u4.controls.get()
    pc_u4.owner = unit_mgr
    pc_u4.target_maturity = 3
    pc_u4.save()
    t_u4 = ControlTest.objects.create(
        program_control=pc_u4,
        name="Unit Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor=unit_mgr,
    )
    approve_test(t_u4)
    plan_execution(baseline=b_u4)
    activate_baseline(b_u4, unit_mgr)

    b_org5, _ = create_next_baseline(org, r5, admin)
    plan_execution(baseline=b_org5)
    activate_baseline(b_org5, admin)

    b_u5, _ = create_next_baseline(unit_prog, r5, unit_mgr, parent_revision=b_org5)
    t_u5 = b_u5.controls.get().tests.get()
    assert approved_procedure(t_u5) is not None
    assert not procedure_requires_rereview(t_u5)


@pytest.mark.django_db
def test_create_next_baseline_avoids_duplicate_direct_control_collision(user_factory, tmp_path):
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    wb4 = build_scf_workbook(
        tmp_path / "c4.xlsx",
        version="2026.4",
        controls=[
            {
                "code": "GOV-01",
                "title": "Alpha",
                "description": "Alpha desc",
                "objectives": [("GOV-01_A01", "Alpha AO")],
            },
            {
                "code": "GOV-02",
                "title": "Beta",
                "description": "Beta desc",
                "objectives": [("GOV-02_A01", "Beta AO")],
            },
        ],
    )
    wb5 = build_scf_workbook(
        tmp_path / "c5.xlsx",
        version="2026.5",
        controls=[
            {
                "code": "GOV-02",
                "title": "Beta",
                "description": "Beta desc",
                "objectives": [("GOV-02_A01", "Beta AO")],
            },
        ],
    )
    wb6 = build_scf_workbook(
        tmp_path / "c6.xlsx",
        version="2026.6",
        controls=[
            {
                "code": "GOV-01",
                "title": "Beta",
                "description": "Beta desc",
                "objectives": [("GOV-01_A01", "Beta AO")],
            },
        ],
    )
    for wb in (wb4, wb5, wb6):
        install_verified_bundle(extract_edition_bytes(wb.read_bytes()), actor=admin, source="CLI")
    r4 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.4")
    r6 = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.6")

    org = ComplianceProgram.objects.create(
        code="ORG-DUP", name="Dup", unit=None, status=ProgramStatus.ACTIVE
    )
    b4, _ = create_next_baseline(org, r4, admin)
    BaselineDirectControl.objects.create(baseline=b4, control=r4.controls.get(code="GOV-01"), rationale="a")
    BaselineDirectControl.objects.create(baseline=b4, control=r4.controls.get(code="GOV-02"), rationale="b")
    rebuild_baseline_controls(b4)
    for pc in b4.controls.all():
        pc.owner = admin
        pc.target_maturity = 3
        pc.save()
    plan_execution(baseline=b4)
    activate_baseline(b4, admin)

    b6, warnings = create_next_baseline(org, r6, admin)
    directs = list(b6.direct_controls.select_related("control"))
    assert len(directs) == 1
    assert directs[0].control.code == "GOV-01"
    assert directs[0].rationale == "b"
    assert any("GOV-01" in w and "withdrawn" in w.lower() for w in warnings)


@pytest.mark.django_db
def test_bulk_update_translations_normalizes_and_validates_uuids(user_factory):
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    initialize_language_translations("pt-br", actor=admin)
    entry = SCFCatalogTranslation.objects.filter(
        language="pt-br", entity_kind=SCFCatalogTranslationKind.DOMAIN
    ).first()
    assert entry is not None

    # Uppercase / unhyphenated UUIDs must succeed cleanly.
    result = bulk_update_translations(
        [{"id": str(entry.pk).upper(), "translated_fields": {"name": "Governanca"}}],
        actor=admin,
    )
    assert result["updated"] == 1
    entry.refresh_from_db()
    assert entry.translated_fields["name"] == "Governanca"

    # Malformed UUID must raise structured item ValidationError under "items".
    with pytest.raises(ValidationError) as exc_info:
        bulk_update_translations(
            [{"id": "not-a-uuid", "translated_fields": {"name": "Bad"}}],
            actor=admin,
        )
    assert "items" in exc_info.value.message_dict


@pytest.mark.django_db
def test_assessment_execute_places_resubmit_dialog_after_sticky_actions(client, user_factory):
    from compliance.services.workflow import return_assessment

    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release = SCFCatalogRelease.objects.filter(is_builtin=True).first()
    program = ComplianceProgram.objects.create(
        code="ORG-DLG", name="Dialog Order", unit=None, status=ProgramStatus.ACTIVE
    )
    baseline, _ = create_next_baseline(program, release, admin)
    ctrl = release.controls.filter(assessment_objectives__isnull=False).first()
    BaselineDirectControl.objects.create(baseline=baseline, control=ctrl, rationale="direct")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.get()
    pc.owner = admin
    pc.target_maturity = 3
    pc.save()
    t = ControlTest.objects.create(
        program_control=pc,
        name="T",
        objective="O",
        procedure="P",
        expected_result="E",
        default_executor=admin,
    )
    approve_test(t)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, admin)

    camp = start_campaign(
        program=program,
        name="Camp Dialog",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=30),
        actor=admin,
        reviewer=reviewer,
    )
    assessment = camp.assessments.get()
    create_evidence(
        actor=admin,
        program=program,
        assessment=assessment,
        title="Ev",
        upload=evidence_file("Ev body"),
    )
    assessment.examination_notes = "Examined."
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.objective_results = [
        {
            "code": ao["code"],
            "result": "MET",
            "notes": "ok",
            "methods": ["EXAMINE"],
            "test_executions": [],
        }
        for ao in assessment.snapshot.get("assessment_objectives", [])
    ]
    assessment.save()
    assessment.test_runs.update(result="PASS")
    submit_assessment(assessment, admin)
    return_assessment(assessment, reviewer, notes="Clarify scope")

    client.force_login(admin)
    resp = client.get(reverse("compliance:assessment-execute", args=[assessment.pk]))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    actions_pos = html.index('class="form-actions-sticky"')
    dialog_pos = html.index('id="assessment-resubmit"')
    assert actions_pos < dialog_pos


def test_compliance_app_config_exposes_production_check_hook():
    from django.apps import apps

    config = apps.get_app_config("compliance")
    assert config.production_check(offline=True) == []
