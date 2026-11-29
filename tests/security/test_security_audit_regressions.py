"""Regression tests for security vulnerabilities identified during source-code audit."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import timedelta
from unittest.mock import patch

import openpyxl
import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject

from compliance.forms import EvidenceForm
from compliance.models import (
    AssessmentState,
    ComplianceFinding,
    ComplianceProgram,
    DeadlineExtensionStatus,
    FindingDeadlineExtension,
    FindingDeadlineKind,
    FindingSeverity,
)
from compliance.reference_data.extract_scf_edition import _bounded_rows
from compliance.services.catalog import MAX_CATALOG_SIZE, CatalogParseError, parse_scf_csv
from compliance.services.evidence import (
    create_evidence,
    inspect_evidence_file,
    reusable_evidence,
    reuse_evidence,
)
from compliance.services.findings import decide_deadline_extension
from compliance.services.programs import activate_baseline
from compliance.services.scf_xlsx_guard import validate_safe_xlsx
from compliance.services.workflow import start_campaign
from core.email_transport import EmailDeliveryError, _deliver_rest_api
from core.models import (
    AccessRole,
    AccessToken,
    AccessTokenKind,
    Capability,
    EmailApiAuthType,
    EmailApiProvider,
    EmailServiceConfiguration,
    EmailTransport,
    Role,
    UserIdentity,
    UserIdentitySource,
)
from core.pdf import render_pdf_from_html
from core.visibility import Visibility
from governance.architecture_models import ArchitectureElement, ArchitectureRelation
from governance.forms import FinancialImportForm
from governance.models import (
    ContinuityPlan,
    GovernanceBody,
    ImportBatch,
    ImportStatus,
    IndicatorDirection,
    IndicatorPeriodicity,
    ITProcess,
    PerformanceIndicator,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningNeed,
    PlanningNeedCampaign,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    ReferenceValue,
    ReferenceValueKind,
)
from governance.services import architecture as arch_service
from governance.services.files import inspect_safe_pdf
from integrations.release_models import ReleaseExecutor
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline, evidence_file
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures
from work.models import Task
from work.project_forms import MSProjectImportForm
from work.task_query import compile_query

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db
PASSWORD = "correct-horse-battery-staple"


def _minimal_pdf_bytes() -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    return output.getvalue()


def _pdf_with_action_subtype(action_name: str, *, indirect_action_name: bool = False) -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    s_val = NameObject(action_name)
    if indirect_action_name:
        s_val = writer._add_object(s_val)
    action = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Action"),
            NameObject("/S"): s_val,
            NameObject("/F"): TextStringObject("calc.exe"),
        }
    )
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject(
                [NumberObject(0), NumberObject(0), NumberObject(50), NumberObject(50)]
            ),
            NameObject("/A"): writer._add_object(action),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    writer.write(output)
    return output.getvalue()


def _pdf_with_active_annotation(subtype: str) -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject(subtype),
            NameObject("/Rect"): ArrayObject(
                [NumberObject(0), NumberObject(0), NumberObject(50), NumberObject(50)]
            ),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    writer.write(output)
    return output.getvalue()


def _pdf_with_acroform() -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([])})
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "payload",
    [
        _pdf_with_action_subtype("/Launch"),
        _pdf_with_action_subtype("/Launch", indirect_action_name=True),
        _pdf_with_action_subtype("/SubmitForm"),
        _pdf_with_action_subtype("/GoToR"),
        _pdf_with_action_subtype("/ImportData"),
        _pdf_with_action_subtype("/JavaScript"),
        _pdf_with_active_annotation("/RichMedia"),
        _pdf_with_active_annotation("/FileAttachment"),
        _pdf_with_acroform(),
    ],
)
def test_passive_pdf_validators_reject_active_action_values_subtypes_and_forms(payload):
    upload = SimpleUploadedFile("active.pdf", payload, content_type="application/pdf")
    with pytest.raises(ValidationError):
        inspect_evidence_file(upload)
    upload.seek(0)
    with pytest.raises(ValidationError):
        inspect_safe_pdf(upload)


def test_passive_pdf_validators_accept_clean_pdf():
    upload = SimpleUploadedFile("clean.pdf", _minimal_pdf_bytes(), content_type="application/pdf")
    inspect_evidence_file(upload)
    upload.seek(0)
    inspect_safe_pdf(upload)


def _sparse_xlsx_bytes(*, cell_ref: str) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<dimension ref="A1:{cell_ref}"/>'
            f'<sheetData><row r="1"><c r="{cell_ref}" t="inlineStr"><is><t>x</t></is></c></row></sheetData>'
            "</worksheet>",
        )
    return output.getvalue()


@pytest.mark.parametrize("cell_ref", ["XFD50", "A100000"])
def test_scf_xlsx_guard_and_extractor_reject_sparse_grid_amplification_bomb(cell_ref):
    raw = _sparse_xlsx_bytes(cell_ref=cell_ref)
    assert len(raw) < 4096
    with pytest.raises(ValidationError, match="dimensions"):
        validate_safe_xlsx(raw, filename="bomb.xlsx")
    book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        with pytest.raises(ValueError, match="dimensions"):
            list(_bounded_rows(book["Sheet1"]))
    finally:
        book.close()


def test_parse_scf_csv_enforces_max_catalog_size():
    oversized = b"a" * (MAX_CATALOG_SIZE + 1)
    with pytest.raises(CatalogParseError):
        parse_scf_csv(oversized)


def _restricted_and_open_assessments(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    program = ComplianceProgram.objects.create(code="VIS-PROG", name="Visibility Program", unit=unit)
    baseline, _item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()

    restricted_campaign = start_campaign(
        program=program,
        name="Restricted Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
        visibility={"visibility": Visibility.TEAM},
    )
    restricted_assessment = restricted_campaign.assessments.get()
    secret_evidence = create_evidence(
        actor=manager,
        program=program,
        assessment=restricted_assessment,
        title="Confidential Incident Postmortem",
        upload=evidence_file("https://intranet.example/secret.pdf"),
        valid_until=today + timedelta(days=200),
    )
    type(restricted_assessment).objects.filter(pk=restricted_assessment.pk).update(
        state=AssessmentState.APPROVED, result="CONFORMS", approved_by=manager, approved_at=timezone.now()
    )
    type(restricted_campaign).objects.filter(pk=restricted_campaign.pk).update(status="COMPLETED")

    open_campaign = start_campaign(
        program=program,
        name="Open Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
        visibility={"visibility": Visibility.UNIT},
    )
    open_assessment = open_campaign.assessments.get()
    type(open_assessment).objects.filter(pk=open_assessment.pk).update(executor=outsider)
    open_assessment.refresh_from_db()
    return manager, outsider, program, restricted_assessment, secret_evidence, open_assessment


def test_restricted_campaign_evidence_cannot_be_reused_or_superseded_by_outsider(
    client, catalog_factory, user_factory, unit
):
    _manager, outsider, program, _restricted_assessment, secret_evidence, open_assessment = (
        _restricted_and_open_assessments(catalog_factory, user_factory, unit)
    )

    assert secret_evidence not in list(reusable_evidence(open_assessment, user=outsider))
    with pytest.raises(ValidationError):
        reuse_evidence(actor=outsider, assessment=open_assessment, source=secret_evidence)

    form = EvidenceForm(assessment=open_assessment, user=outsider)
    assert secret_evidence not in form.fields["supersedes"].queryset
    with pytest.raises(ValidationError):
        create_evidence(
            actor=outsider,
            program=program,
            assessment=open_assessment,
            title="Attempted supersede",
            upload=evidence_file("https://intranet.example/other.pdf"),
            supersedes=secret_evidence,
        )

    client.force_login(outsider)
    execute_url = reverse("compliance:assessment-execute", args=[open_assessment.pk])
    page = client.get(execute_url)
    assert page.status_code == 200
    assert str(secret_evidence.pk) not in page.content.decode()
    assert "Confidential Incident Postmortem" not in page.content.decode()

    client.post(
        execute_url,
        {
            "result": "CONFORMS",
            "summary": "Attempting reuse",
            "reuse_evidence": [str(secret_evidence.pk)],
            "runs-TOTAL_FORMS": "0",
            "runs-INITIAL_FORMS": "0",
            "runs-MIN_NUM_FORMS": "0",
            "runs-MAX_NUM_FORMS": "1000",
        },
    )
    assert not open_assessment.evidence.filter(reused_from=secret_evidence).exists()

    api_resp = client.post(
        "/api/v1/management/compliance/evidence/",
        {
            "assessment": str(open_assessment.pk),
            "title": "API supersede attempt",
            "file": evidence_file("https://intranet.example/api.pdf"),
            "supersedes": str(secret_evidence.pk),
        },
    )
    assert api_resp.status_code == 400


def test_restricted_campaign_deadline_extension_cannot_be_decided_by_outsider(
    client, catalog_factory, user_factory, unit
):
    manager, outsider, program, restricted_assessment, _secret_evidence, _open_assessment = (
        _restricted_and_open_assessments(catalog_factory, user_factory, unit)
    )
    today = timezone.localdate()
    finding = ComplianceFinding.objects.create(
        program=program,
        assessment=restricted_assessment,
        title="Restricted finding",
        description="Restricted finding details",
        severity=FindingSeverity.HIGH,
        owner=manager,
        remediation_due_date=today + timedelta(days=10),
    )
    extension = FindingDeadlineExtension.objects.create(
        finding=finding,
        kind=FindingDeadlineKind.REMEDIATION,
        status=DeadlineExtensionStatus.REQUESTED,
        previous_due_date=finding.remediation_due_date,
        requested_due_date=finding.remediation_due_date + timedelta(days=5),
        justification="Need additional testing time",
        requested_by=manager,
    )

    with pytest.raises(ValidationError):
        decide_deadline_extension(extension, outsider, approve=True, notes="Approved by outsider")

    client.force_login(outsider)
    url = reverse("compliance:finding-deadline-extension-decide", args=[extension.pk, "approve"])
    assert client.post(url, {"notes": "Approved"}).status_code == 404
    extension.refresh_from_db()
    assert extension.status == DeadlineExtensionStatus.REQUESTED


def test_mcp_key_cannot_access_release_executors_api_or_mcp_tools(client, user_factory, unit):
    admin = user_factory(role=Role.ADMIN)
    _token, raw = AccessToken.issue(
        user=admin,
        kind=AccessTokenKind.MCP,
        name="Admin MCP",
        allow_write=True,
        days=30,
        created_by=admin,
    )
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    assert client.get("/api/v1/management/releases/executors/", **headers).status_code == 403
    assert client.get("/api/v1/management/releases/executors.json", **headers).status_code == 403
    assert (
        client.post(
            "/api/v1/management/releases/executors/",
            json.dumps(
                {
                    "name": "Evil Executor",
                    "unit": str(unit.pk),
                    "manual": False,
                    "endpoint": "https://deploy.example/hook",
                    "secret": "x" * 40,
                }
            ),
            content_type="application/json",
            **headers,
        ).status_code
        == 403
    )

    mcp_resp = client.post(
        "/mcp",
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get", "arguments": {"path": "management/releases/executors"}},
            }
        ),
        content_type="application/json",
        **headers,
    )
    assert mcp_resp.status_code == 200
    assert mcp_resp.json()["result"]["isError"] is True


def test_release_executor_requires_new_secret_when_endpoint_changes(client, settings, user_factory, unit):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://deploy-a.example", "https://deploy-b.example"}
    admin = user_factory(role=Role.ADMIN)
    executor = ReleaseExecutor.objects.create(
        name="Primary Executor",
        unit=unit,
        manual=False,
        endpoint="https://deploy-a.example/run",
        secret="s" * 40,
    )
    client.force_login(admin)

    patch_resp = client.patch(
        f"/api/v1/management/releases/executors/{executor.pk}/",
        json.dumps({"endpoint": "https://deploy-b.example/run"}),
        content_type="application/json",
    )
    assert patch_resp.status_code == 400
    executor.refresh_from_db()
    assert executor.endpoint == "https://deploy-a.example/run"
    assert executor.secret == "s" * 40

    # Web form must also refuse endpoint change without a new secret.
    web_resp = client.post(
        reverse("management:release-edit", args=["executors", executor.pk]),
        {
            "name": executor.name,
            "unit": str(unit.pk),
            "endpoint": "https://deploy-b.example/run",
            "secret": "",
            "enabled": "on",
            "timeout_minutes": "30",
            "protocol_version": "1",
        },
    )
    assert web_resp.status_code == 200
    executor.refresh_from_db()
    assert executor.endpoint == "https://deploy-a.example/run"

    # Providing a new secret succeeds.
    ok_resp = client.patch(
        f"/api/v1/management/releases/executors/{executor.pk}/",
        json.dumps({"endpoint": "https://deploy-b.example/run", "secret": "n" * 40}),
        content_type="application/json",
    )
    assert ok_resp.status_code == 200
    executor.refresh_from_db()
    assert executor.endpoint == "https://deploy-b.example/run"
    assert executor.secret == "n" * 40


def test_email_api_private_only_allowlist_blocks_unapproved_public_origin(settings):
    settings.EMAIL_API_ALLOWED_ORIGINS = set()
    settings.EMAIL_API_ALLOWED_PRIVATE_ORIGINS = {"https://mail-api.internal.example"}

    cfg = EmailServiceConfiguration(
        transport=EmailTransport.REST_API,
        from_email="noreply@example.gov",
        api_provider=EmailApiProvider.GENERIC,
        api_endpoint="https://attacker.example/exfil",
        api_auth_type=EmailApiAuthType.BEARER,
        api_secret="token-secret-value",
    )
    with pytest.raises(ValidationError) as exc_info:
        cfg.clean()
    assert "api_endpoint" in exc_info.value.message_dict

    from core.email_transport import TransactionalEmail

    with pytest.raises(EmailDeliveryError):
        _deliver_rest_api(
            cfg,
            TransactionalEmail(
                to_email="user@example.gov",
                subject="Test",
                text_body="Body",
            ),
        )


@pytest.mark.parametrize(
    "query",
    [
        'cf.a__regex = ".*"',
        "(" * 25 + "status = TODO" + ")" * 25,
        "NOT " * 25 + "status = TODO",
    ],
)
def test_task_query_rejects_orm_lookup_injection_and_excessive_nesting(user_factory, query):
    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    with pytest.raises(ValidationError):
        compile_query(query, user)


@pytest.mark.parametrize("key", ["range", "regex", "isnull", "has_key", "contains"])
def test_task_query_reads_lookup_named_custom_field_as_literal_key(user_factory, key):
    # Field definitions accept these keys; the query must keep filtering on them as JSON keys.
    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    for query in (f"cf.{key} IS NOT EMPTY", f'cf.{key} = "x"', f"cf.{key} IN (1, 2) ORDER BY cf.{key}"):
        condition, order, _fields = compile_query(query, user)
        sql = str(Task.objects.filter(condition).order_by(*order).query)
        assert f'"{key}"' in sql
        list(Task.objects.filter(condition).order_by(*order))


def test_task_query_allows_normal_custom_field_filter(user_factory, unit):
    user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    condition, order, fields = compile_query('cf.severity = "High"', user)
    assert fields == {"cf.severity"}
    assert list(Task.objects.filter(condition).order_by(*order)) == []


def test_task_assignee_options_blocks_cross_unit_enumeration(client, user_factory, unit, other_unit):
    creator_a = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    _user_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    _global_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)

    client.force_login(creator_a)
    assert client.get(reverse("management:task-assignee-options"), {"unit": str(unit.pk)}).status_code == 200
    assert (
        client.get(reverse("management:task-assignee-options"), {"unit": str(other_unit.pk)}).status_code
        == 403
    )
    assert client.get("/api/v1/tasks/assignees/", {"unit": str(other_unit.pk)}).status_code == 403

    blank_api = client.get("/api/v1/tasks/assignees/")
    assert blank_api.status_code == 200
    assert blank_api.json()["results"] == []


def test_retired_architecture_element_and_relation_cannot_be_edited_back_to_draft(client, user_factory, unit):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    tomorrow = timezone.localdate() + timedelta(days=30)
    el_a = ArchitectureElement.objects.create(
        unit=unit,
        owner=architect,
        code="EL-A",
        title="Element A",
        description="Element A description",
        source_evidence="Baseline review",
        kind=ArchitectureElement.Kind.GAP,
        state="RETIRED",
        next_review=tomorrow,
    )
    el_b = ArchitectureElement.objects.create(
        unit=unit,
        owner=architect,
        code="EL-B",
        title="Element B",
        description="Element B description",
        source_evidence="Baseline review",
        classification="INTERNAL",
        authoritative_source="https://ledger.example/data",
        kind=ArchitectureElement.Kind.DATA,
        state="VERIFIED",
        next_review=tomorrow,
    )
    rel = ArchitectureRelation.objects.create(
        unit=unit,
        owner=architect,
        title="Rel A-B",
        rationale="Initial link",
        source=el_a,
        target=el_b,
        kind="AFFECTS",
        state="RETIRED",
    )

    with pytest.raises(ValidationError):
        arch_service.save_record(architect, el_a, {"title": "Resurrected A"})
    with pytest.raises(ValidationError):
        arch_service.save_record(architect, rel, {"rationale": "Resurrected rel"})

    client.force_login(architect)
    assert (
        client.patch(
            f"/api/v1/governance/architecture/elements/{el_a.pk}/",
            json.dumps({"title": "Resurrected A"}),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/api/v1/governance/architecture/relations/{rel.pk}/",
            json.dumps({"rationale": "Resurrected rel"}),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert client.get(reverse("management:architecture-edit", args=["elements", el_a.pk])).status_code == 403
    detail = client.get(reverse("management:architecture-detail", args=["elements", el_a.pk]))
    assert detail.status_code == 200
    assert detail.context["can_edit"] is False

    el_a.refresh_from_db()
    rel.refresh_from_db()
    assert el_a.state == "RETIRED"
    assert rel.state == "RETIRED"


def test_restricted_process_cannot_be_linked_or_disclosed_via_continuity_indicator_or_planning_need(
    client, user_factory, unit
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    # Role with continuity, indicator, and planning-need CRUD + process READ only (not process manage).
    from django.db.models import Q

    custom_role = AccessRole.objects.create(code="CONTINUITY_KPI_USER", name="Continuity & KPI User")
    custom_role.capabilities.set(
        Capability.objects.filter(
            Q(code__startswith="governance.continuity.")
            | Q(code__startswith="governance.indicators.")
            | Q(code__startswith="governance.planning.")
            | Q(code="portfolio.processes.read")
        )
    )
    outsider = user_factory(role=custom_role.code, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.PROCESS_CATEGORY,
        code="CORE",
        defaults={"label": "Core"},
    )
    restricted_process = ITProcess.objects.create(
        code="PROC-SECRET",
        name="Classified Crisis Process",
        description="Classified process description",
        purpose="Crisis handling",
        category=category,
        inputs="Alert",
        outputs="Response",
        unit=unit,
        owner=owner,
        visibility=Visibility.TEAM,
        next_review=timezone.localdate() + timedelta(days=90),
    )
    strategy, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY,
        code="HOT",
        defaults={"label": "Hot standby"},
    )
    plan = ContinuityPlan.objects.create(
        code="CP-SECRET",
        title="Secret continuity plan",
        unit=unit,
        owner=owner,
        process=restricted_process,
        strategy=strategy,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        communication_plan="Comm plan",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    uom, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.INDICATOR_UNIT,
        code="PERCENT",
        defaults={"label": "Percent"},
    )
    indicator = PerformanceIndicator.objects.create(
        code="IND-SECRET",
        name="Secret process indicator",
        unit=unit,
        owner=owner,
        process=restricted_process,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        direction=IndicatorDirection.AT_LEAST,
        periodicity=IndicatorPeriodicity.MONTHLY,
        description="Measures secret process",
        calculation_method="Count",
        unit_of_measure=uom,
        target_value=10,
        warning_value=5,
    )

    client.force_login(outsider)
    # Outsider cannot link the TEAM-restricted process via API.
    assert (
        client.post(
            "/api/v1/management/continuity/",
            json.dumps(
                {
                    "code": "CP-INJECT",
                    "title": "Injected",
                    "unit": str(unit.pk),
                    "owner": outsider.pk,
                    "process": str(restricted_process.pk),
                    "strategy": str(strategy.pk),
                    "activation_criteria": "Criteria",
                    "recovery_procedure": "Procedure",
                    "communication_plan": "Comm",
                    "next_review": str(timezone.localdate() + timedelta(days=60)),
                }
            ),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/management/indicators/",
            json.dumps(
                {
                    "code": "IND-INJECT",
                    "name": "Injected",
                    "unit": str(unit.pk),
                    "owner": outsider.pk,
                    "process": str(restricted_process.pk),
                    "management_level": "OPERATIONAL",
                    "nature": "OUTPUT",
                    "direction": IndicatorDirection.AT_LEAST,
                    "periodicity": IndicatorPeriodicity.MONTHLY,
                    "description": "Desc",
                    "calculation_method": "Calc",
                    "unit_of_measure": str(uom.pk),
                    "target_value": "10.00",
                    "warning_value": "5.00",
                }
            ),
            content_type="application/json",
        ).status_code
        == 400
    )

    # Reading existing plans/indicators redacts the restricted process in API and web UI.
    plan_api = client.get(f"/api/v1/management/continuity/{plan.pk}/")
    assert plan_api.status_code == 200
    assert plan_api.json()["process"] is None

    ind_api = client.get(f"/api/v1/management/indicators/{indicator.pk}/")
    assert ind_api.status_code == 200
    assert ind_api.json()["process"] is None

    plan_html = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    assert "Classified Crisis Process" not in plan_html
    ind_html = client.get(reverse("management:indicator-detail", args=[indicator.pk])).content.decode()
    assert "Classified Crisis Process" not in ind_html
    list_html = client.get(reverse("management:indicator-list")).content.decode()
    assert "IND-SECRET" in list_html
    assert "PROC-SECRET" not in list_html
    for term in ("PROC-SECRET", "Classified Crisis"):
        search_html = client.get(reverse("management:indicator-list"), {"q": term}).content.decode()
        assert "IND-SECRET" not in search_html

    # PlanningNeed API also rejects linking a TEAM-restricted process and preserves hidden links on update.
    body = GovernanceBody.objects.create(code="CG-SEC", name="Security Committee", unit=unit)
    cycle = PlanningCycle.objects.create(
        code="CYC-SEC",
        title="Security Cycle",
        template=PlanningTemplate.objects.get(code="STANDARD"),
        scope="SELECTED_UNITS",
        owner=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=owner,
    )
    cycle.covered_units.add(unit)
    PlanningTeamMember.objects.create(
        cycle=cycle, user=outsider, unit=unit, role=PlanningTeamRole.COLLABORATOR, active=True
    )
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Standard methodology",
        organizational_strategies="Org strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=90),
        created_by=owner,
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Need campaign",
        instructions="Submit needs",
        starts_on=timezone.localdate() - timedelta(days=1),
        ends_on=timezone.localdate() + timedelta(days=30),
        state="OPEN",
        created_by=owner,
    )
    need = PlanningNeed.objects.create(
        campaign=campaign,
        unit=unit,
        requester=outsider,
        code="NEED-SEC-1",
        category="SERVICE",
        title="Existing need",
        description="Desc",
        justification="Need justification",
        expected_outcome="Expected outcome",
    )
    need.processes.add(restricted_process)

    need_get = client.get(f"/api/v1/management/planning/needs/{need.pk}/")
    assert need_get.status_code == 200
    assert str(restricted_process.pk) not in need_get.json()["processes"]

    # Attempting to link the restricted process on create fails with 400.
    assert (
        client.post(
            "/api/v1/management/planning/needs/",
            json.dumps(
                {
                    "campaign": str(campaign.pk),
                    "unit": str(unit.pk),
                    "code": "NEED-SEC-2",
                    "category": "SERVICE",
                    "title": "Injected need",
                    "description": "Desc",
                    "justification": "Justification",
                    "expected_outcome": "Outcome",
                    "processes": [str(restricted_process.pk)],
                }
            ),
            content_type="application/json",
        ).status_code
        == 400
    )

    # Updating unrelated fields preserves the hidden process link.
    need_patch = client.patch(
        f"/api/v1/management/planning/needs/{need.pk}/",
        json.dumps({"title": "Updated title", "processes": []}),
        content_type="application/json",
    )
    assert need_patch.status_code == 200
    assert need.processes.filter(pk=restricted_process.pk).exists()


def test_import_forms_reject_oversized_files_before_reading():
    oversized = SimpleUploadedFile("large.csv", b"x", content_type="text/csv")
    oversized.size = 6 * 1024 * 1024
    fin_form = FinancialImportForm(files={"file": oversized})
    assert not fin_form.is_valid()
    assert "file" in fin_form.errors

    oversized_xml = SimpleUploadedFile("large.xml", b"<Project/>", content_type="application/xml")
    oversized_xml.size = 6 * 1024 * 1024
    msp_form = MSProjectImportForm(files={"file": oversized_xml})
    assert not msp_form.is_valid()
    assert "file" in msp_form.errors


def test_password_change_is_throttled_and_revokes_personal_mcp_tokens(client, user_factory):
    user = user_factory(username="local.throttle", role=Role.VIEWER)
    UserIdentity.objects.update_or_create(
        user=user,
        defaults={"source": UserIdentitySource.LOCAL, "must_change_password": False},
    )
    token, _raw = AccessToken.issue(
        user=user,
        kind=AccessTokenKind.MCP,
        name="Personal MCP",
        allow_write=False,
        days=30,
        created_by=user,
    )
    client.force_login(user)
    url = reverse("password-change")
    new_pw = "Another-Strong-Passphrase-9876!"

    for _ in range(5):
        resp = client.post(
            url,
            {"old_password": "wrong-password", "new_password1": new_pw, "new_password2": new_pw},
        )
        assert resp.status_code == 200

    # 6th attempt is throttled even with the real current password, without checking it.
    with patch.object(type(user), "check_password", autospec=True) as check_password:
        throttled = client.post(
            url,
            {"old_password": "wrong-password", "new_password1": new_pw, "new_password2": new_pw},
        )
    assert throttled.status_code == 200
    check_password.assert_not_called()
    assert "Many authentication attempts" in throttled.content.decode()
    user.refresh_from_db()
    assert user.check_password(PASSWORD)

    # Once throttle clears, changing password succeeds and revokes active MCP tokens.
    from core.models import AuthenticationThrottle

    AuthenticationThrottle.objects.all().delete()
    ok = client.post(
        url,
        {"old_password": PASSWORD, "new_password1": new_pw, "new_password2": new_pw},
    )
    assert ok.status_code == 302
    token.refresh_from_db()
    assert token.revoked_at is not None


def test_weasyprint_pdf_helper_disables_url_fetching(tmp_path):
    from core.pdf import DENY_URL_FETCHER

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_LOCAL_CONTENT")
    pdf_bytes = render_pdf_from_html('<html lang="en"><body><p>Safe report</p></body></html>')
    assert pdf_bytes.startswith(b"%PDF-")

    with patch.object(DENY_URL_FETCHER, "fetch", wraps=DENY_URL_FETCHER.fetch) as spy:
        pdf_with_img = render_pdf_from_html(
            f'<html lang="en"><body><img src="file://{secret_file}" alt="x">'
            '<link rel="stylesheet" href="https://attacker.invalid/style.css"></body></html>'
        )
    assert pdf_with_img.startswith(b"%PDF-")
    assert spy.call_count >= 2
    assert b"TOP_SECRET_LOCAL_CONTENT" not in pdf_with_img


def test_csp_swagger_cache_and_import_detail_query_hardening(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    client.force_login(user)

    docs_script = client.get("/api/v1/docs/?script=")
    assert docs_script.status_code == 200
    assert "no-store" in docs_script.get("Cache-Control", "")
    csp = docs_script["Content-Security-Policy"]
    assert "object-src 'none'" in csp
    assert csp.endswith("form-action 'self'")

    batch = ImportBatch.objects.create(
        original_name="contracts.csv",
        uploaded_by=user,
        status=ImportStatus.PROCESSING,
    )
    resp = client.get(
        reverse("management:import-detail", args=[batch.pk]),
        {"row_status": "VALID&scope_unit=evil"},
    )
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "scope_unit=evil" not in body
