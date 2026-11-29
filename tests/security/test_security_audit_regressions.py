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


# --- Round 2 Security Audit Regression Tests (F-001 through F-023) ---


def test_restricted_process_instances_and_incidents_blocked_in_rest_api_and_engine(
    client, user_factory, unit
):
    from governance.bpms_models import ProcessDeployment, ProcessIncident, ProcessInstance
    from governance.services import bpms_engine

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="proc-owner")
    outsider = user_factory(role=Role.AUDITOR, unit=unit, username="proc-outsider")
    # Grant outsider read + execute without update/manage on processes in the same unit.
    exec_role = AccessRole.objects.create(code="proc_exec_only", name="Process Exec Only")
    exec_role.capabilities.set(
        Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    from core.models import RoleAssignment

    RoleAssignment.objects.filter(user=outsider).delete()
    RoleAssignment.objects.create(user=outsider, role=exec_role, unit=unit)

    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.PROCESS_CATEGORY,
        code="CORE",
        defaults={"label": "Core"},
    )
    restricted = ITProcess.objects.create(
        code="PROC-INST-SEC",
        name="Secret Internal Investigation Process",
        description="Classified process description",
        purpose="Investigation",
        category=category,
        inputs="Alert",
        outputs="Report",
        unit=unit,
        owner=owner,
        next_review=timezone.localdate() + timedelta(days=90),
        visibility=Visibility.TEAM,
    )
    from governance.bpm_models import ProcessCycle, ProcessModelRevision

    cycle = ProcessCycle.objects.create(
        process=restricted,
        unit=unit,
        owner=owner,
        created_by=owner,
        title="Cycle 1",
        problem="Problem",
        expected_outcome="Outcome",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    revision = ProcessModelRevision.objects.create(
        cycle=cycle,
        version_process=restricted,
        purpose="AS_IS",
        title="Model v1",
        xml="<definitions/>",
        digest="a" * 64,
        created_by=owner,
        edited_by=owner,
    )
    deployment = ProcessDeployment.objects.create(
        revision=revision,
        process=restricted,
        graph={"starts": ["start_1"], "nodes": {"start_1": {"kind": "startEvent", "event": None}}},
        digest="a" * 64,
    )
    instance = ProcessInstance.objects.create(
        process=restricted,
        unit=unit,
        deployment=deployment,
        state=ProcessInstance.State.RUNNING,
        started_by=owner,
        variables={"confidential_case": "CASE-999"},
    )
    incident = ProcessIncident.objects.create(
        instance=instance,
        element_id="task_1",
        kind=ProcessIncident.Kind.HTTP,
        message="Sensitive connector failure",
    )

    assert not bpms_engine.can_start_manually(outsider, restricted)
    assert not bpms_engine.can_read_data(outsider, instance)
    assert bpms_engine.can_start_manually(owner, restricted)

    client.force_login(outsider)
    inst_list = client.get("/api/v1/portfolio/processes/instances/")
    assert inst_list.status_code == 200
    assert str(instance.pk) not in {row["id"] for row in inst_list.json()["results"]}
    assert client.get(f"/api/v1/portfolio/processes/instances/{instance.pk}/").status_code == 404

    inc_list = client.get("/api/v1/portfolio/processes/incidents/")
    assert inc_list.status_code == 200
    assert str(incident.pk) not in {row["id"] for row in inc_list.json()["results"]}
    assert client.get(f"/api/v1/portfolio/processes/incidents/{incident.pk}/").status_code == 404


def test_restricted_process_hidden_from_topology_nodes_edges_and_architecture(client, user_factory, unit):
    from governance.models import NodeKind, TopologyNode
    from governance.services.topology import scoped_topology_nodes

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="topo-owner")
    outsider = user_factory(role=Role.AUDITOR, unit=unit, username="topo-outsider")
    topo_role = AccessRole.objects.create(code="topo_reader_only", name="Topology Reader Only")
    topo_role.capabilities.set(Capability.objects.filter(code__in=["portfolio.topology.read"]))
    from core.models import RoleAssignment

    RoleAssignment.objects.filter(user=outsider).delete()
    RoleAssignment.objects.create(user=outsider, role=topo_role, unit=unit)
    RoleAssignment.objects.create(user=owner, role=topo_role, unit=unit)

    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.PROCESS_CATEGORY,
        code="CORE",
        defaults={"label": "Core"},
    )
    restricted = ITProcess.objects.create(
        code="PROC-TOPO-SEC",
        name="Confidential Continuity Drill Process",
        description="Classified process description",
        purpose="Continuity",
        category=category,
        inputs="Trigger",
        outputs="Recovery",
        unit=unit,
        owner=owner,
        next_review=timezone.localdate() + timedelta(days=90),
        visibility=Visibility.TEAM,
    )
    node = TopologyNode.objects.filter(process=restricted).first()
    if node is None:
        node = TopologyNode.objects.create(
            kind=NodeKind.PROCESS,
            label=restricted.name,
            unit=unit,
            process=restricted,
        )

    from core.models import CapabilityCode
    from core.permissions import action_capability_candidates

    read_roles = action_capability_candidates(CapabilityCode.TOPOLOGY_MANAGE, "read")
    assert not scoped_topology_nodes(outsider, roles=read_roles).filter(pk=node.pk).exists()
    assert scoped_topology_nodes(owner, roles=read_roles).filter(pk=node.pk).exists()

    client.force_login(outsider)
    inv = client.get("/api/v1/management/topology/inventory/")
    assert inv.status_code == 200
    assert str(node.pk) not in {row["id"] for row in inv.json()["results"]}
    assert client.get(f"/api/v1/management/topology/inventory/{node.pk}/").status_code == 404


def test_local_admin_mfa_policy_and_totp_enrollment_rotates_session(client, user_factory, settings):
    import pyotp
    from django.core.management import call_command

    from core.encryption import decrypt
    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY, requires_totp
    from core.models import TotpCredential
    from tests.support.access_tokens import mcp_key, rpc

    admin = user_factory(role=Role.ADMIN, username="local-admin-mfa")
    credentials = {"username": admin.username, "password": "correct-horse-battery-staple"}
    assert not requires_totp(admin)
    assert client.post(reverse("login"), credentials).status_code == 302
    client.logout()
    old_key, _ = mcp_key(admin)

    call_command("authorize_mfa_enrollment", admin.username, stdout=io.StringIO())
    admin.refresh_from_db()
    assert not admin.is_superuser and not admin.is_staff
    assert requires_totp(admin)
    settings.MFA_REQUIRED_FOR_LOCAL_ADMINS = True
    login = client.post(reverse("login"), credentials)
    assert login["Location"] == reverse("totp-setup")
    resp = client.get("/account/mfa/setup/")
    assert resp.status_code == 200
    before_key = client.session.session_key

    secret = decrypt(client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["secret"])
    done = client.post("/account/mfa/setup/", {"totp": pyotp.TOTP(secret).now()})
    assert done.status_code == 302
    assert TotpCredential.objects.filter(user=admin).exists()
    assert client.session.session_key != before_key
    old_key.refresh_from_db()
    assert old_key.revoked_at is not None

    issued = client.post(reverse("management:my-mcp-keys"), {"name": "Enrolled admin", "days": 7})
    assert issued.status_code == 200
    client.logout()
    assert rpc(client, issued.context["raw"], "ping").status_code == 200


def test_smtp_ssrf_controls_and_generic_email_api_fail_closed_in_production(monkeypatch, settings):
    from core.models import EmailSmtpSecurity
    from core.outbound import resolve_smtp_host

    settings.DEBUG = False
    settings.EMAIL_API_ALLOWED_ORIGINS = set()
    settings.EMAIL_API_ALLOWED_PRIVATE_ORIGINS = set()
    settings.EMAIL_ALLOW_INSECURE_SMTP = False

    # Cleartext SMTP rejected in production even without a password.
    cleartext_cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.SMTP,
        from_email="noreply@example.gov",
        smtp_host="relay.example.gov",
        smtp_port=587,
        smtp_security=EmailSmtpSecurity.NONE,
        smtp_password="",
    )
    with pytest.raises(ValidationError) as exc_info:
        cleartext_cfg.clean()
    assert "smtp_security" in exc_info.value.message_dict

    # Non-standard SMTP ports blocked by default.
    bad_port_cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.SMTP,
        from_email="noreply@example.gov",
        smtp_host="relay.example.gov",
        smtp_port=6379,
        smtp_security=EmailSmtpSecurity.STARTTLS,
    )
    with pytest.raises(ValidationError) as port_exc:
        bad_port_cfg.clean()
    assert "smtp_port" in port_exc.value.message_dict

    # SMTP host and private CIDR allowlists enforced.
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("10.99.0.5", port))],
    )
    with pytest.raises(ValidationError, match="not approved"):
        resolve_smtp_host("other.internal", 587, allowed_hosts={"relay.internal"})
    with pytest.raises(ValidationError, match="unauthorized network"):
        resolve_smtp_host("relay.internal", 587, allowed_private_cidrs=["10.1.0.0/16"])
    assert resolve_smtp_host("relay.internal", 587, allowed_private_cidrs=["10.99.0.0/16"]) == "10.99.0.5"

    # Generic REST API fails closed in production when allowlists are empty.
    generic_cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.REST_API,
        from_email="noreply@example.gov",
        api_provider=EmailApiProvider.GENERIC,
        api_endpoint="https://external.example.com/send",
        api_auth_type=EmailApiAuthType.BEARER,
        api_secret="secret-token-value",
    )
    with pytest.raises(ValidationError) as api_exc:
        generic_cfg.clean()
    assert "api_endpoint" in api_exc.value.message_dict

    from core.email_transport import TransactionalEmail

    with pytest.raises(EmailDeliveryError):
        _deliver_rest_api(
            generic_cfg,
            TransactionalEmail(to_email="user@example.gov", subject="Test", text_body="Body"),
        )


def test_acquisition_api_upload_rejects_non_csv_and_pe_binaries(client, user_factory):
    from governance.acquisition_models import (
        AcquisitionCatalog,
        AcquisitionImportProfile,
        AcquisitionNature,
    )

    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="acq-api-sec")
    catalog = AcquisitionCatalog.objects.create(
        name="Security Test Catalog",
        identifier="SEC-CAT-01",
        nature=AcquisitionNature.GOODS,
    )
    profile = AcquisitionImportProfile.objects.create(
        name="Default CSV",
        mapping={"code": "code", "description": "description"},
    )
    client.force_login(user)

    pe_file = SimpleUploadedFile("payload.csv", b"MZ\x90\x00\x03\x00\x00\x00", content_type="text/csv")
    resp_pe = client.post(
        f"/api/v1/portfolio/acquisition-catalogs/{catalog.pk}/upload/",
        {"file": pe_file, "profile": str(profile.pk)},
    )
    assert resp_pe.status_code == 400

    html_file = SimpleUploadedFile("page.html", b"<html><body>x</body></html>", content_type="text/html")
    resp_html = client.post(
        f"/api/v1/portfolio/acquisition-catalogs/{catalog.pk}/upload/",
        {"file": html_file, "profile": str(profile.pk)},
    )
    assert resp_html.status_code == 400


def test_deeply_nested_json_returns_400_on_oauth_register_mcp_and_drf(client, user_factory):
    nested = ('{"a":' * 200) + "{}" + ("}" * 200)
    reg = client.post("/oauth/register", data=nested, content_type="application/json")
    assert reg.status_code == 400

    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="nested-json-user")
    client.force_login(user)
    api_resp = client.post("/api/v1/portfolio/processes/", data=nested, content_type="application/json")
    assert api_resp.status_code == 400

    from core.models import GovernanceSettings

    gs = GovernanceSettings.load()
    gs.mcp_enabled = True
    gs.save()
    _key, raw = AccessToken.issue(
        user=user, kind=AccessTokenKind.MCP, name="nested", days=7, allow_write=False, created_by=user
    )
    mcp_resp = client.post(
        "/mcp",
        data=nested,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert mcp_resp.status_code == 400


def test_oauth_consent_displays_full_custom_scheme_sets_no_store_and_invalidates_code_on_password_change(
    client, user_factory
):
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlsplit

    from core.models import GovernanceSettings

    gs = GovernanceSettings.load()
    gs.mcp_enabled = True
    gs.save()
    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="oauth-sec-user")
    user.set_password(PASSWORD)
    user.save()

    reg = client.post(
        "/oauth/register",
        data=json.dumps(
            {
                "client_name": "Custom App",
                "redirect_uris": ["com.attacker.app://igovmanager.gov.br/callback"],
            }
        ),
        content_type="application/json",
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]

    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth_url = (
        f"{reverse('management:mcp-oauth-authorize')}?client_id={client_id}"
        f"&redirect_uri=com.attacker.app://igovmanager.gov.br/callback"
        f"&response_type=code&code_challenge={challenge}&code_challenge_method=S256"
    )

    client.force_login(user)
    consent = client.get(auth_url)
    assert consent.status_code == 200
    assert "no-store" in consent.get("Cache-Control", "")
    # Full custom scheme must be visible, not just the spoofed netloc.
    assert "com.attacker.app://igovmanager.gov.br" in consent.content.decode()

    initial_key_id = consent.context["form"].fields["key_id"].initial
    approved = client.post(auth_url, {"name": "Custom App", "days": "7", "key_id": initial_key_id})
    assert approved.status_code == 302
    assert "no-store" in approved.get("Cache-Control", "")
    code = parse_qs(urlsplit(approved["Location"]).query)["code"][0]

    # Password change must invalidate the in-flight authorization code.
    user.set_password("another-very-strong-passphrase-2026")
    user.save()
    exchanged = client.post(
        "/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": "com.attacker.app://igovmanager.gov.br/callback",
            "code_verifier": verifier,
        },
    )
    assert exchanged.status_code == 400
    assert exchanged.json()["error"] == "invalid_grant"


def test_admin_password_change_redirects_to_hardened_account_password_change(client, user_factory):
    import pyotp

    from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
    from core.models import TotpCredential

    admin = user_factory(superuser=True, username="admin-pw-redirect")
    TotpCredential.objects.create(user=admin, secret=pyotp.random_base32(), confirmed_at=timezone.now())
    client.force_login(admin)
    session = client.session
    session[MFA_VERIFIED_USER_SESSION_KEY] = str(admin.pk)
    session.save()

    resp = client.get("/admin/password_change/")
    assert resp.status_code == 302
    assert resp["Location"] == reverse("password-change")


def test_authenticated_responses_and_middleware_headers_and_request_id(client, user_factory, caplog):
    # Early-returned invalid bearer token still carries CSP, X-Frame-Options, and X-Request-ID.
    with caplog.at_level("WARNING", logger="govtic.security"):
        bad = client.get("/api/v1/", HTTP_AUTHORIZATION="Bearer invalid-token-value")
    assert bad.status_code == 401
    assert "X-Request-ID" in bad
    assert "Content-Security-Policy" in bad
    assert bad.get("X-Frame-Options") == "DENY"
    assert "no-store" in bad.get("Cache-Control", "")
    assert any(
        getattr(rec, "security_event", "") == "ACCESS_TOKEN_REJECTED"
        and getattr(rec, "path", "") == "/api/v1/"
        for rec in caplog.records
    )

    # Health endpoint carries nosniff + X-Frame-Options + no-store.
    live = client.get("/account/live/")
    assert live.status_code == 200
    assert live.get("X-Content-Type-Options") == "nosniff"
    assert live.get("X-Frame-Options") == "DENY"
    assert live.get("Cache-Control") == "no-store"

    # Authenticated management HTML sets private, no-store and omits ETag.
    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="cache-hdr-user")
    client.force_login(user)
    page = client.get(reverse("management:index"), follow=True)
    assert page.status_code == 200
    assert "no-store" in page.get("Cache-Control", "")
    assert "ETag" not in page


def test_background_job_fail_and_admin_sanitize_secrets():
    from django.contrib.admin.sites import AdminSite

    from core.admin import BackgroundJobAdmin
    from core.models import BackgroundJob

    job, _created = BackgroundJob.enqueue(
        "email.send", {"api_secret": "top-secret-123", "recipient": "a@b.gov"}
    )
    claimed = BackgroundJob.claim("worker-test")
    assert claimed is not None and claimed.pk == job.pk
    claimed.fail(
        RuntimeError(
            "Upstream failed: Authorization Bearer eyJhbGciOi.secret.token password=hunter2 "
            'secret="quoted-secret-val" {"api_key": "json-key-999", "ok": true}'
        )
    )
    claimed.refresh_from_db()
    assert "eyJhbGciOi" not in claimed.last_error
    assert "hunter2" not in claimed.last_error
    assert "quoted-secret-val" not in claimed.last_error
    assert "json-key-999" not in claimed.last_error
    assert "[protected]" in claimed.last_error

    admin_view = BackgroundJobAdmin(BackgroundJob, AdminSite())
    assert "last_error" not in admin_view.search_fields
    assert "last_error" in admin_view.exclude
    assert "top-secret-123" not in str(admin_view.sanitized_payload(claimed))


def test_glpi_ci_sync_allowlists_topology_node_metadata():
    from integrations.models import ExternalEntityType, ExternalMapping, GLPIConnection
    from integrations.sync import _apply_observed_external

    conn = GLPIConnection.objects.create(
        name="GLPI Test",
        base_url="https://glpi.example",
        api_version="v1",
        app_token="app-tok",
        user_token="usr-tok",
    )
    mapping = ExternalMapping.objects.create(
        connection=conn,
        entity_type=ExternalEntityType.CI,
        external_type="Computer",
        external_id="42",
    )
    node = _apply_observed_external(
        mapping,
        {"label": "App Server 01", "active": True},
        raw={
            "id": 42,
            "name": "App Server 01",
            "serial": "SN-123",
            "unexpected_secret_plugin": "SHOULD_NOT_BE_STORED",
            "nested_blob": {"huge": ["x"] * 50},
        },
    )
    assert node.metadata["serial"] == "SN-123"
    assert "unexpected_secret_plugin" not in node.metadata
    assert "nested_blob" not in node.metadata


def test_office_xlm_dde_bpms_double_encoding_and_nginx_tls_hardening():
    from pathlib import Path

    from governance.services.bpms_compile import _path

    # Excel 4.0 XLM macro sheet rejected.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
        zf.writestr("xl/macrosheets/sheet1.xml", "<macrosheet/>")
    with pytest.raises(ValidationError):
        inspect_evidence_file(SimpleUploadedFile("xlm.xlsx", buf.getvalue()))

    # Word DDEAUTO field rejected.
    doc_buf = io.BytesIO()
    with zipfile.ZipFile(doc_buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "word/document.xml",
            "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
            "<w:instrText>DDEAUTO c:\\windows\\system32\\cmd.exe</w:instrText></w:document>",
        )
    with pytest.raises(ValidationError):
        inspect_evidence_file(SimpleUploadedFile("dde.docx", doc_buf.getvalue()))

    # Excel DDE formulas rejected; pipes inside string literals or quoted sheet names stay accepted.
    def make_xlsx(formula: str) -> SimpleUploadedFile:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("xl/workbook.xml", "<workbook/>")
            zf.writestr("xl/worksheets/sheet1.xml", f"<worksheet><c><f>{formula}</f></c></worksheet>")
        return SimpleUploadedFile("sheet.xlsx", buf.getvalue())

    for formula in ("cmd|' /C calc'!A0", "SUM(1)+MSEXCEL|'\\..\\cmd.exe'!''"):
        with pytest.raises(ValidationError):
            inspect_evidence_file(make_xlsx(formula))
    inspect_evidence_file(make_xlsx("CONCAT(A1,\"|\",'a|b'!B1)"))

    # BPMS connector path rejects double-encoded traversal.
    assert _path("/cases/%252e%252e/admin") is not None
    assert _path("/cases?status=open") is None

    # Nginx TLS 1.2 cipher suites and scoped upload limits present.
    root = Path(__file__).resolve().parents[2]
    tls_conf = (root / "nginx/tls.conf").read_text()
    proxy_inc = (root / "nginx/proxy_locations.inc").read_text()
    assert "ssl_ciphers " in tls_conf and "ECDHE-RSA-AES256-GCM-SHA384" in tls_conf
    assert "admin/password_change" in proxy_inc
    assert "location ~ ^/oauth/(register|token)$" in proxy_inc
    assert "limit_req zone=oauth_limit burst=15" in proxy_inc
    assert "zone=oauth_limit:10m" in tls_conf
    assert "zone=oauth_limit:10m" in (root / "nginx/default.conf").read_text()
    assert "location ~ ^/account/(live|ready|health)/$" in proxy_inc


def test_compliance_report_quota_counts_processing_reports_in_api_and_view(
    client, user_factory, catalog_factory
):
    from compliance.models import ComplianceReport, ReportFormat, ReportStatus
    from core.models import BackgroundJob, JobStatus
    from tests.support.planning_helpers import plan_execution

    release, control, _ = catalog_factory()
    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="report-quota-user")
    program = ComplianceProgram.objects.create(code="QUOTA-PROG", name="Quota Program")
    baseline, _ = configured_baseline(program, release, control, user)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, user)

    # Four in-flight PROCESSING reports must trigger the active-report cap in both API and HTML view.
    reports = [
        ComplianceReport.objects.create(
            program=program,
            format=ReportFormat.CSV,
            status=ReportStatus.PROCESSING,
            requested_by=user,
        )
        for _ in range(4)
    ]

    client.force_login(user)
    api_resp = client.post(
        reverse("compliance-report-list"),
        data=json.dumps({"program": str(program.pk), "format": ReportFormat.CSV}),
        content_type="application/json",
    )
    assert api_resp.status_code == 400
    assert ComplianceReport.objects.filter(requested_by=user).count() == 4

    view_resp = client.post(
        reverse("compliance:report-request", args=[program.pk]),
        {"format": ReportFormat.CSV},
    )
    assert view_resp.status_code == 200
    assert ComplianceReport.objects.filter(requested_by=user).count() == 4

    for report in reports[:2]:
        BackgroundJob.objects.create(
            job_type="compliance.report.generate",
            payload={"report_id": str(report.pk)},
            unique_key=f"compliance-report:{report.pk}",
            status=JobStatus.DEAD,
        )
    api_resp = client.post(
        reverse("compliance-report-list"),
        data=json.dumps({"program": str(program.pk), "format": ReportFormat.CSV}),
        content_type="application/json",
    )
    assert api_resp.status_code == 201
    view_resp = client.post(
        reverse("compliance:report-request", args=[program.pk]),
        {"format": ReportFormat.CSV},
    )
    assert view_resp.status_code == 302
    assert ComplianceReport.objects.filter(requested_by=user).count() == 6


def test_my_mcp_keys_cross_user_key_id_does_not_500_or_leak_existence(client, user_factory):
    from core.models import GovernanceSettings

    gs = GovernanceSettings.load()
    gs.mcp_enabled = True
    gs.save()

    alice = user_factory(role=Role.GOVERNANCE_MANAGER, username="mcp-key-alice")
    bob = user_factory(role=Role.GOVERNANCE_MANAGER, username="mcp-key-bob")
    alice_token, _ = AccessToken.issue(
        user=alice,
        kind=AccessTokenKind.MCP,
        name="Alice key",
        days=7,
        allow_write=False,
        created_by=alice,
    )

    client.force_login(bob)
    resp = client.post(
        reverse("management:my-mcp-keys"),
        {"name": "Bob key", "days": "7", "key_id": alice_token.key_id},
    )
    assert resp.status_code == 200
    bob_token = AccessToken.objects.filter(user=bob, kind=AccessTokenKind.MCP).get()
    assert bob_token.key_id != alice_token.key_id


def test_csv_upload_accepts_plain_text_starting_with_mz():
    from governance.services.acquisitions import validate_csv_upload

    legitimate = SimpleUploadedFile(
        "mz_catalog.csv",
        b"MZ_CODE,DESCRIPTION\nMZ01,Office chair\n",
        content_type="text/csv",
    )
    validate_csv_upload(legitimate)

    pe_binary = SimpleUploadedFile(
        "mz_payload.csv",
        b"MZ\x90\x00\x03\x00\x00\x00",
        content_type="text/csv",
    )
    with pytest.raises(ValidationError):
        validate_csv_upload(pe_binary)


def test_docx_dde_detection_catches_standard_split_and_fldsimple_without_false_positive():
    def make_docx(document_xml: str) -> SimpleUploadedFile:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", document_xml)
        return SimpleUploadedFile("sample.docx", buf.getvalue())

    ns = "xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'"

    # Standard <w:instrText>DDE ... (no leading space).
    with pytest.raises(ValidationError):
        inspect_evidence_file(
            make_docx(
                f"<w:document {ns}><w:instrText>DDE c:\\windows\\system32\\cmd.exe</w:instrText></w:document>"
            )
        )

    # Split across adjacent <w:instrText> runs.
    with pytest.raises(ValidationError):
        inspect_evidence_file(
            make_docx(
                f"<w:document {ns}><w:instrText>DD</w:instrText>"
                f"<w:instrText>E c:\\windows\\system32\\cmd.exe</w:instrText></w:document>"
            )
        )

    # <w:fldSimple w:instr="DDE ..."> attribute.
    with pytest.raises(ValidationError):
        inspect_evidence_file(
            make_docx(f"<w:document {ns}><w:fldSimple w:instr='DDE c:\\windows\\cmd.exe'/></w:document>")
        )

    # Normal body prose mentioning either field name stays accepted.
    inspect_evidence_file(
        make_docx(
            f"<w:document {ns}><w:body><w:p><w:r><w:t>Notes on DDE and DDEAUTO.</w:t></w:r></w:p></w:body></w:document>"
        )
    )


def test_mcp_origin_validation_enforces_port_and_rejects_userinfo_or_path(client, user_factory):
    from core.models import GovernanceSettings

    gs = GovernanceSettings.load()
    gs.mcp_enabled = True
    gs.save()
    user = user_factory(role=Role.GOVERNANCE_MANAGER, username="mcp-origin-user")
    _key, raw = AccessToken.issue(
        user=user, kind=AccessTokenKind.MCP, name="origin-test", days=7, allow_write=False, created_by=user
    )
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    # Same origin succeeds.
    ok = client.post(
        "/mcp", data=payload, content_type="application/json", HTTP_ORIGIN="http://testserver", **headers
    )
    assert ok.status_code == 200

    # Different port or port 0 on an ALLOWED_HOSTS host is rejected.
    for bad_origin in ("http://testserver:9999", "http://testserver:0"):
        bad_port = client.post(
            "/mcp",
            data=payload,
            content_type="application/json",
            HTTP_ORIGIN=bad_origin,
            **headers,
        )
        assert bad_port.status_code == 403

    # Userinfo or path in Origin header is rejected.
    bad_userinfo = client.post(
        "/mcp", data=payload, content_type="application/json", HTTP_ORIGIN="http://evil@testserver", **headers
    )
    assert bad_userinfo.status_code == 403

    bad_path = client.post(
        "/mcp", data=payload, content_type="application/json", HTTP_ORIGIN="http://testserver/foo", **headers
    )
    assert bad_path.status_code == 403


def test_smtp_clean_enforces_allowed_hosts_invalid_cidr_and_error_redaction(monkeypatch, settings):
    from core.email_transport import _sanitize_email_error
    from core.models import EmailSmtpSecurity
    from core.outbound import resolve_smtp_host

    settings.SMTP_ALLOWED_HOSTS = {"relay.approved.gov"}
    unapproved = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.SMTP,
        from_email="noreply@example.gov",
        smtp_host="other.example.gov",
        smtp_port=587,
        smtp_security=EmailSmtpSecurity.STARTTLS,
    )
    with pytest.raises(ValidationError) as exc_info:
        unapproved.clean()
    assert "smtp_host" in exc_info.value.message_dict

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("10.99.0.5", port))],
    )
    with pytest.raises(ValidationError, match="Invalid SMTP private CIDR"):
        resolve_smtp_host("relay.approved.gov", 587, allowed_private_cidrs=["not-a-cidr"])

    # Host bits in CIDR accepted cleanly via strict=False.
    assert resolve_smtp_host("relay.approved.gov", 587, allowed_private_cidrs=["10.99.0.1/16"]) == "10.99.0.5"

    settings.EMAIL_HOST_PASSWORD = "env-smtp-secret-value"
    cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.REST_API,
        api_secret="api-secret-value",
        api_extra_headers={"X-Custom-Api-Key": "custom-header-secret", "X-Env": "production"},
    )
    redacted = _sanitize_email_error(
        cfg,
        'Error with env-smtp-secret-value, custom-header-secret, and {"api_key": "unconfigured-json-key"} '
        "in production",
    )
    assert "env-smtp-secret-value" not in redacted
    assert "custom-header-secret" not in redacted
    assert "unconfigured-json-key" not in redacted
    assert "production" in redacted
