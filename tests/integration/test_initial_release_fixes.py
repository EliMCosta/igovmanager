"""Regression tests for all issues identified in the initial-release readiness audit."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import reverse

from compliance.models import (
    CatalogImportFormat,
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditDiligence,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFReference,
    SCFReferenceSource,
)
from compliance.review_models import FindingDisposition
from core.models import ModuleConfiguration, Role
from core.module_access import MODULES, ModuleAvailability, current_availability
from governance.grc_models import RiskContingencyPlan
from governance.models import (
    Contract,
    GovernanceRisk,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
    Supplier,
)
from governance.services.architecture import require_module

INITIAL_RELEASE_ENABLED = {
    "section-governance",
    "governance-overview",
    "guiding_documents",
    "architecture",
    "decisions",
    "organization",
    "section-grc",
    "grc-overview",
    "risks",
    "compliance",
    "compliance-dashboard",
    "compliance-programs",
    "compliance-exceptions",
    "compliance-assessment",
    "compliance-campaigns",
    "compliance-assessments",
    "compliance-evidence",
    "compliance-external-audit",
    "compliance-external-audits",
    "compliance-external-reports",
    "compliance-results",
    "compliance-findings",
    "compliance-reports",
    "audit",
    "section-management",
    "tasks",
    "section-portfolio",
    "suppliers",
    "contracts",
    "contracts-register",
    "contract-reviews",
}
INITIAL_RELEASE_DISABLED = sorted(set(MODULES) - INITIAL_RELEASE_ENABLED)


@pytest.fixture
def initial_release_modules(db, settings):
    settings.ENABLE_ALL_MODULES_BY_DEFAULT = False
    availability = current_availability()
    assert {key for key in MODULES if availability.enabled(key)} == INITIAL_RELEASE_ENABLED
    assert not ModuleConfiguration.objects.exists()


@pytest.mark.django_db
def test_saved_all_enabled_selection_takes_precedence_over_release_defaults(initial_release_modules):
    with pytest.raises(PermissionDenied):
        require_module("projects")

    ModuleConfiguration.objects.create(disabled_keys=[])
    assert all(current_availability().enabled(key) for key in MODULES)
    require_module("projects")


@pytest.mark.django_db
def test_p0_1_risk_creation_without_owner_returns_form_error_not_500(client, user_factory, unit):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = ReferenceValue.objects.create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="OPS", label="Operational"
    )
    client.force_login(manager)
    response = client.post(
        reverse("management:risk-create"),
        {
            "code": "RSK-001",
            "title": "Risk without owner",
            "description": "Event description",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": "",
            "probability": "3",
            "impact": "4",
            "residual_probability": "2",
            "residual_impact": "3",
            "response": RiskResponse.MITIGATE,
            "treatment_plan": "Mitigation plan",
            "next_review": (date.today() + timedelta(days=90)).isoformat(),
            "status": "OPEN",
            "visibility": "INTERNAL",
        },
    )
    assert response.status_code == 200
    assert "owner" in response.context["form"].errors
    assert not GovernanceRisk.objects.filter(code="RSK-001").exists()

    risk = GovernanceRisk(
        code="RSK-002",
        title="Programmatic risk",
        description="Event",
        category=category,
        unit=unit,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Plan",
        next_review=date.today() + timedelta(days=30),
    )
    with pytest.raises(ValidationError) as exc:
        risk.clean()
    assert "owner" in exc.value.message_dict


@pytest.mark.django_db
def test_p0_1_other_holder_models_require_owner_in_clean(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = ReferenceValue.objects.create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="OPS2", label="Operational 2"
    )
    risk = GovernanceRisk.objects.create(
        code="RSK-010",
        title="Valid risk",
        description="Event",
        category=category,
        unit=unit,
        owner=manager,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Plan",
        next_review=date.today() + timedelta(days=30),
    )
    contingency = RiskContingencyPlan(risk=risk, title="Plan", trigger="Trigger", actions="Steps")
    with pytest.raises(ValidationError) as exc:
        contingency.clean()
    assert "owner" in exc.value.message_dict

    program = ComplianceProgram.objects.create(name="Prog", unit=unit)
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-1",
        title="Audit",
        audit_firm="TCU",
        starts_on=date.today(),
        registered_by=manager,
    )
    diligence = ExternalAuditDiligence(
        engagement=engagement,
        reference="DIL-1",
        title="Diligence",
        request_text="Text",
        received_on=date.today(),
        response_due_date=date.today() + timedelta(days=5),
    )
    with pytest.raises(ValidationError) as exc:
        diligence.clean()
    assert "owner" in exc.value.message_dict

    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REP-1",
        title="Audit report",
        issuer="TCU",
        issued_on=date.today(),
        received_on=date.today(),
        response_due_date=date.today() + timedelta(days=15),
        original_name="report.pdf",
        mime_type="application/pdf",
        size=10,
        sha256="a" * 64,
        registered_by=manager,
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="FND-1",
        title="Finding",
        description="Desc",
        remediation_due_date=date.today() + timedelta(days=30),
    )
    action = FindingAction(
        finding=finding,
        title="Action",
        description="Desc",
        due_date=date.today() + timedelta(days=10),
    )
    with pytest.raises(ValidationError) as exc:
        action.clean()
    assert "owner" in exc.value.message_dict


@pytest.mark.django_db
def test_p0_2_scf_import_ui_works_when_imports_module_is_disabled(
    client, user_factory, initial_release_modules
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    batch = SCFCatalogImport.objects.create(
        uploaded_by=manager,
        original_name="scf-2026.xlsx",
        import_format=CatalogImportFormat.XLSX,
        detected_version="2026.3",
    )
    client.force_login(manager)

    # Data -> Imports route remains blocked when imports is disabled.
    assert client.get(reverse("management:scf-import-detail", args=[batch.pk])).status_code == 403

    # Compliance catalog import page links to compliance:catalog-import-detail.
    upload_page = client.get(reverse("compliance:catalog-import-create"))
    assert upload_page.status_code == 200
    detail_url = reverse("compliance:catalog-import-detail", args=[batch.pk])
    assert detail_url in upload_page.content.decode()
    assert reverse("management:scf-import-detail", args=[batch.pk]) not in upload_page.content.decode()

    # Uploading a workbook redirects to compliance:catalog-import-detail (200 OK).
    with patch("compliance.services.scf_ui_import.enqueue_xlsx_import", return_value=batch):
        post_resp = client.post(
            reverse("compliance:catalog-import-create"),
            {
                "file": SimpleUploadedFile(
                    "scf.xlsx",
                    b"PK\x03\x04dummy",
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
    assert post_resp.status_code == 302
    assert post_resp["Location"].startswith(detail_url)
    assert client.get(detail_url).status_code == 200


@pytest.mark.django_db
def test_p1_1_export_menus_hidden_when_exports_disabled(client, user_factory, unit, initial_release_modules):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    export_prefix = "/manage/operation/exports/create/"
    for route in ("management:task-list", "management:risk-list", "compliance:finding-list"):
        resp = client.get(reverse(route))
        assert resp.status_code == 200, route
        assert export_prefix not in resp.content.decode(), route


@pytest.mark.django_db
def test_p1_2_architecture_hides_planning_tabs_and_disabled_element_kinds(
    client, user_factory, unit, initial_release_modules
):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)

    elements_resp = client.get(reverse("management:architecture"))
    assert elements_resp.status_code == 200
    elements_html = elements_resp.content.decode()
    assert reverse("management:architecture-list", args=["scenarios"]) not in elements_html
    assert reverse("management:architecture-list", args=["transitions"]) not in elements_html

    for kind in ("scenarios", "transitions"):
        list_resp = client.get(reverse("management:architecture-list", args=[kind]))
        assert list_resp.status_code == 200
        assert list_resp.context["can_create"] is False
        assert list_resp.context["disabled_dependency_notice"]
        assert client.get(reverse("management:architecture-create", args=[kind])).status_code == 403

    create_resp = client.get(reverse("management:architecture-create", args=["elements"]))
    assert create_resp.status_code == 200
    allowed_kinds = {value for value, _ in create_resp.context["heading_choice"]["choices"]}
    assert "RESOURCE" not in allowed_kinds
    assert "VALUE_STREAM" not in allowed_kinds
    assert "CAPABILITY" in allowed_kinds
    form = create_resp.context["form"]
    assert "resource" not in form.fields
    assert "value_stream" not in form.fields
    assert "objectives" not in form.fields

    assert 'value="RESOURCE"' not in elements_html
    assert 'value="VALUE_STREAM"' not in elements_html

    rel_create_resp = client.get(reverse("management:architecture-create", args=["relations"]))
    assert rel_create_resp.status_code == 200
    rel_kinds = {value for value, _ in rel_create_resp.context["form"].fields["kind"].choices}
    for disabled_rel in ("SUPPORTED_BY", "ALIGNED_WITH", "CONTAINS", "ENABLED_BY"):
        assert disabled_rel not in rel_kinds
    for enabled_rel in ("REALIZED_BY", "PRODUCES", "USES", "GOVERNED_BY", "DECIDED_BY", "AFFECTS"):
        assert enabled_rel in rel_kinds


@pytest.mark.django_db
def test_p1_3_compliance_test_executions_no_500_and_controls_prefetch(client, user_factory, unit):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    client.force_login(manager)

    # TestExecutionViewSet has no list action and must not raise AttributeError (500).
    assert client.get("/api/v1/management/compliance/test-executions/").status_code == 404
    api_root = client.get("/api/v1/")
    assert api_root.status_code == 200
    assert "test-executions" not in api_root.json()

    # Controls list endpoint works with Prefetch(select_related("reference__source")).
    release = SCFCatalogRelease.objects.create(version="2026.3")
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance")
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        title="Governance Program",
        description="Desc",
        weight=5,
    )
    source = SCFReferenceSource.objects.create(
        release=release, key="iso-27001", name="ISO 27001", raw_header="ISO 27001", kind="STANDARD"
    )
    ref = SCFReference.objects.create(source=source, reference="A.5.1")
    SCFControlReferenceMapping.objects.create(control=control, reference=ref)

    # Full unfiltered controls list works cleanly on SQLite without hitting expression tree limits.
    all_controls_resp = client.get("/api/v1/management/compliance/controls/")
    assert all_controls_resp.status_code == 200

    controls_resp = client.get(f"/api/v1/management/compliance/controls/?release={release.pk}")
    assert controls_resp.status_code == 200
    results = controls_resp.json()["results"]
    assert len(results) == 1
    assert results[0]["citations"][0]["reference"] == "A.5.1"


@pytest.mark.django_db
def test_p2_1_public_portal_hides_disabled_module_tabs(client, initial_release_modules):
    resp = client.get(reverse("public:home"))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert reverse("public:services") not in html
    assert reverse("public:processes") not in html
    assert reverse("public:planning") not in html
    assert reverse("public:pages") not in html
    assert reverse("public:suppliers") in html
    assert reverse("public:contracts") in html
    assert reverse("public:guiding-documents") in html

    for disabled_route in (
        reverse("public:services"),
        reverse("public:processes"),
        reverse("public:planning"),
        reverse("public:pages"),
        reverse("public:indicators"),
        reverse("public:open-data", args=["services", "json"]),
        reverse("public:open-data", args=["processes", "csv"]),
    ):
        assert client.get(disabled_route).status_code == 404

    for enabled_route in (
        reverse("public:suppliers"),
        reverse("public:contracts"),
        reverse("public:guiding-documents"),
        reverse("public:accessibility"),
        reverse("public:open-data", args=["suppliers", "json"]),
        reverse("public:open-data", args=["contracts", "csv"]),
    ):
        assert client.get(enabled_route).status_code == 200


@pytest.mark.django_db
def test_p2_2_tasks_flows_button_and_routes_blocked_when_processes_disabled(
    client, user_factory, unit, initial_release_modules
):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Acme")
    contract = Contract.objects.create(
        number="001",
        year=2026,
        unit=unit,
        supplier=supplier,
        object="Support",
    )
    client.force_login(manager)
    task_page = client.get(reverse("management:task-list"))
    assert task_page.status_code == 200
    assert reverse("management:flow-run-list") not in task_page.content.decode()
    assert client.get(reverse("management:flow-run-list")).status_code == 403
    assert (
        client.get(
            reverse("management:flow-run-start", args=["contract-renewal", contract.pk])
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_p2_3_disabled_module_fields_filters_and_legacy_links_hidden(
    client, user_factory, unit, initial_release_modules
):
    gov_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    contract_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(gov_manager)

    task_list_resp = client.get(reverse("management:task-list"))
    task_list_html = task_list_resp.content.decode()
    assert 'id="task-project"' not in task_list_html
    assert task_list_resp.context["show_project_column"] is False
    assert '<th scope="col">Project</th>' not in task_list_html
    assert '<th scope="col">Projeto</th>' not in task_list_html

    task_create = client.get(reverse("management:task-create"))
    assert task_create.status_code == 200
    assert "project" not in task_create.context["form"].fields

    routine_create = client.get(reverse("management:routine-create"))
    assert routine_create.status_code == 200
    assert "services" not in routine_create.context["form"].fields
    assert "processes" not in routine_create.context["form"].fields

    risk_create = client.get(reverse("management:risk-create"))
    assert risk_create.status_code == 200
    for field in ("services", "products", "applications", "configuration_items", "processes"):
        assert field not in risk_create.context["form"].fields
    assert "contracts" in risk_create.context["form"].fields

    decision_create = client.get(reverse("management:decision-create"))
    assert decision_create.status_code == 200
    assert "objective" not in decision_create.context["form"].fields

    client.force_login(contract_manager)
    contract_create = client.get(reverse("management:contract-create"))
    assert contract_create.status_code == 200
    assert "renewal_evaluation" not in contract_create.context["form"].fields

    # Legacy link in _renewal_task_context.html unwraps when supplier-performance is disabled.
    from types import SimpleNamespace

    supplier = Supplier.objects.create(legal_name="Beta")
    contract = Contract.objects.create(
        number="002", year=2026, unit=unit, supplier=supplier, object="Cloud"
    )
    req = RequestFactory().get("/")
    req.module_availability = ModuleAvailability(INITIAL_RELEASE_DISABLED)
    stub_contract = SimpleNamespace(
        pk=contract.pk,
        display_number=contract.display_number,
        current_end_date=contract.current_end_date,
        renewal_evaluation_id=contract.pk,
        renewal_evaluation="Eval 2026",
        instruments=SimpleNamespace(all=[]),
    )
    rendered = render_to_string(
        "management/_renewal_task_context.html",
        {"request": req, "renewal_context": {"contract": stub_contract, "steps": [], "evidence": []}},
    )
    assert "Eval 2026" in rendered
    assert '<a href="/manage/management/supplier-evaluations/' not in rendered


@pytest.mark.django_db
def test_p3_5_finding_disposition_str_is_readable(unit, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    program = ComplianceProgram.objects.create(name="Prog", unit=unit)
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-42",
        title="Audit",
        audit_firm="TCU",
        starts_on=date.today(),
        registered_by=manager,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REP-42",
        title="Audit report",
        issuer="TCU",
        issued_on=date.today(),
        received_on=date.today(),
        response_due_date=date.today() + timedelta(days=15),
        original_name="report.pdf",
        mime_type="application/pdf",
        size=10,
        sha256="b" * 64,
        registered_by=manager,
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="FND-42",
        title="Access review gap",
        description="Desc",
        remediation_due_date=date.today() + timedelta(days=30),
    )
    disposition = FindingDisposition(finding=finding, decision="CORRECT")
    text = str(disposition)
    assert "FindingDisposition object" not in text
    assert "FND-42" in text
