"""Opaque-box Tier 4 (multi-step, multi-actor real-world scenarios) E2E tests across Features #1–#16.

Scenario Coverage Matrix:
- test_t4_scenario_01_day_zero_provisioning_mfa_sod_and_audit            : #1, #2, #3, #5
- test_t4_scenario_02_compliance_cycle_role_held_assessments_and_findings: #2, #6, #7, #8, #16
- test_t4_scenario_03_guiding_doc_it_plan_project_and_mspdi_execution    : #9, #13
- test_t4_scenario_04_contract_procurement_ledger_glpi_sync_and_review   : #4, #12
- test_t4_scenario_05_grc_risk_topology_change_and_signed_release        : #4, #9, #10, #11
- test_t4_scenario_06_bpms_process_drafting_via_mcp_and_service_account  : #1, #2, #3, #11
- test_t4_scenario_07_editorial_publication_and_public_portal_security   : #1, #5, #9, #12, #15, #16
- test_t4_scenario_08_build_assets_locale_and_deployment_readiness_audit : #1, #5, #14, #15, #16
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import pyotp
import pytest
import yaml
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.template import loader
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from pypdf import PdfWriter
from rest_framework.test import APIClient

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlTest,
    ExecutionMode,
    FindingActionStatus,
    FindingConfirmation,
    FindingSeverity,
    ReportStatus,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.services.dispositions import decide_disposition
from compliance.services.followup import finding_followup, reconcile_verification_tasks
from compliance.services.journey import finding_guidance
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.programs import (
    activate_baseline,
    apply_baseline_defaults,
    rebuild_baseline_controls,
)
from compliance.services.reports import create_rta, generate_report
from compliance.services.workflow import approve_assessment, start_campaign
from core.access_control import granular_codes_for_capability
from core.holders import holder_for, holder_label
from core.models import (
    AccessRole,
    AccessToken,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    GovernanceSettings,
    JobStatus,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
    TotpCredential,
)
from governance.finance_models import BudgetAppropriation
from governance.grc_forms import ContingencyPlanForm
from governance.models import (
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityPlan,
    Contract,
    ContractPerformanceReview,
    ContractStatus,
    FinancialEntry,
    FinancialEntryType,
    GovernanceBody,
    GovernanceRisk,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTObjectiveAlignment,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    PerformanceIndicator,
    PlanningAction,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningRisk,
    PlanningSolution,
    PlanningSolutionAssessment,
    PlanningSolutionOption,
    PlanningTemplate,
    Publication,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    RiskContingencyPlan,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    TopologyReachability,
)
from governance.release_models import (
    DeploymentState,
    DeploymentTarget,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
)
from governance.services import (
    planning as planning_service,
)
from governance.services import (
    planning_assurance,
    planning_solutions,
    planning_value,
    planning_workspace,
)
from governance.services.releases import (
    approve_release,
    approve_version,
    create_version,
    start_execution,
)
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    GLPIWebhookSubscription,
    SyncDirection,
    SyncState,
)
from integrations.operations import import_record, refer_to_change
from integrations.release_models import ReleaseExecution
from tests.e2e_review.conftest import (
    glpi_webhook_headers,
    mcp_rpc_call,
    pkce_pair,
    release_signed_headers,
)
from tests.support.client import NavigationClient
from tests.support.governance_oversight import join_change_board
from tests.support.planning_helpers import plan_execution, plan_source_execution
from work.models import (
    PlanningActionProjectLink,
    Project,
    ProjectApproach,
    ProjectManagerRole,
    ProjectStatus,
    Task,
    TaskStatus,
)

_COUNTER = 0
FORBIDDEN_BOOTSTRAP_CLASSES = (
    "spinner-border",
    "ui-help",
    "form-text",
    "text-warning-emphasis",
)


def _uid(prefix: str = "t4") -> str:
    global _COUNTER
    _COUNTER += 1
    return f"{prefix}_{os.getpid()}_{_COUNTER}"


def _pdf_bytes(title: str = "E5") -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": title})
    writer.write(buf)
    return buf.getvalue()


def _pdf_upload(name: str = "evidence.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _pdf_bytes(name), content_type="application/pdf")


def _ref(kind: str, code: str | None = None) -> ReferenceValue:
    qs = ReferenceValue.objects.filter(kind=kind, active=True)
    return qs.get(code=code) if code else qs.order_by("sort_order", "code").first()


def _web(user=None) -> NavigationClient:
    c = NavigationClient()
    if user is not None:
        c.force_login(user)
    return c


def _api(user=None) -> APIClient:
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


# ==============================================================================
# Scenario 1 (#1, #2, #3, #5): Day-Zero Provisioning, MFA, Role SoD & Audit
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_01_day_zero_provisioning_mfa_sod_and_audit(client, monkeypatch, user_factory):
    tag = _uid("s1")
    admin_user = f"{tag}_admin"

    # Weak password fails closed.
    monkeypatch.setenv("LOCAL_ADMIN_USERNAME", admin_user)
    monkeypatch.setenv("LOCAL_ADMIN_PASSWORD", "short")
    with pytest.raises(CommandError):
        call_command("bootstrap_admin")

    monkeypatch.setenv("LOCAL_ADMIN_PASSWORD", "EmergencyAdmin!2026Secure")
    call_command("bootstrap_admin")

    # Login redirects to MFA TOTP enrollment; verify QR SVG & TOTP replay protection.
    login_resp = client.post(
        reverse("login"),
        {"username": admin_user, "password": "EmergencyAdmin!2026Secure"},
    )
    assert login_resp.status_code == 302
    assert reverse("totp-setup") in login_resp["Location"]

    setup_get = client.get(reverse("totp-setup"))
    assert setup_get.status_code == 200
    qr = client.get(reverse("totp-setup-qr"))
    assert qr.status_code == 200 and qr["Content-Type"] == "image/svg+xml"

    secret = setup_get.context["grouped_secret"].replace(" ", "")
    first_code = pyotp.TOTP(secret).now()
    enroll = client.post(reverse("totp-setup"), {"totp": first_code})
    assert enroll.status_code == 302
    su = get_user_model().objects.get(username=admin_user)
    assert TotpCredential.objects.filter(user=su).exists()

    # TOTP replay must be rejected.
    client.post(reverse("logout"))
    replay = client.post(
        reverse("login"),
        {"username": admin_user, "password": "EmergencyAdmin!2026Secure", "totp": first_code},
    )
    assert replay.status_code == 200
    assert AuditEvent.objects.filter(action="MFA_TOTP_FAILED", object_id=str(su.pk)).exists()

    # Subsequent time-step code succeeds via /account/login/ TOTP verification; provision unit hierarchy.
    next_code = pyotp.TOTP(secret).at(datetime.now(tz=UTC).timestamp() + 30)
    relogin = client.post(
        reverse("login"),
        {"username": admin_user, "password": "EmergencyAdmin!2026Secure", "totp": next_code},
    )
    assert relogin.status_code == 302

    root_resp = client.post(
        "/api/v1/settings/units/",
        json.dumps({"code": f"TIC-{tag}".upper()[:16], "name": "IT Directorate"}),
        content_type="application/json",
    )
    assert root_resp.status_code == 201
    root_id = root_resp.json()["id"]

    child_resp = client.post(
        "/api/v1/settings/units/",
        json.dumps({"code": f"INF-{tag}".upper()[:16], "name": "Infrastructure Division", "parent": root_id}),
        content_type="application/json",
    )
    assert child_resp.status_code == 201

    operator = user_factory(role=None, username=f"{tag}_operator")
    assert (
        client.post(
            "/api/v1/settings/assignments/",
            json.dumps({"user": operator.pk, "role": Role.COMPLIANCE_MANAGER, "unit": root_id}),
            content_type="application/json",
        ).status_code
        == 201
    )
    # SoD 409 conflict: COMPLIANCE_MANAGER + AUDITOR.
    conflict = client.post(
        "/api/v1/settings/assignments/",
        json.dumps({"user": operator.pk, "role": Role.AUDITOR, "unit": root_id}),
        content_type="application/json",
    )
    assert conflict.status_code == 409

    # Compatible role succeeds.
    assert (
        client.post(
            "/api/v1/settings/assignments/",
            json.dumps({"user": operator.pk, "role": Role.PROJECT_MANAGER, "unit": root_id}),
            content_type="application/json",
        ).status_code
        == 201
    )

    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    assert json.loads(out.getvalue())["status"] == "ok"
    with pytest.raises(CommandError):
        call_command("production_check", "--offline")


# ==============================================================================
# Scenario 2 (#2, #6, #7, #8, #16): End-to-End Compliance Cycle with Role Holders
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_02_compliance_cycle_role_held_assessments_and_findings(tmp_path, settings, user_factory):
    settings.MEDIA_ROOT = str(tmp_path)
    tag = _uid("s2")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Compliance Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_mgr")
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username=f"{tag}_exec")
    rev_u = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username=f"{tag}_rev")
    exec_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_EXECUTOR), unit=unit)
    rev_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)
    owner_holder = holder_for(role=AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER), unit=unit)

    release = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    control = SCFControl.objects.filter(release=release, code="GOV-01").first() or (
        SCFControl.objects.filter(release=release).order_by("code").first()
    )
    program = ComplianceProgram.objects.create(
        code=f"PRG-{tag}".upper()[:24], name=f"Compliance Program {tag}", unit=unit
    )
    baseline = BaselineRevision.objects.create(program=program, release=release, revision=1, created_by=mgr)
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="Core control")
    rebuild_baseline_controls(baseline)
    apply_baseline_defaults(
        baseline,
        mgr,
        owner=mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence="ANNUAL",
    )
    pc = baseline.controls.get(control=control)
    pc.default_reviewer = None
    pc.default_reviewer_holder = rev_holder
    pc.save()

    ctest = ControlTest.objects.create(
        program_control=pc,
        name="Access Review Check",
        objective="Verify periodic access reviews",
        procedure="Inspect review logs",
        expected_result="Signed review logs",
        default_executor=None,
        default_executor_holder=exec_holder,
        active=True,
    )
    rev_test = draft_revision(
        ctest,
        mgr,
        name=ctest.name,
        objective=ctest.objective,
        procedure=ctest.procedure,
        expected_result=ctest.expected_result,
    )
    submit_revision(rev_test, mgr, rev_u)
    review_revision(rev_test, rev_u, approve=True, notes="Approved test")
    plan_execution(baseline=baseline)
    activate_baseline(baseline, mgr)

    # Preview shows role holder labels, NOT "Not allocated".
    web_mgr = _web(mgr)
    preview = web_mgr.get(reverse("compliance:campaign-create", args=[program.pk]), follow=True)
    assert preview.status_code == 200
    preview_map = {row["code"]: row for row in preview.context["campaign_preview"]}
    assert preview_map[control.code]["default_executor_label"] == holder_label(ctest, "default_executor")
    assert "Not allocated" not in preview_map[control.code]["default_executor_label"]

    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name=f"Cycle {tag}",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=mgr,
        controls=[pc],
    )
    a = campaign.assessments.get()
    assert a.executor is None and a.executor_holder == exec_holder
    assert a.reviewer is None and a.reviewer_holder == rev_holder

    # Role-held executor uploads multipart evidence & submits NONCONFORMING outcome.
    web_exec = _web(exec_u)
    up = web_exec.post(
        reverse("compliance:evidence-upload", args=[a.pk]),
        {"title": "Access Review Sample", "file": _pdf_upload("sample.pdf")},
        follow=True,
    )
    assert up.status_code == 200
    run = a.test_runs.get()
    obj_data: dict[str, str | list[str]] = {}
    for obj in a.snapshot.get("assessment_objectives", []):
        p = f"objective-{obj['code']}"
        obj_data[f"{p}-result"] = "NOT_MET"
        obj_data[f"{p}-notes"] = "Missing quarterly sign-off"
        obj_data[f"{p}-sources"] = ["EXAMINE"]

    exec_post = web_exec.post(
        reverse("compliance:assessment-execute", args=[a.pk]),
        {
            "result": ConformityResult.NONCONFORMING,
            "actual_maturity": "1",
            "justification": "Quarterly review missing",
            "risk_triage_reason": "Elevated access risk",
            "risk_triage_due_date": (today + timedelta(days=7)).isoformat(),
            "examination_notes": "Logs incomplete",
            "intent": "submit",
            "tests-TOTAL_FORMS": "1",
            "tests-INITIAL_FORMS": "1",
            "tests-MIN_NUM_FORMS": "0",
            "tests-MAX_NUM_FORMS": "1000",
            "tests-0-id": str(run.pk),
            "tests-0-result": "FAIL",
            "tests-0-notes": "Missing Q1 sign-off",
            "tests-0-skip_reason": "",
            **obj_data,
        },
        follow=True,
    )
    assert exec_post.status_code == 200
    a.refresh_from_db()
    assert a.state == "SUBMITTED"

    a = approve_assessment(a, rev_u, notes="Confirmed deficiency")
    assert a.state == "APPROVED"
    finding = ComplianceFinding.objects.get(assessment=a)
    finding.owner = None
    finding.owner_holder = owner_holder
    finding.save(update_fields=["owner", "owner_holder", "updated_at"])

    risk = GovernanceRisk.objects.create(
        code=f"RSK-{tag}".upper()[:20],
        title="Unreviewed Access",
        description="Excess privileges",
        category=_ref(ReferenceValueKind.RISK_CATEGORY),
        unit=unit,
        owner=mgr,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Automate review",
        due_date=today + timedelta(days=30),
        next_review=today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )
    finding.risks.add(risk)
    decide_disposition(
        finding,
        mgr,
        decision="CORRECT",
        severity=FindingSeverity.HIGH,
        rationale="Automate quarterly review",
        owner=mgr,
        due_date=today + timedelta(days=14),
        title="Enable quarterly access campaign",
        description="Configure IGA campaign",
    )
    action = finding.actions.get()
    web_mgr.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.IN_PROGRESS},
        )
    )
    web_mgr.post(
        reverse("compliance:finding-action-evidence-upload", args=[action.pk]),
        {"title": "IGA Evidence", "file": _pdf_upload("iga.pdf")},
    )
    web_mgr.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.COMPLETED},
        ),
        {"completion_notes": "IGA workflow active"},
    )

    reconcile_verification_tasks()
    assert Task.objects.filter(
        source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction",
        status__in=[TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING, TaskStatus.BLOCKED],
    ).exists()
    assert Notification.objects.filter(
        recipient=rev_u,
        dedup_key__startswith="compliance-verification-work:",
    ).exists()

    conf = _web(rev_u).post(
        reverse("compliance:finding-confirm", args=[finding.pk]),
        {"result": "PASS", "notes": "Verified IGA workflow"},
        follow=True,
    )
    assert conf.status_code == 200
    assert FindingConfirmation.objects.filter(finding=finding, result="PASS").exists()
    reconcile_verification_tasks()
    assert finding_followup(finding)["pending"] is False
    assert finding_guidance(finding, mgr)["step"] >= 1

    rta: ComplianceReport = create_rta(a, mgr)
    assert "Assessor: ;" not in rta.snapshot["recipients"]
    generate_report(rta)
    rta.refresh_from_db()
    assert rta.status == ReportStatus.READY

    for url in (
        reverse("compliance:finding-detail", args=[finding.pk]),
        reverse("compliance:tracking-list"),
        reverse("compliance:dashboard"),
    ):
        resp = web_mgr.get(url, follow=True)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
            assert forbidden not in html


# ==============================================================================
# Scenario 3 (#9, #13): Guiding Doc -> IT Plan -> Project & MSPDI
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_03_guiding_doc_it_plan_project_and_mspdi_execution(user_factory):
    tag = _uid("s3")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Planning Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username=f"{tag}_mgr")
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username=f"{tag}_app")
    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username=f"{tag}_pm")
    RoleAssignment.objects.create(user=pm, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    work_day = today
    while work_day.weekday() >= 5:
        work_day += timedelta(days=1)

    body = GovernanceBody.objects.create(
        code=f"BD-{tag}".upper()[:20], name="ICT Committee", mandate="Approve IT planning", chair=approver
    )
    c_mgr = _web(mgr)
    c_app = _web(approver)
    template = PlanningTemplate.objects.get(code="STANDARD")
    cyc_resp = c_mgr.post(
        reverse("management:planning-cycle-create"),
        data={
            "code": f"CY-{tag}".upper()[:20],
            "title": f"IT Plan {tag}",
            "scope": "SELECTED_UNITS",
            "template": str(template.pk),
            "covered_units": [str(unit.pk)],
            "owner": str(mgr.pk),
            "preparation_body": str(body.pk),
            "inventory_body": str(body.pk),
            "appraisal_body": str(body.pk),
            "final_body": str(body.pk),
            "monitoring_cadence": "QUARTERLY",
            "monitoring_due_days": 15,
            "deliberation_due_days": 15,
            "active": "on",
        },
    )
    assert cyc_resp.status_code == 302
    cycle = PlanningCycle.objects.get(code=f"CY-{tag}".upper()[:20])
    cycle = planning_service.configure_plan_organization(cycle, mgr, PlanningMode.CONSOLIDATED)
    assert (
        c_mgr.post(
            reverse("management:planning-foundation-create", args=[cycle.pk]),
            data={
                "semver": "1.0.0",
                "ict_mission": "Enable reliable digital services",
                "ict_vision": "Modern public IT",
                "value_chain": "Strategy -> Delivery -> Value",
                "methodology": "COBIT",
                "organizational_strategies": "Digital transformation",
                "work_plan": "Execute workshops",
                "preparation_visibility": "INTERNAL",
                "work_start": today.isoformat(),
                "work_end": (today + timedelta(days=30)).isoformat(),
                "diagnosis_visibility": "INTERNAL",
            },
        ).status_code
        == 302
    )
    foundation = PlanningFoundationRevision.objects.get(cycle=cycle)

    gd = GuidingDocument.objects.create(
        code=f"GD-{tag}".upper()[:20], kind="INSTITUTIONAL_PLAN", unit=None, owner=mgr
    )
    gd_rev = GuidingDocumentRevision.objects.create(
        document=gd,
        revision=1,
        semver="1.0.0",
        state="DRAFT",
        title="Institutional Plan 2026",
        summary="PDI",
        issuer="Board",
        reference="RES-2026",
        approval_body=body,
        source_kind="URL",
        url="https://pdi.example.org",
        effective_from=today - timedelta(days=30),
        effective_to=today + timedelta(days=365),
        created_by=mgr,
    )
    gd.current_revision = gd_rev
    gd.save(update_fields=["current_revision"])
    inst_obj = InstitutionalObjective.objects.create(document=gd, code=f"IO-{tag}".upper()[:20])
    inst_obj_ver = InstitutionalObjectiveVersion.objects.create(
        objective=inst_obj,
        document_revision=gd_rev,
        title="Resilient Services",
        description="Institutional objective",
        expected_outcome="High resilience",
    )
    GuidingDocumentRevision.objects.filter(pk=gd_rev.pk).update(state="APPROVED")
    gd_rev.refresh_from_db()
    PlanningGuidingDocument.objects.create(foundation=foundation, document_revision=gd_rev)
    PlanningPrinciple.objects.create(
        foundation=foundation, code="P1", title="Transparency", description="Open governance"
    )

    assert (
        c_mgr.post(
            reverse("management:planning-foundation-action", args=[foundation.pk, "submit-work"]),
            data={"recorder": str(approver.pk)},
        ).status_code
        == 302
    )
    assert (
        c_app.post(
            reverse("management:planning-foundation-decide", args=[foundation.pk, "work"]),
            data={
                "outcome": "APPROVED",
                "reference": "FND-1",
                "decided_on": today.isoformat(),
                "opinion": "Work plan approved",
                "evidence": _pdf_upload("fnd1.pdf"),
            },
        ).status_code
        == 302
    )
    foundation.refresh_from_db()
    assert foundation.state == "DIAGNOSIS_DRAFT"
    criterion = PlanningPriorityCriterion.objects.create(
        foundation=foundation, code="VAL", name="Value", description="Value", weight=Decimal("100.00")
    )
    need_camp = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Needs",
        instructions="Submit",
        starts_on=today,
        ends_on=today + timedelta(days=20),
        created_by=mgr,
    )
    planning_service.open_need_campaign(need_camp, mgr)
    need = PlanningNeed.objects.create(
        campaign=need_camp,
        code=f"ND-{tag}".upper()[:20],
        unit=unit,
        requester=mgr,
        category="SERVICE",
        title="Modernize Core Portal",
        description="Upgrade portal",
        justification="High demand",
        expected_outcome="Fast portal",
        alignment_rationale="Direct alignment",
    )
    PlanningNeedAlignment.objects.create(
        need=need, institutional_objective_version=inst_obj_ver, rationale="Matches PDI"
    )
    planning_service.submit_need(need, mgr)
    planning_service.triage_need(need, mgr, outcome="ACCEPTED")
    planning_service.close_need_campaign(need_camp, mgr)
    planning_service.score_need(need, mgr, {criterion.code: (5, "High impact")})
    planning_service.consolidate_need_campaign(need_camp, mgr)

    c_mgr.post(
        reverse("management:planning-foundation-action", args=[foundation.pk, "submit-inventory"]),
        data={"recorder": str(approver.pk)},
    )
    c_app.post(
        reverse("management:planning-foundation-decide", args=[foundation.pk, "inventory"]),
        data={
            "outcome": "APPROVED",
            "reference": "FND-2",
            "decided_on": today.isoformat(),
            "opinion": "Inventory approved",
            "evidence": _pdf_upload("fnd2.pdf"),
        },
    )
    foundation.refresh_from_db()
    assert foundation.state == "READY"

    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    plan.approval_body = body
    plan.save(update_fields=["approval_body", "updated_at"])
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        semver="1.0.0",
        start_date=today - timedelta(days=30),
        end_date=today + timedelta(days=365),
        next_review=today + timedelta(days=120),
        presentation="Strategic IT Plan",
        introduction="Intro",
        no_personnel_reason="Existing unit engineers execute modernization",
        created_by=mgr,
    )
    obj = ICTStrategicObjective.objects.create(code=f"SO-{tag}".upper()[:20], unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Improve Delivery",
        description="Desc",
        target_description="Target",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=mgr,
    )
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=obj_ver,
        institutional_objective_version=inst_obj_ver,
        contribution="Aligns digital portal delivery to institutional resilience",
    )
    ind = PerformanceIndicator.objects.create(
        code=f"IND-{tag}".upper()[:20],
        name="Portal Availability",
        description="Service uptime",
        unit=unit,
        owner=mgr,
        objective=obj,
        unit_of_measure=_ref(ReferenceValueKind.INDICATOR_UNIT),
        management_level="STRATEGIC",
        nature="OUTCOME",
        direction="AT_LEAST",
        target_value=Decimal("99.9000"),
        periodicity=cycle.monitoring_cadence,
        calculation_method="Uptime ratio",
    )
    commitment = PlanningIndicatorCommitment.objects.create(
        plan_revision=rev,
        objective=obj_ver,
        indicator=ind,
        baseline_value=Decimal("99.0000"),
        target_value=Decimal("99.9000"),
        target_date=rev.start_date + timedelta(days=90),
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code="G-01",
        title="Deliver Portal",
        description="Goal",
        target_description="Launched",
        target_date=rev.end_date,
        owner=mgr,
    )
    goal.indicator_commitments.add(commitment)
    need.refresh_from_db()
    sol = planning_solutions.save_solution(
        mgr,
        PlanningSolution(),
        {
            "plan_revision": rev,
            "code": "SOL-01",
            "title": "Portal Modernization",
            "description": "Upgrade portal stack",
            "owner": mgr,
            "unit": unit,
            "needs": [need],
            "goals": [goal],
            "analysis_reason": "Selected architecture",
            "reconciliation": "Action budgets match modernization plan estimate",
        },
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Incremental Upgrade",
        approach="NO_CHANGE",
        description="Evolve existing stack",
        expected_benefit="Zero downtime",
        risks="Low",
        person_days=10,
        assumptions="Team available",
    )
    assess = planning_assurance.save_assessment(
        mgr,
        PlanningSolutionAssessment(),
        {
            "plan_revision": rev,
            "solution": sol,
            "option": opt,
            "requirements": "Portal SLA",
            "catalog_analysis": "Evaluated options",
            "conclusion": "GAP",
            "dimensions": {
                k: {"applicable": True, "conclusion": "OK", "evidence": "Reviewed"}
                for k in planning_assurance.DIMENSIONS
            },
        },
    )
    planning_assurance.complete_assessment(mgr, assess)
    planning_value.select_option(mgr, need.inventory_item, opt, "Best value")
    action = PlanningAction.objects.create(
        plan_revision=rev,
        solution=sol,
        execution_scope="Portal delivery",
        goal=goal,
        code="ACT-01",
        title="Execute Portal Modernization",
        description="Execute project",
        owner=mgr,
        execution_unit=unit,
        planned_start=rev.start_date,
        planned_end=rev.end_date,
        estimated_cost=Decimal("50000.00"),
        preliminary_analysis="Evaluated existing capability and catalog options",
        monitoring_method="Quarterly indicator and milestone review",
        handover_requirements="Updated runbooks and team training",
    )
    action.needs.add(need)
    for year in range(rev.start_date.year, rev.end_date.year + 1):
        PlanningBudgetItem.objects.create(
            plan_revision=rev,
            action=action,
            fiscal_year=year,
            category="Modernization",
            expense_nature="3.3.90.40",
            funding_source="Institutional budget",
            planned_amount=Decimal("50000.00") if year == rev.start_date.year else Decimal("0.00"),
        )
    PlanningCriticalSuccessFactor.objects.create(
        plan_revision=rev,
        title="Executive sponsorship",
        description="Active governance oversight",
    )
    PlanningRisk.objects.create(
        plan_revision=rev,
        action=action,
        risk_register_justification="Plan-scoped rollout risk",
        code="PR-01",
        title="Schedule slippage",
        description="Migration delay risk",
        probability=3,
        impact=3,
        response="MITIGATE",
        treatment="Weekly sprint review",
        owner=mgr,
        due_date=rev.end_date,
    )

    # Progress plan revision gates -> APPROVED.
    assert (
        c_mgr.post(
            reverse("management:planning-plan-submit", args=[rev.pk]),
            data={"recorder": str(approver.pk)},
        ).status_code
        == 302
    )
    rev.refresh_from_db()
    assert rev.state == ICTPlanRevisionState.APPRAISAL, planning_service.plan_content_issues(rev)
    assert (
        c_app.post(
            reverse("management:planning-plan-decide", args=[rev.pk]),
            data={
                "outcome": "APPROVED",
                "reference": "PLN-1",
                "decided_on": today.isoformat(),
                "opinion": "Appraisal ok",
                "expected_state": "APPRAISAL",
                "evidence": _pdf_upload("p1.pdf"),
            },
        ).status_code
        == 302
    )
    assert (
        c_app.post(
            reverse("management:planning-plan-decide", args=[rev.pk]),
            data={
                "outcome": "APPROVED",
                "reference": "PLN-2",
                "decided_on": today.isoformat(),
                "opinion": "Final ok",
                "expected_state": "REVIEW",
                "evidence": _pdf_upload("p2.pdf"),
            },
        ).status_code
        == 302
    )
    rev.refresh_from_db()
    assert rev.state == ICTPlanRevisionState.APPROVED

    # Independent GovernanceDecision via API.
    api_mgr = _api(mgr)
    dec_resp = api_mgr.post(
        "/api/v1/governance/decisions/",
        {
            "reference": f"DEC-{tag}".upper()[:20],
            "title": "Approve Portal Execution",
            "decision": "Board decision authorizing portal project",
            "rationale": "Strategic portal delivery requires governance oversight",
            "unit": str(unit.pk),
            "decision_body": str(body.pk),
            "owner": mgr.pk,
            "decided_on": today.isoformat(),
        },
        format="json",
    )
    assert dec_resp.status_code == 201, dec_resp.content

    # Link Agile Project + import MSPDI XML with leading dateless task -> Gantt simulate/apply.
    from governance.services.planning_solutions import execution_scope_snapshot

    project = Project.objects.create(
        code=f"PRJ-{tag}".upper()[:20],
        title="Portal Delivery",
        description="Agile delivery",
        unit=unit,
        manager=pm,
        approach=ProjectApproach.SCRUM,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        status=ProjectStatus.PLANNED,
        planned_start=work_day,
        planned_end=work_day + timedelta(days=90),
        gantt_enabled=True,
        created_by=pm,
    )
    PlanningActionProjectLink.objects.create(
        action=action,
        project=project,
        created_by=mgr,
        scope_snapshot=execution_scope_snapshot(action, project),
    )
    project.status = ProjectStatus.ACTIVE
    project.save(update_fields=["status", "updated_at"])

    s_dt = work_day.strftime("%Y-%m-%dT08:00:00")
    e_dt = (work_day + timedelta(days=2)).strftime("%Y-%m-%dT17:00:00")
    xml_bytes = f"""<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="http://schemas.microsoft.com/project">
  <Tasks>
    <Task><UID>0</UID><ID>0</ID><Name>Root</Name><Summary>1</Summary><OutlineLevel>0</OutlineLevel></Task>
    <Task><UID>1</UID><ID>1</ID><Name>Dateless Epic</Name><Manual>1</Manual><OutlineLevel>1</OutlineLevel></Task>
    <Task><UID>2</UID><ID>2</ID><Name>API Milestone</Name><Manual>0</Manual><Start>{s_dt}</Start><Finish>{e_dt}</Finish><Duration>PT16H0M0S</Duration><OutlineLevel>1</OutlineLevel></Task>
  </Tasks>
</Project>""".encode()
    imp = _web(pm).post(
        reverse("management:project-msproject-import", args=[project.pk]),
        data={"file": SimpleUploadedFile("s3.xml", xml_bytes, content_type="application/xml")},
    )
    assert imp.status_code == 302 and "recalculate=1" in imp["Location"]
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True

    api_pm = _api(pm)
    gantt_data = api_pm.get(f"/api/v1/portfolio/projects/{project.pk}/gantt/data/").json()
    t_api = Task.objects.get(project=project, title="API Milestone")
    new_s = work_day + timedelta(days=7)
    while new_s.weekday() >= 5:
        new_s += timedelta(days=1)
    sim = api_pm.post(
        f"/api/v1/portfolio/projects/{project.pk}/gantt/simulate/",
        {
            "version": gantt_data["version"],
            "operations": [
                {
                    "type": "dates",
                    "ref": str(t_api.pk),
                    "start": new_s.isoformat(),
                    "end": (new_s + timedelta(days=2)).isoformat(),
                }
            ],
        },
        format="json",
    )
    assert (
        api_pm.post(
            f"/api/v1/portfolio/projects/{project.pk}/gantt/apply/",
            {"version": gantt_data["version"], "token": sim.json()["token"]},
            format="json",
        ).status_code
        == 200
    )
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is False

    # Task ordering via API & provisional vs approved monitoring isolation.
    ordered = api_pm.get("/api/v1/tasks/?query=ORDER BY due")
    assert ordered.status_code == 200

    provisional_rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=2,
        semver="2.0.0",
        start_date=rev.start_date,
        end_date=rev.end_date,
        next_review=rev.next_review,
        presentation="Draft v2",
        introduction="Provisional",
        state=ICTPlanRevisionState.DRAFT,
        created_by=mgr,
    )
    PlanningMonitoringPeriod.objects.create(
        plan_revision=rev,
        period_start=today - timedelta(days=15),
        period_end=today + timedelta(days=15),
        due_date=today + timedelta(days=20),
        state="APPROVED",
    )
    panel = planning_workspace.execution_panel(mgr, [cycle])
    assert panel is not None
    assert panel["plans"] == 1
    plan.refresh_from_db()
    assert plan.current_revision_id == rev.pk
    assert plan.current_revision_id != provisional_rev.pk


# ==============================================================================
# Scenario 4 (#4, #12): Contract, Ledger Guard, GLPI Sync & Review
# ==============================================================================


@pytest.mark.django_db(transaction=True)
def test_t4_scenario_04_contract_procurement_ledger_glpi_sync_and_review(
    tmp_path, monkeypatch, client, user_factory
):
    hb_file = tmp_path / "worker.json"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(hb_file))
    tag = _uid("s4")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Proc Unit {tag}")
    sync_role = AccessRole.objects.create(code=f"SYNC_{tag}".upper()[:24], name=f"Sync Mgr {tag}")
    sync_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.SYNCED_DATA_MANAGE))
    )
    admin = user_factory(role=sync_role, unit=None, username=f"{tag}_admin")
    ctr_mgr = user_factory(role=Role.CONTRACT_MANAGER, unit=unit, username=f"{tag}_cm")
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit, username=f"{tag}_insp")
    fin_exec = user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit, username=f"{tag}_fe")
    today = timezone.localdate()

    supplier = Supplier.objects.create(
        legal_name=f"Local Cloud {tag}",
        trade_name="Local Cloud",
        tax_id="98765432000188",
        tax_country="BR",
        category=_ref(ReferenceValueKind.SUPPLIER_CATEGORY),
    )
    c_cm = _web(ctr_mgr)
    num = f"CT-{tag}".upper()[:20]
    assert (
        c_cm.post(
            reverse("management:contract-create"),
            data={
                "number": num,
                "year": today.year,
                "object": "Cloud Managed Infrastructure",
                "supplier": str(supplier.pk),
                "unit": str(unit.pk),
                "status": ContractStatus.NORMAL,
                "renewal_decision": "UNDECIDED",
                "phase": "EXECUTION",
            },
        ).status_code
        == 302
    )
    contract = Contract.objects.get(number=num)
    assert (
        c_cm.post(
            reverse("management:instrument-create", args=[contract.pk]),
            data={
                "instrument_type": "ORIGINAL",
                "sequence": 0,
                "identifier": f"{num}-0",
                "start_date": today.isoformat(),
                "end_date": (today + timedelta(days=365)).isoformat(),
                "value": "50000.00",
            },
        ).status_code
        == 302
    )
    approp = BudgetAppropriation.objects.create(
        fiscal_year=today.year,
        unit=unit,
        code=f"LOA-{tag}".upper()[:20],
        name="Cloud Budget",
        initial_amount=Decimal("50000.00"),
        expense_nature="339040",
    )
    entry = FinancialEntry.objects.create(
        contract=contract,
        entry_type=FinancialEntryType.COMMITMENT,
        reference=f"NE-{tag}".upper()[:20],
        amount=Decimal("10000.00"),
        appropriation=approp,
        fiscal_year=today.year,
        occurred_on=today,
    )
    entry.amount = Decimal("9999.00")
    with pytest.raises(ValidationError):
        entry.save()
    entry.refresh_from_db()
    with pytest.raises(ValidationError):
        entry.delete()
    assert _api(fin_exec).delete(
        f"/api/v1/portfolio/contracts/financial-entries/{entry.pk}/"
    ).status_code in (400, 403, 405)

    # GLPI webhook -> ExternalMapping CONFLICT -> Reconcile API -> SYNCED.
    conn = GLPIConnection.objects.create(
        name=f"GLPI {tag}",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        direction=SyncDirection.BIDIRECTIONAL,
        app_token="app",
        user_token="user",
        webhook_secret="glpi-s4-secret",
    )
    sub = GLPIWebhookSubscription.objects.create(connection=conn, item_type="Supplier", enabled=True)

    class _FakeGLPI:
        def __init__(self):
            self.name = f"Remote Cloud {tag}"
            self.comment = "Local Cloud"

        def get(self, item_type, item_id):
            return {
                "id": int(item_id),
                "name": self.name,
                "comment": self.comment,
                "registration_number": "98765432000188",
                "is_deleted": 0,
            }

        def update(self, item_type, item_id, payload):
            self.name = payload.get("name", self.name)
            self.comment = payload.get("comment", self.comment)
            return {"id": int(item_id), "name": self.name, "comment": self.comment}

        def close(self):
            pass

    fake = _FakeGLPI()
    body = json.dumps({"event": "item_update", "item": {"id": 771}}).encode()
    assert (
        client.post(
            reverse("integrations:glpi-subscription-webhook", args=[conn.pk, sub.pk]),
            body,
            content_type="application/json",
            **glpi_webhook_headers(sub.secret, body, delivery=f"del-{tag}"),
        ).status_code
        == 202
    )
    BackgroundJob.objects.exclude(job_type="glpi.process_webhook").update(status=JobStatus.SUCCEEDED)
    with patch("integrations.jobs.client_for", return_value=fake):
        call_command("runworker", "--once")
    assert hb_file.exists()

    mapping = ExternalMapping.objects.get(connection=conn, entity_type="SUPPLIER", external_id="771")
    assert mapping.state == SyncState.CONFLICT

    client.force_login(admin)
    rec = client.post(
        f"/api/v1/settings/integrations/mappings/{mapping.pk}/reconcile/",
        json.dumps({"choice": "local", "confirmed": True}),
        content_type="application/json",
    )
    assert rec.status_code == 202
    BackgroundJob.objects.exclude(pk=rec.json()["job_id"]).update(status=JobStatus.SUCCEEDED)
    with patch("integrations.jobs.client_for", return_value=fake):
        call_command("runworker", "--once")
    assert hb_file.exists()
    mapping.refresh_from_db()
    assert mapping.state == SyncState.SYNCED

    # Contract performance review by inspector -> independent approval by contract manager.
    c_insp = _web(inspector)
    assert (
        c_insp.post(
            reverse("management:contract-review-create", args=[contract.pk]),
            data={
                "kind": "PERIODIC",
                "period_start": (today - timedelta(days=30)).isoformat(),
                "period_end": today.isoformat(),
                "gross_amount": "4000.00",
                "recommendation": "ACCEPT",
                "summary": "Monthly SLAs achieved",
            },
        ).status_code
        == 302
    )
    review = ContractPerformanceReview.objects.get(contract=contract)
    assert (
        c_insp.post(
            reverse("management:contract-review-submit", args=[review.pk]),
            data={"reviewer": str(ctr_mgr.pk)},
        ).status_code
        == 302
    )
    assert (
        c_cm.post(
            reverse("management:contract-review-approve", args=[review.pk]),
            data={"notes": "Verified deliverables"},
        ).status_code
        == 302
    )
    review.refresh_from_db()
    assert review.state == "APPROVED"


# ==============================================================================
# Scenario 5 (#4, #9, #10, #11): GRC Risk, Topology, Change & Signed Release
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_05_grc_risk_topology_change_and_signed_release(
    tmp_path, settings, client, e2e_release_bundle, user_factory
):
    settings.MEDIA_ROOT = str(tmp_path)
    tag = _uid("s5")
    today = timezone.localdate()

    actor = e2e_release_bundle["actor"]
    reviewer = e2e_release_bundle["reviewer"]
    executor = e2e_release_bundle["executor"]
    unit = e2e_release_bundle["stage"].release.unit

    # 1. Risk + ContingencyPlanForm via management:risk-treatment.
    risk = GovernanceRisk.objects.create(
        code=f"RSK-{tag}".upper()[:20],
        title="Release Rollback Risk",
        description="Service degradation during rollout",
        category=_ref(ReferenceValueKind.RISK_CATEGORY),
        unit=unit,
        owner=actor,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Blue/green rollback",
        due_date=today + timedelta(days=30),
        next_review=today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )
    svc_cp = Service.objects.create(
        name=f"Fallback Svc {tag}",
        service_type=ServiceType.BUSINESS,
        description="Svc",
        unit=unit,
        owner=actor,
    )
    cplan = ContinuityPlan.objects.create(
        code=f"CP-{tag}".upper()[:20],
        title="Rollout Fallback",
        unit=unit,
        service=svc_cp,
        owner=actor,
        strategy=_ref(ReferenceValueKind.CONTINUITY_STRATEGY),
        activation_criteria="Error > 1%",
        recovery_procedure="Rollback",
        next_review=today + timedelta(days=60),
    )
    assert ContingencyPlanForm(risk=risk).is_bound is False
    assert (
        _web(actor)
        .post(
            reverse("management:risk-treatment", args=[risk.pk]),
            data={
                "action": "contingency",
                "contingency-title": "Rollback Script",
                "contingency-trigger": "Health check fails",
                "contingency-actions": "Revert artifact",
                "contingency-owner": str(actor.pk),
                "contingency-reserved_amount": "1000.00",
                "contingency-continuity_plan": str(cplan.pk),
            },
        )
        .status_code
        == 302
    )
    assert RiskContingencyPlan.objects.filter(risk=risk, title="Rollback Script").exists()

    # 2. Topology dependency Service -> Application -> CI.
    svc = Service.objects.create(
        name=f"Portal {tag}", service_type=ServiceType.BUSINESS, description="Svc", unit=unit, owner=actor
    )
    app = Application.objects.create(
        name=f"App {tag}",
        description="App",
        unit=unit,
        owner=actor,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    ci = ConfigurationItem.objects.create(
        name=f"Node {tag}",
        description="Host node",
        unit=unit,
        owner=actor,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    n_svc = svc.topology_node
    n_app = app.topology_node
    n_ci = ci.topology_node
    c_actor = _web(actor)
    assert (
        c_actor.post(
            reverse("management:edge-create"),
            data={"source": str(n_svc.pk), "relation": "DEPENDS_ON", "target": str(n_app.pk)},
        ).status_code
        == 302
    )
    assert (
        c_actor.post(
            reverse("management:edge-create"),
            data={"source": str(n_app.pk), "relation": "HOSTED_ON", "target": str(n_ci.pk)},
        ).status_code
        == 302
    )
    assert TopologyReachability.objects.filter(ancestor=n_svc, descendant=n_ci, depth=2).exists()

    # 3. GLPI Problem -> ChangeAssessment -> Release+Stage -> CAB approval -> Signed Callback & Accept.
    conn = GLPIConnection.objects.create(
        name=f"GLPI Ops {tag}",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        operational_unit=unit,
        operational_owner=actor,
    )
    now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    op_prob = import_record(
        conn, "Problem", {"id": 910, "name": "Memory leak in worker", "status": "1", "date_mod": now_iso}
    )

    join_change_board(unit, reviewer)
    app2 = Application.objects.create(
        name=f"RelApp {tag}",
        description="Patched worker",
        unit=unit,
        owner=actor,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    artifact_bytes = e2e_release_bundle["artifact_bytes"]
    ver2 = create_version(actor=actor, target=app2, label="2.0.0", notes="Patched worker")
    ver2.file.save("pkg2.tar.gz", ContentFile(artifact_bytes), save=False)
    ver2.size = len(artifact_bytes)
    ver2.sha256 = hashlib.sha256(artifact_bytes).hexdigest()
    ver2.save()
    ver_approver = user_factory(username=f"ver_app_{tag}")
    ver_role = AccessRole.objects.create(code=f"VA_{tag}".upper()[:32], name="Version Approver", active=True)
    ver_role.capabilities.add(*Capability.objects.filter(code__startswith="portfolio.versions."))
    RoleAssignment.objects.create(user=ver_approver, role=ver_role, unit=unit)
    approve_version(actor=ver_approver, version=ver2)

    stage_target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Internal")
    api_actor = _api(actor)
    api_rev = _api(reviewer)
    chg = api_actor.post(
        "/api/v1/management/changes/",
        {
            "external_reference": f"CHG-{tag}".upper(),
            "title": "Deploy patched worker",
            "description": "Fixes memory leak",
            "planned_start": (timezone.now() - timedelta(minutes=10)).isoformat(),
            "planned_end": (timezone.now() + timedelta(hours=2)).isoformat(),
            "likelihood": 2,
            "unit": str(unit.pk),
            "change_type": str(_ref(ReferenceValueKind.CHANGE_TYPE, "NORMAL").pk),
            "owner": str(actor.pk),
            "requester": str(actor.pk),
            "target_nodes": [str(app2.topology_node.pk)],
        },
        format="json",
    )
    assert chg.status_code == 201
    change = ChangeAssessment.objects.get(pk=chg.json()["id"])
    refer_to_change(actor=actor, record=op_prob, change=change)
    rel_change = Release.objects.create(
        code=f"REL-{tag}".upper()[:20],
        title=f"Change Release {tag}",
        unit=unit,
        owner=actor,
        justification="Deploy patched worker",
        acceptance_criteria="Healthy",
        communication="Notify",
        deployment_plan="Deploy",
        rollback_plan="Rollback",
    )
    stage = ReleaseStage.objects.create(
        release=rel_change,
        position=1,
        title="Staging Stage",
        target=stage_target,
        executor=executor,
        change=change,
        planned_start=timezone.now() - timedelta(minutes=5),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    rel_item = ReleaseItem.objects.create(release=rel_change, version=ver2)
    StageItem.objects.create(stage=stage, item=rel_item)
    assert (
        api_actor.post(
            f"/api/v1/management/changes/{change.pk}/submit/", {"reviewer": str(reviewer.pk)}, format="json"
        ).status_code
        == 200
    )
    assert (
        api_rev.post(
            f"/api/v1/management/changes/{change.pk}/approve/", {"notes": "Approved"}, format="json"
        ).status_code
        == 200
    )
    plan_source_execution(change)
    plan_source_execution(rel_change)
    approve_release(actor=actor, release=rel_change)
    execution = start_execution(actor=actor, stage=stage)
    ReleaseExecution.objects.filter(pk=execution.pk).update(state="RUNNING", dispatched_at=timezone.now())
    execution.refresh_from_db()
    ReleaseStage.objects.filter(pk=stage.pk).update(state="RUNNING")
    stage.refresh_from_db()

    art_url = reverse("release-artifact", args=[execution.pk, ver2.pk])
    art_resp = client.get(art_url, **release_signed_headers(executor.secret, art_url.encode()))
    assert art_resp.status_code == 200
    assert b"".join(art_resp.streaming_content) == artifact_bytes

    cb_body = json.dumps(
        {
            "schema_version": execution.payload.get("schema_version", 1),
            "operation_id": str(execution.pk),
            "event_id": f"evt-{tag}",
            "sequence": 1,
            "status": "SUCCEEDED",
            "items": [
                {
                    "item_key": item["item_key"],
                    "version_id": item["version_id"],
                    "status": "SUCCEEDED",
                    "evidence": "Verified healthy",
                }
                for item in execution.payload["items"]
            ],
        }
    ).encode()
    assert (
        client.post(
            reverse("release-callback", args=[execution.pk]),
            cb_body,
            content_type="application/json",
            **release_signed_headers(executor.secret, cb_body),
        ).status_code
        == 202
    )
    stage.refresh_from_db()
    assert stage.state == "DEPLOYED"
    assert (
        api_actor.post(
            f"/api/v1/management/releases/stages/{stage.pk}/accept/",
            {"notes": "Accepted after smoke test"},
            format="json",
        ).status_code
        == 200
    )
    change.refresh_from_db()
    assert change.status == "IMPLEMENTED"
    assert (
        DeploymentState.objects.get(target_environment=stage_target, application=app2).available_id == ver2.pk
    )


# ==============================================================================
# Scenario 6 (#1, #2, #3, #11): Executable BPMS Drafting via MCP & ServiceAccount
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_06_bpms_process_drafting_via_mcp_and_service_account(client, unit, user_factory):
    tag = _uid("s6")
    admin = user_factory(role=Role.ADMIN, unit=None, username=f"{tag}_admin")
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username=f"{tag}_arch")

    gov = GovernanceSettings.load()
    gov.mcp_enabled = True
    gov.save(update_fields=["mcp_enabled", "updated_at"])

    # 1. Provision ServiceAccount + gtc_sa_ token via management UI.
    c_admin = _web(admin)
    sa_slug = f"{tag}-sa".replace("_", "-")
    sa_username = f"svc-{sa_slug}"
    assert (
        c_admin.post(
            reverse("management:service-account-create"),
            {"username": sa_slug, "display_name": "S6 Service", "purpose": "OpenAPI & automation"},
        ).status_code
        == 302
    )
    sa_user = get_user_model().objects.get(username=sa_username)
    RoleAssignment.objects.create(user=sa_user, role_id=Role.ADMIN, unit=None)
    from core.models import ServiceAccount

    sa = ServiceAccount.objects.get(user=sa_user)
    tok_resp = c_admin.post(
        reverse("management:service-account-token-issue", args=[sa.pk]),
        {"name": "sa-key", "days": 30, "allow_write": "on"},
    )
    assert tok_resp.status_code == 200
    assert "gtc_sa_" in tok_resp.content.decode("utf-8")
    sa_tok = AccessToken.objects.filter(user=sa_user).latest("created_at")

    # Inspect OpenAPI schema via REST using issued service-account token.
    _sa_tok_obj, sa_raw = AccessToken.issue(
        user=sa_user, kind=sa_tok.kind, name="sa-raw", days=30, allow_write=True, created_by=admin
    )
    assert client.get("/api/v1/schema/?format=json", HTTP_AUTHORIZATION=f"Bearer {sa_raw}").status_code == 200
    assert mcp_rpc_call(client, sa_raw, "ping").status_code in (401, 403)

    # 2. Register OAuth client & obtain RO + RW personal MCP keys via PKCE S256.
    reg = client.post(
        "/oauth/register",
        json.dumps({"client_name": "S6 Client", "redirect_uris": ["http://127.0.0.1:4321/cb"]}),
        content_type="application/json",
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]
    c_arch = _web(architect)

    def _oauth_issue(*, allow_write: bool, name: str) -> str:
        verifier, challenge = pkce_pair()
        q = (
            f"?response_type=code&client_id={client_id}&redirect_uri=http://127.0.0.1:4321/cb"
            f"&code_challenge={challenge}&code_challenge_method=S256"
        )
        post_data = {"name": name, "days": 7}
        if allow_write:
            post_data["allow_write"] = "on"
        consent = c_arch.post(reverse("management:mcp-oauth-authorize") + q, post_data)
        assert consent.status_code == 302
        code = unquote(re.search(r"code=([^&]+)", consent["Location"]).group(1))
        ex = client.post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:4321/cb",
                "code_verifier": verifier,
            },
        )
        assert ex.status_code == 200
        return ex.json()["access_token"]

    ro_raw = _oauth_issue(allow_write=False, name=f"{tag}_ro")
    rw_raw = _oauth_issue(allow_write=True, name=f"{tag}_rw")
    assert ro_raw.startswith("gtc_mcp_") and rw_raw.startswith("gtc_mcp_")

    # 3. Draft BPMS process & steps via /mcp using writable key.
    choices_res = mcp_rpc_call(
        client, rw_raw, "tools/call", {"name": "get", "arguments": {"path": "portfolio/processes/choices"}}
    )
    _, _, choices_json = choices_res.json()["result"]["content"][0]["text"].partition("\n")
    cat_id = json.loads(choices_json)["categories"][0]["id"]

    proc_res = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {
            "name": "write",
            "arguments": {
                "method": "POST",
                "path": "portfolio/processes",
                "data": {
                    "code": f"BPM-{tag}".upper()[:24],
                    "name": f"Service Access Request {tag}",
                    "description": "BPMS drafted via MCP",
                    "purpose": "Govern access",
                    "category": cat_id,
                    "unit": str(unit.pk),
                    "owner": architect.pk,
                    "inputs": "Ticket",
                    "outputs": "Access granted",
                    "next_review": (timezone.localdate() + timedelta(days=180)).isoformat(),
                },
            },
        },
    ).json()["result"]
    assert proc_res["isError"] is False
    _, _, proc_json = proc_res["content"][0]["text"].partition("\n")
    proc_id = json.loads(proc_json)["id"]

    steps_res = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {
            "name": "write",
            "arguments": {
                "method": "POST",
                "path": f"portfolio/processes/{proc_id}/steps",
                "data": {
                    "steps": [
                        {"name": "Intake", "performer": "starter", "duration": 1},
                        {"name": "Approval", "performer": "owner", "duration": 2},
                    ]
                },
            },
        },
    ).json()["result"]
    assert steps_res["isError"] is False

    # 4. Enforce read-only denial & settings/integrations isolation, plus audit attribution.
    ro_err = mcp_rpc_call(
        client,
        ro_raw,
        "tools/call",
        {"name": "write", "arguments": {"method": "POST", "path": "portfolio/processes", "data": {}}},
    ).json()
    assert ro_err["error"]["code"] == -32602

    for denied in ("settings/users", "integrations/glpi"):
        res = mcp_rpc_call(
            client, rw_raw, "tools/call", {"name": "get", "arguments": {"path": denied}}
        ).json()["result"]
        assert res["isError"] is True

    rw_token = AccessToken.objects.get(name=f"{tag}_rw")
    assert AuditEvent.objects.filter(object_id=str(proc_id), metadata__access_key=rw_token.key_id).exists()
    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    assert json.loads(out.getvalue())["status"] == "ok"


# ==============================================================================
# Scenario 7 (#1, #5, #9, #12, #15, #16): Editorial Publication & Public Portal
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_07_editorial_publication_and_public_portal_security(repo_root: Path, user_factory):
    tag = _uid("s7")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Portal Unit {tag}")
    editor = user_factory(role=Role.EDITOR, unit=unit, username=f"{tag}_editor")
    publisher = user_factory(role=Role.PUBLISHER, unit=unit, username=f"{tag}_publisher")
    svc = Service.objects.create(
        name=f"Digital Citizen ID {tag}",
        service_type=ServiceType.BUSINESS,
        description="Unified authentication service",
        unit=unit,
        owner=editor,
        audience="All citizens",
    )

    c_ed = _web(editor)
    c_pub = _web(publisher)
    assert (
        c_ed.post(
            reverse("management:publication-prepare", args=["SERVICE", svc.pk]),
            data={"title": svc.name, "summary": "Citizen identity portal"},
        ).status_code
        == 302
    )
    pub = Publication.objects.get(resource_type="SERVICE", resource_id=svc.pk)
    assert (
        c_ed.post(
            reverse("management:publication-submit", args=[pub.pk]),
            data={"reviewer": str(publisher.pk)},
        ).status_code
        == 302
    )
    # SoD: EDITOR cannot self-approve.
    assert (
        c_ed.post(
            reverse("management:publication-approve", args=[pub.pk]), data={"notes": "Self"}
        ).status_code
        == 403
    )

    assert (
        c_pub.post(
            reverse("management:publication-approve", args=[pub.pk]),
            data={"notes": "Ready for public portal"},
        ).status_code
        == 302
    )
    pub.refresh_from_db()
    assert pub.state == PublicationState.PUBLISHED
    snap = PublishedSnapshot.objects.get(publication=pub, withdrawn_at__isnull=True)
    assert snap.checksum

    # Anonymous portal responses & cache headers vs authenticated bypass.
    anon = _web()
    services_resp = anon.get(reverse("public:services"))
    assert services_resp.status_code == 200
    assert f"Digital Citizen ID {tag}" in services_resp.content.decode("utf-8")

    detail_url = reverse("public:service-detail", args=[svc.slug])
    detail_resp = anon.get(detail_url)
    assert detail_resp.status_code == 200
    assert "public" in detail_resp["Cache-Control"]
    detail_html = detail_resp.content.decode("utf-8")
    assert detail_html.index("js/theme.js") < detail_html.index("css/igovmanager.css")
    for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
        assert forbidden not in detail_html

    od_resp = anon.get(reverse("public:open-data", args=["services", "json"]))
    assert od_resp.status_code == 200
    assert f"Digital Citizen ID {tag}" in od_resp.content.decode("utf-8")

    auth_detail = c_ed.get(detail_url)
    assert auth_detail.status_code == 200
    assert "no-store" in auth_detail["Cache-Control"]
    assert "Cookie" in auth_detail.get("Vary", "")

    proxy_inc = (repo_root / "nginx" / "proxy_locations.inc").read_text()
    assert "proxy_cache_bypass $has_authenticated_session;" in proxy_inc

    # Withdraw preserves snapshot history while hiding public output.
    assert (
        c_pub.post(
            reverse("management:publication-withdraw", args=[pub.pk]),
            data={"reason": "Service retired"},
        ).status_code
        == 302
    )
    assert PublishedSnapshot.objects.filter(publication=pub).count() == 1
    assert anon.get(detail_url).status_code == 404
    assert f"Digital Citizen ID {tag}" not in anon.get(
        reverse("public:open-data", args=["services", "json"])
    ).content.decode("utf-8")


# ==============================================================================
# Scenario 8 (#1, #5, #14, #15, #16): Build, Assets, Locale & Readiness Audit
# ==============================================================================


@pytest.mark.django_db
def test_t4_scenario_08_build_assets_locale_and_deployment_readiness_audit(repo_root: Path, tmp_path: Path):
    # 1. Packaging & CI compilemessages parity against .gitignore.
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text())
    deps = [d.lower() for d in pyproject["project"]["dependencies"]]
    assert any(d.startswith("pyyaml") for d in deps)

    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text())
    python_runs = "\n".join(str(step.get("run", "")) for step in ci["jobs"]["python"]["steps"])
    assert "gettext" in python_runs and "compilemessages" in python_runs
    assert "locale/**/*.mo" in (repo_root / ".gitignore").read_text()

    msgfmt = shutil.which("msgfmt")
    assert msgfmt is not None
    for po_path in sorted((repo_root / "locale").glob("*/LC_MESSAGES/django.po")):
        mo_out = tmp_path / f"{po_path.parts[-3]}.mo"
        res = subprocess.run(
            [msgfmt, "--check", "-o", str(mo_out), str(po_path)], capture_output=True, text=True
        )
        assert res.returncode == 0, res.stderr

    # 2. Nginx variable closure across all conf files.
    proxy_inc = (repo_root / "nginx" / "proxy_locations.inc").read_text()
    assert "$govtic_hsts" in proxy_inc
    for conf_rel in ("nginx/default.conf", "nginx/tls.conf", "deploy/acceptance/nginx.conf"):
        text = (repo_root / conf_rel).read_text()
        assert "map $govtic_forwarded_proto $govtic_hsts" in text
        assert "map $http_cookie $has_authenticated_session" in text

    # 3. CSS semantic tokens & Tailwind build parity.
    tokens_css = (repo_root / "frontend" / "tokens.css").read_text()
    for token in ("--gov-ink:", "--gov-text-md:", "--gov-font-regular:"):
        assert token in tokens_css
    tailwind_bin = repo_root / "node_modules" / ".bin" / "tailwindcss"
    if tailwind_bin.is_file():
        built_css = tmp_path / "igovmanager.css"
        tw = subprocess.run(
            [str(tailwind_bin), "-i", "frontend/app.css", "-o", str(built_css), "--minify"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert tw.returncode == 0, tw.stderr
        assert built_css.read_bytes() == (repo_root / "static" / "css" / "igovmanager.css").read_bytes()

    # 4. Template compilation & canonical UI classes & zero |safe.
    compiled = 0
    for root in (
        repo_root / "templates",
        repo_root / "core" / "templates",
        repo_root / "governance" / "templates",
    ):
        for path in sorted(root.rglob("*.html")):
            rel = path.relative_to(root).as_posix()
            assert loader.get_template(rel) is not None
            txt = path.read_text()
            assert "|safe" not in txt, path
            for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
                assert forbidden not in txt, f"{path}: {forbidden}"
            compiled += 1
    assert compiled >= 440

    # 5. Django system check, OpenAPI SchemaGenerator validation, and production_check fail-closed.
    call_command("check")
    schema = SchemaGenerator().get_schema(request=None, public=True)
    assert "paths" in schema and "/api/v1/tasks/" in schema["paths"]
    with pytest.raises(CommandError):
        call_command("production_check", "--offline")

    # 6. Test suite hygiene, migration gate placement, form localization & choice-literal parity (#14).
    from django import forms
    from django.apps import apps
    from django.db import models
    from django.utils import translation

    from core.form_presentation import field_presentation, form_layout
    from governance.forms import ImportUploadForm, PositionForm, ServiceForm, StyledModelForm

    importlib.import_module("compliance.forms")
    importlib.import_module("governance.grc_forms")

    fin_mig = repo_root / "tests" / "migrations" / "test_financial_migration.py"
    assert fin_mig.is_file()
    assert not (repo_root / "tests" / "integration" / "test_financial_migration.py").exists()
    fin_mig_src = fin_mig.read_text()
    assert "pytest.mark.slow" in fin_mig_src
    assert "pytest.mark.migration" in fin_mig_src

    pytest_cfg = pyproject["tool"]["pytest"]["ini_options"]
    assert "--strict-markers" in pytest_cfg["addopts"]
    assert pytest_cfg["faulthandler_timeout"] >= 300
    declared_markers = {m.split(":")[0].strip() for m in pytest_cfg["markers"]}
    assert {
        "postgres",
        "migration",
        "browser",
        "external",
        "slow",
        "locale",
        "no_lock_order_guard",
    } <= declared_markers

    misplaced_migrations = []
    for path in (repo_root / "tests").rglob("test_*.py"):
        rel = path.relative_to(repo_root)
        if rel.parts[:2] == ("tests", "e2e_review"):
            continue
        source = path.read_text()
        if "MigrationExecutor" not in source:
            continue
        tree = ast.parse(source)
        if not any(isinstance(node, ast.Attribute) and node.attr == "migrate" for node in ast.walk(tree)):
            continue
        in_migrations = rel.parts[:2] == ("tests", "migrations") and path.name != "test_initial_migrations.py"
        has_gate_marker = "pytest.mark.postgres" in source or (
            "pytest.mark.slow" in source and "pytest.mark.migration" in source
        )
        if not in_migrations and not has_gate_marker:
            misplaced_migrations.append(str(rel))
    assert not misplaced_migrations, misplaced_migrations

    with translation.override("pt-br"):
        checked_forms = 0
        for cls in [*StyledModelForm.__subclasses__(), ImportUploadForm]:
            if issubclass(cls, forms.ModelForm) and cls._meta.model is None:
                continue
            form = cls(unit=OrganizationUnit()) if cls is PositionForm else cls()
            layout = form_layout(form)
            layout_names = [f.name for sec in layout["sections"] for f in sec["fields"]]
            assert sorted(layout_names) == sorted(f.name for f in form.visible_fields())
            for f in form.visible_fields():
                assert field_presentation(f) is not None
            checked_forms += 1
        assert checked_forms >= 10
        cp_blank = ContingencyPlanForm()
        assert cp_blank.fields["owner"].queryset.count() == 0
        assert ServiceForm().fields["service_type"].label == "Tipo de serviço"

    choice_tree = ast.parse((repo_root / "tests" / "architecture" / "test_choice_literals.py").read_text())
    not_choices: set[tuple[str, str]] = set()
    for node in choice_tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "NOT_CHOICES" for t in node.targets
        ):
            not_choices = ast.literal_eval(node.value)
            break
    assert ("result", "EXCEPTION") in not_choices

    known_values: dict[str, set[str]] = {}
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(field, models.CharField) and field.choices:
                known_values.setdefault(field.name, set()).update(str(v) for v, _ in field.flatchoices)
    enum_values: set[str] = set()
    for app_name in ("core", "work", "governance", "compliance", "integrations"):
        for py_path in (repo_root / app_name).rglob("*.py"):
            if "migrations" in py_path.parts:
                continue
            mod = importlib.import_module(".".join(py_path.relative_to(repo_root).with_suffix("").parts))
            for obj in vars(mod).values():
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, models.Choices)
                    and obj.__module__.startswith(app_name)
                ):
                    enum_values.update(str(m.value) for m in obj)

    enumish = re.compile(r"^[A-Z][A-Z0-9_]*$")
    tmpl_cmp = re.compile(r"""\.(\w+)\s*(?:==|!=)\s*['"]([^'"]+)['"]""")
    stale_literals: list[str] = []
    for root in (
        repo_root / "templates",
        repo_root / "core" / "templates",
        repo_root / "governance" / "templates",
    ):
        for html_path in sorted(root.rglob("*.html")):
            for lineno, line in enumerate(html_path.read_text().splitlines(), 1):
                for tag in re.findall(r"\{%-?\s*(?:if|elif)\b.*?%\}", line):
                    for fld, val in tmpl_cmp.findall(tag):
                        if (
                            fld in known_values
                            and enumish.match(val)
                            and val not in known_values[fld]
                            and val not in enum_values
                            and (fld, val) not in not_choices
                            and not (fld == "action" and val.startswith("WORKFLOW_"))
                        ):
                            stale_literals.append(
                                f"{html_path.relative_to(repo_root)}:{lineno} {fld} == {val!r}"
                            )
    assert not stale_literals, stale_literals

    assert (repo_root / "tests" / "e2e_review" / "__init__.py").is_file()
    for e2e_py in sorted((repo_root / "tests" / "e2e_review").glob("*.py")):
        e2e_tree = ast.parse(e2e_py.read_text())
        for node in ast.walk(e2e_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (
                        alias.name.startswith("tests.")
                        and any(p.startswith("test_") for p in alias.name.split(".")[1:])
                    ), f"{e2e_py}: {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not (
                    node.module.startswith("tests.")
                    and any(p.startswith("test_") for p in node.module.split(".")[1:])
                ), f"{e2e_py}: {node.module}"
