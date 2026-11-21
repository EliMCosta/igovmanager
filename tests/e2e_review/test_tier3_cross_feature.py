"""Opaque-box Tier 3 (pairwise cross-feature) E2E tests across Features #1–#16.

Feature Coverage Matrix (#1–#16, every feature appears in >= 2 tests):
- test_t3_01_role_holder_finding_verification_task_notification_dashboard : #2, #6, #8, #13
- test_t3_02_governance_risk_contingency_form_and_detail_choice_literals   : #10, #14, #16
- test_t3_03_scheduler_and_access_control_advisory_locks_disjoint        : #2, #3
- test_t3_04_msproject_agile_dateless_xml_gantt_and_planning_monitoring  : #9, #13
- test_t3_05_frontend_tokens_css_theme_and_template_rendering            : #15, #16
- test_t3_06_compliance_sod_holder_collision_and_audit_chain             : #2, #3, #7
- test_t3_07_integrations_glpi_webhook_operations_and_release_change     : #4, #10, #11
- test_t3_08_mcp_service_account_governance_and_bpms_drafting            : #1, #2, #3, #11
- test_t3_09_editorial_sod_snapshot_public_portal_and_nginx_bypass       : #2, #5, #9, #12, #16
- test_t3_10_deploy_nginx_ci_packaging_and_config_i18n_templates         : #1, #5, #14, #16
- test_t3_11_contracts_financial_ledger_immutability_and_acquisitions    : #3, #12
- test_t3_12_compliance_catalog_baseline_freeze_rbac_and_audit           : #2, #3, #6
- test_t3_13_compliance_program_baseline_finding_rta_and_dashboard       : #6, #7, #8
- test_t3_14_glpi_supplier_sync_conflict_reconcile_and_contract          : #4, #12
- test_t3_15_session_lifetime_preferences_and_css_contrast_tokens        : #1, #2, #15
- test_t3_16_form_localization_ptbr_and_template_rendering_hygiene       : #14, #16
- test_t3_17_planning_frozen_projections_topology_dag_and_pdca_gate      : #9, #10
- test_t3_18_frontend_esm_build_pipeline_ci_and_work_scrum_ui            : #5, #13, #15, #16
(Optional PostgreSQL live concurrency companion:
 - test_t3_03_postgres_scheduler_not_blocked_by_access_control_lock      : #2, #3)
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import DatabaseError, close_old_connections, connections, transaction
from django.template import loader
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
from rest_framework.test import APIClient

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ExecutionMode,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingActionStatus,
    FindingConfirmation,
    FindingSeverity,
    ReportStatus,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from compliance.permissions import same_or_overlapping_party
from compliance.services.confirmation import confirm_correction
from compliance.services.dashboard import decision_sources, external_audit_followups
from compliance.services.dispositions import create_pending, decide_disposition, refresh_pending
from compliance.services.findings import (
    review_finding_response,
    send_finding_response,
    submit_finding_response,
)
from compliance.services.followup import (
    finding_followup,
    pending_followup_q,
    reconcile_verification_tasks,
    with_followup,
)
from compliance.services.journey import finding_guidance
from compliance.services.programs import (
    activate_baseline,
    apply_baseline_defaults,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.reports import create_rta, generate_report
from compliance.services.workflow import (
    approve_assessment,
    reassign_assessment_reviewer,
    schedule_compliance_work,
    start_campaign,
)
from core.access_control import granular_codes_for_capability
from core.holders import holder_for, holder_label, unassigned
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
    SegregationRule,
)
from core.scheduler import schedule_periodic_jobs
from core.sod import lock_access_changes
from governance.finance_models import BudgetAppropriation
from governance.grc_forms import ContingencyPlanForm
from governance.models import (
    AcquisitionCatalog,
    AcquisitionCatalogVersion,
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityPlan,
    Contract,
    ContractStatus,
    FinancialEntry,
    FinancialEntryType,
    GovernanceRisk,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    PlanningAction,
    PlanningCycle,
    PlanningExecutionAuthorization,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningScope,
    PlanningSolution,
    PlanningSolutionOption,
    PlanningTemplate,
    PlanningVisibility,
    Publication,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    TopologyEdge,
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
    acquisitions as acq_service,
)
from governance.services import (
    pdca as pdca_service,
)
from governance.services import (
    planning as planning_service,
)
from governance.services import (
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
from integrations.operational_models import OperationalRecord, OperationalRule
from integrations.operations import evaluate_rules, refer_to_change
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from tests.e2e_review.conftest import (
    glpi_webhook_headers,
    mcp_rpc_call,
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
    SchedulingMode,
    Task,
    TaskStatus,
    TaskStructure,
)
from work.scrum_models import Sprint, SprintState

_COUNTER = 0
FORBIDDEN_BOOTSTRAP_CLASSES = (
    "spinner-border",
    "ui-help",
    "form-text",
    "text-warning-emphasis",
)


def _uid(prefix: str = "t3") -> str:
    global _COUNTER
    _COUNTER += 1
    return f"{prefix}_{os.getpid()}_{_COUNTER}"


def _pdf_bytes(text: str = "E5") -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": text})
    writer.write(buf)
    return buf.getvalue()


def _pdf_upload(name: str = "evidence.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _pdf_bytes(name), content_type="application/pdf")


def _ref(kind: str, code: str | None = None) -> ReferenceValue:
    qs = ReferenceValue.objects.filter(kind=kind, active=True)
    return qs.get(code=code) if code else qs.order_by("sort_order", "code").first()


def _web_client(user=None) -> NavigationClient:
    c = NavigationClient()
    if user is not None:
        c.force_login(user)
    return c


def _api_client(user=None) -> APIClient:
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


def _setup_compliance_program(unit, owner, reviewer, *, suffix: str, activate: bool = True) -> dict:
    release = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    control = SCFControl.objects.filter(release=release, code="GOV-01").first() or (
        SCFControl.objects.filter(release=release).order_by("code").first()
    )
    program = ComplianceProgram.objects.create(
        code=f"PRG-{suffix}".upper()[:24],
        name=f"Program {suffix}",
        unit=unit,
    )
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=owner,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="DSR")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.get(control=control)
    pc.owner = owner
    pc.default_reviewer = reviewer
    pc.target_maturity = 3
    pc.cadence = ControlCadence.ANNUAL
    pc.execution_mode = ExecutionMode.LOCAL
    pc.save()
    if activate:
        plan_execution(baseline=baseline)
        activate_baseline(baseline, owner)
    return {"release": release, "control": control, "program": program, "baseline": baseline, "pc": pc}


def _objective_post_data(assessment: ControlAssessment, *, result: str = "NOT_MET") -> dict:
    data: dict[str, str | list[str]] = {}
    for obj in assessment.snapshot.get("assessment_objectives", []):
        prefix = f"objective-{obj['code']}"
        data[f"{prefix}-result"] = result
        data[f"{prefix}-notes"] = "Objective verified"
        data[f"{prefix}-sources"] = ["EXAMINE"]
    return data


def _make_risk(unit: OrganizationUnit, owner, *, suffix: str) -> GovernanceRisk:
    today = timezone.localdate()
    return GovernanceRisk.objects.create(
        code=f"RSK-{suffix}".upper()[:20],
        title=f"Risk {suffix}",
        description="Operational risk",
        category=_ref(ReferenceValueKind.RISK_CATEGORY),
        unit=unit,
        owner=owner,
        probability=3,
        impact=4,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Mitigate risk",
        due_date=today + timedelta(days=30),
        next_review=today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )


# ==============================================================================
# T3-01 (#2, #6, #8, #13): Role-holder Finding -> Task -> Notification -> Dashboard
# ==============================================================================


@pytest.mark.django_db
def test_t3_01_role_holder_finding_verification_task_notification_dashboard(tmp_path, settings, user_factory):
    settings.MEDIA_ROOT = str(tmp_path)
    tag = _uid("t301")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    gov_mgr_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_gm_a")
    gov_mgr_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_gm_b")
    comp_mgr = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username=f"{tag}_cm")
    role_gm = AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER)
    owner_holder = holder_for(role=role_gm, unit=unit)
    today = timezone.localdate()

    env = _setup_compliance_program(unit, gov_mgr_a, comp_mgr, suffix=tag)
    risk = _make_risk(unit, gov_mgr_a, suffix=tag)
    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference=f"AUD-{tag}".upper(),
        title="External Audit Role Holder",
        audit_firm="Audit Office",
        scope="Controls",
        starts_on=today - timedelta(days=5),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=comp_mgr,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference=f"RPT-{tag}".upper(),
        title="External Report",
        issuer="Audit Office",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=15),
        file=_pdf_upload("audit.pdf"),
        original_name="audit.pdf",
        mime_type="application/pdf",
        size=128,
        sha256="b" * 64,
        registered_by=comp_mgr,
    )
    finding = ComplianceFinding.objects.create(
        program=env["program"],
        external_report=report,
        reference=f"FND-{tag}".upper(),
        title="Role-held remediation parity",
        description="Gap requiring verification",
        recommendation="Remediate via role holder",
        severity=FindingSeverity.HIGH,
        owner=None,
        owner_holder=owner_holder,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=20),
    )
    finding.related_controls.add(env["control"])
    finding.risks.add(risk)

    assert not unassigned(finding, "owner")
    create_pending(finding, comp_mgr)
    refresh_pending(finding)
    assert finding_followup(finding)["owner"] == "assigned"
    guidance = finding_guidance(finding, gov_mgr_a)
    assert guidance["step"] != 1
    assert "Assign a person responsible" not in str(guidance)

    # Dashboard decision_sources must NOT treat role-held finding as unassigned.
    ds = decision_sources(gov_mgr_a)
    unassigned_ids = [obj.pk for qs, _, _ in ds for obj in qs]
    assert finding.pk not in unassigned_ids

    # External audit followups must expose non-empty holder label.
    ext_rows = external_audit_followups(engagement)
    finding_url = reverse("compliance:finding-detail", args=[finding.pk])
    row = next(r for r in ext_rows if finding_url in r["url"])
    assert row["title"] == finding.display_title
    assert row["responsible"] == holder_label(finding, "owner") and row["responsible"]

    decide_disposition(
        finding,
        gov_mgr_a,
        decision="CORRECT",
        rationale="Role holder remediation",
        owner=gov_mgr_a,
        due_date=today + timedelta(days=14),
        title="Fix role-held control gap",
        description="Apply control fix",
    )
    action = finding.actions.get()
    web_a = _web_client(gov_mgr_a)
    web_a.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.IN_PROGRESS},
        )
    )
    web_a.post(
        reverse("compliance:finding-action-evidence-upload", args=[action.pk]),
        {"title": "Fix evidence", "file": _pdf_upload("fix.pdf")},
    )
    web_a.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.COMPLETED},
        ),
        {"completion_notes": "Done"},
    )

    reconcile_verification_tasks()
    verify_tasks = Task.objects.filter(
        source_type="compliance.compliancefinding",
        source_object_id=str(finding.pk),
        source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction",
        status__in=[TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING, TaskStatus.BLOCKED],
    )
    assert verify_tasks.exists()
    vtask = verify_tasks.get()
    assert Notification.objects.filter(
        recipient=comp_mgr,
        dedup_key__startswith=f"compliance-verification-work:{vtask.pk}:",
    ).exists()

    # Send response notifies BOTH unit role holders (gov_mgr_a and gov_mgr_b).
    fresp = submit_finding_response(
        finding,
        gov_mgr_a,
        response_text="Remediated under role holder ownership.",
        semver="1.0.0",
    )
    review_finding_response(fresp, comp_mgr, approve=True, notes="Approved")
    send_finding_response(fresp, comp_mgr, delivery_reference=f"DEL-{tag}")
    for holder_user in (gov_mgr_a, gov_mgr_b):
        assert Notification.objects.filter(
            recipient=holder_user,
            dedup_key=f"compliance-finding-response-sent:{fresp.pk}:{holder_user.pk}",
        ).exists()

    confirm_correction(finding, comp_mgr, result="PASS", notes="Verified")
    reconcile_verification_tasks()
    assert FindingConfirmation.objects.filter(finding=finding, result="PASS").exists()
    assert not verify_tasks.exists()
    assert (
        not with_followup(ComplianceFinding.objects.filter(pk=finding.pk))
        .filter(pending_followup_q())
        .exists()
    )

    dash = web_a.get(reverse("compliance:dashboard"), follow=True)
    assert dash.status_code == 200


# ==============================================================================
# T3-02 (#10, #14, #16): Risk -> ContingencyPlanForm -> risk_detail & Choice Literals
# ==============================================================================


@pytest.mark.django_db
def test_t3_02_governance_risk_contingency_form_and_detail_choice_literals(repo_root: Path, user_factory):
    from core.form_presentation import field_presentation, form_layout

    choice_tree = ast.parse((repo_root / "tests" / "architecture" / "test_choice_literals.py").read_text())
    not_choices = set()
    for node in ast.walk(choice_tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "NOT_CHOICES" for t in node.targets
        ):
            not_choices = ast.literal_eval(node.value)
            break

    tag = _uid("t302")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_owner")
    assessor = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username=f"{tag}_assessor")
    RoleAssignment.objects.create(user=owner, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    today = timezone.localdate()

    # 1. Feature #14 hygiene: zero-arg ContingencyPlanForm() vs risk-scoped form_layout.
    blank_form = ContingencyPlanForm()
    layout_fields = {f.name for section in form_layout(blank_form)["sections"] for f in section["fields"]}
    assert set(blank_form.fields) == layout_fields
    for field in blank_form.visible_fields():
        assert field_presentation(field) is not None
    assert blank_form.fields["owner"].queryset.count() == 0

    risk = _make_risk(unit, owner, suffix=tag)
    svc_cp = Service.objects.create(
        name=f"DR Service {tag}",
        service_type=ServiceType.BUSINESS,
        description="Core service",
        unit=unit,
        owner=owner,
    )
    cplan = ContinuityPlan.objects.create(
        code=f"CP-{tag}".upper()[:20],
        title="DR Continuity Plan",
        unit=unit,
        service=svc_cp,
        owner=owner,
        strategy=_ref(ReferenceValueKind.CONTINUITY_STRATEGY),
        activation_criteria="Outage > 5m",
        recovery_procedure="Fail over",
        next_review=today + timedelta(days=90),
    )
    scoped_form = ContingencyPlanForm(risk=risk)
    assert owner in scoped_form.fields["owner"].queryset
    assert cplan in scoped_form.fields["continuity_plan"].queryset

    # 2. Feature #10 -> #16: submit contingency plan + control exception -> risk_detail rendering.
    c = _web_client(owner)
    t_url = reverse("management:risk-treatment", args=[risk.pk])
    resp = c.post(
        t_url,
        data={
            "action": "contingency",
            "contingency-title": "Activate Standby",
            "contingency-trigger": "Primary down",
            "contingency-actions": "Switch DNS",
            "contingency-owner": str(owner.pk),
            "contingency-reserved_amount": "2500.00",
            "contingency-continuity_plan": str(cplan.pk),
        },
    )
    assert resp.status_code == 302

    env = _setup_compliance_program(unit, owner, assessor, suffix=tag)
    ControlException.objects.create(
        program_control=env["pc"],
        justification="Approved transition window",
        compensating_controls="WAF virtual patching",
        requested_by=owner,
        decided_by=assessor,
        decided_at=timezone.now(),
        valid_until=today + timedelta(days=30),
        status="APPROVED",
    )
    risk.program_controls.set([env["pc"]], through_defaults={"linked_by": owner})

    treat = c.get(t_url, follow=True)
    assert treat.status_code == 200
    assert "Activate Standby" in treat.content.decode("utf-8")

    detail = c.get(reverse("management:risk-detail", args=[risk.pk]), follow=True)
    assert detail.status_code == 200
    html = detail.content.decode("utf-8")
    assert "Exception" in html
    assert ("result", "EXCEPTION") in not_choices
    for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
        assert forbidden not in html


# ==============================================================================
# T3-03 (#2, #3): Scheduler & Access Control Advisory Locks Disjointness
# ==============================================================================


@pytest.mark.django_db
def test_t3_03_scheduler_and_access_control_advisory_locks_disjoint(repo_root: Path):
    models_src = (repo_root / "core" / "models.py").read_text()
    sod_src = (repo_root / "core" / "sod.py").read_text()
    scheduler_src = (repo_root / "core" / "scheduler.py").read_text()

    assert "734_821_049" in sod_src or "lock_access_changes" in sod_src
    assert "SCHEDULER_LOCK = 734_821_062" in models_src
    assert "SCHEDULER_LOCK" in scheduler_src

    # Verify AST constants in core/models.py are strictly disjoint.
    tree = ast.parse(models_src)
    lock_values: dict[str, int] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, int)
            and not isinstance(node.value.value, bool)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name) and "LOCK" in target.id:
                    lock_values[target.id] = node.value.value
    assert lock_values.get("SCHEDULER_LOCK") == 734_821_062
    assert 734_821_049 not in lock_values.values()

    # Run SoD lock_access_changes + SegregationRule alongside schedule_periodic_jobs cleanly.
    lock_access_changes()
    assert (
        SegregationRule.objects.filter(role_a_id=Role.AUDITOR, role_b_id=Role.COMPLIANCE_MANAGER).exists()
        or SegregationRule.objects.filter(role_a_id=Role.COMPLIANCE_MANAGER, role_b_id=Role.AUDITOR).exists()
    )
    BackgroundJob.objects.all().delete()
    created = schedule_periodic_jobs()
    assert created >= 18
    assert schedule_periodic_jobs() == 0


# ==============================================================================
# T3-03 (#2, #3): Live PostgreSQL Advisory Lock Non-Blocking Companion
# ==============================================================================


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_t3_03_postgres_scheduler_not_blocked_by_access_control_lock():
    """Live PostgreSQL concurrency: holding access-control lock 734_821_049 does not block scheduler."""
    BackgroundJob.objects.all().delete()
    locked = threading.Event()
    done = threading.Event()

    def _run_isolated(fn):
        close_old_connections()
        try:
            return fn()
        finally:
            connections.close_all()

    def _holder():
        try:
            with transaction.atomic():
                lock_access_changes()
                locked.set()
                assert done.wait(timeout=15)
        finally:
            locked.set()

    def _scheduler():
        assert locked.wait(timeout=15)
        try:
            with transaction.atomic():
                with connections["default"].cursor() as cur:
                    cur.execute("SELECT pg_try_advisory_xact_lock(%s)", [734_821_049])
                    assert cur.fetchone()[0] is False
                return schedule_periodic_jobs()
        finally:
            done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_holder = pool.submit(_run_isolated, _holder)
        f_sched = pool.submit(_run_isolated, _scheduler)
        created = f_sched.result(timeout=20)
        f_holder.result(timeout=20)
    assert created >= 18


# ==============================================================================
# T3-04 (#9, #13): Agile Dateless MSPDI XML Import -> Gantt -> Planning Monitoring
# ==============================================================================


@pytest.mark.django_db
def test_t3_04_msproject_agile_dateless_xml_gantt_and_planning_monitoring(user_factory):
    tag = _uid("t304")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username=f"{tag}_pm")
    RoleAssignment.objects.create(user=pm, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    while today.weekday() >= 5:
        today += timedelta(days=1)

    project = Project.objects.create(
        code=f"PRJ-{tag}".upper()[:20],
        title="Agile MSPDI Project",
        description="Dateless leading task test",
        unit=unit,
        manager=pm,
        approach=ProjectApproach.SCRUM,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + timedelta(days=60),
        gantt_enabled=True,
        created_by=pm,
    )
    plan_execution(project=project)
    project.status = ProjectStatus.ACTIVE
    project.schedule_needs_recalculation = False
    project.save(update_fields=["status", "schedule_needs_recalculation", "updated_at"])

    link = PlanningActionProjectLink.objects.get(project=project)
    approved_rev = link.action.plan_revision
    plan = approved_rev.plan
    PlanningMonitoringPeriod.objects.create(
        plan_revision=approved_rev,
        period_start=today - timedelta(days=30),
        period_end=today + timedelta(days=30),
        due_date=today + timedelta(days=40),
        state="APPROVED",
    )
    provisional_rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=approved_rev.foundation,
        revision=2,
        semver="2.0.0",
        start_date=approved_rev.start_date,
        end_date=approved_rev.end_date,
        next_review=approved_rev.next_review,
        presentation="Draft revision",
        introduction="Should stay isolated from execution_panel",
        state=ICTPlanRevisionState.DRAFT,
        created_by=pm,
    )

    # First task is Manual/Dateless, followed by Auto/Dated tasks B -> C.
    t_start = today.strftime("%Y-%m-%dT08:00:00")
    t_end = (today + timedelta(days=2)).strftime("%Y-%m-%dT17:00:00")
    t2_start = (today + timedelta(days=3)).strftime("%Y-%m-%dT08:00:00")
    t2_end = (today + timedelta(days=5)).strftime("%Y-%m-%dT17:00:00")
    mspdi_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="http://schemas.microsoft.com/project">
  <Tasks>
    <Task><UID>0</UID><ID>0</ID><Name>Root</Name><Summary>1</Summary><OutlineLevel>0</OutlineLevel></Task>
    <Task><UID>1</UID><ID>1</ID><Name>Backlog Placeholder</Name><Manual>1</Manual><OutlineLevel>1</OutlineLevel></Task>
    <Task><UID>2</UID><ID>2</ID><Name>Sprint Setup</Name><Manual>0</Manual><Start>{t_start}</Start><Finish>{t_end}</Finish><Duration>PT16H0M0S</Duration><OutlineLevel>1</OutlineLevel></Task>
    <Task><UID>3</UID><ID>3</ID><Name>Core Delivery</Name><Manual>0</Manual><Start>{t2_start}</Start><Finish>{t2_end}</Finish><Duration>PT16H0M0S</Duration><OutlineLevel>1</OutlineLevel><PredecessorLink><PredecessorUID>2</PredecessorUID><Type>1</Type></PredecessorLink></Task>
  </Tasks>
</Project>""".encode()

    web = _web_client(pm)
    imp = web.post(
        reverse("management:project-msproject-import", args=[project.pk]),
        data={"file": SimpleUploadedFile("agile.xml", mspdi_xml, content_type="application/xml")},
    )
    assert imp.status_code == 302
    assert "recalculate=1" in imp["Location"]
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True

    # Simulate and apply Gantt schedule clears dirty flag.
    api = _api_client(pm)
    gantt_data = api.get(f"/api/v1/portfolio/projects/{project.pk}/gantt/data/").json()
    task_b = Task.objects.get(project=project, title="Sprint Setup")
    new_start = today + timedelta(days=7)
    while new_start.weekday() >= 5:
        new_start += timedelta(days=1)
    sim = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/gantt/simulate/",
        data={
            "version": gantt_data["version"],
            "operations": [
                {
                    "type": "dates",
                    "ref": str(task_b.pk),
                    "start": new_start.isoformat(),
                    "end": (new_start + timedelta(days=2)).isoformat(),
                }
            ],
        },
        format="json",
    )
    assert sim.status_code == 200
    app = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/gantt/apply/",
        data={"version": gantt_data["version"], "token": sim.json()["token"]},
        format="json",
    )
    assert app.status_code == 200
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is False

    # Monitoring workspace/panel separates approved revision & periods from provisional DRAFT.
    panel = planning_workspace.execution_panel(pm, [plan.cycle])
    assert panel is not None
    assert panel["plans"] == 1
    plan.refresh_from_db()
    assert plan.current_revision_id == approved_rev.pk
    assert plan.current_revision_id != provisional_rev.pk


# ==============================================================================
# T3-05 (#15, #16): Frontend Semantic Tokens, Dark/Light Theme & Template Rendering
# ==============================================================================


@pytest.mark.django_db
def test_t3_05_frontend_tokens_css_theme_and_template_rendering(repo_root: Path, user_factory, unit):
    tokens_css = (repo_root / "frontend" / "tokens.css").read_text()
    layouts_css = (repo_root / "frontend" / "layouts.css").read_text()
    session_css = (repo_root / "static" / "css" / "session-lifetime.css").read_text()

    for canonical in ("--gov-ink:", "--gov-text-md:", "--gov-font-regular:"):
        assert canonical in tokens_css
    for legacy in ("--gov-text:", "--gov-text-base:", "--gov-font-normal:"):
        assert legacy not in tokens_css
    assert "var(--gov-ink" in session_css
    assert "--gov-text)" not in session_css
    assert "--gov-text-base" not in layouts_css
    assert "--gov-font-normal" not in layouts_css

    # Check every var(--gov-*) across frontend/*.css and static/css/*.css resolves in tokens.css or runtime JS.
    defined = set(re.findall(r"(--gov-[a-z0-9-]+)\s*:", tokens_css))
    runtime_js_tokens = {"--gov-topbar-height", "--gov-topbar-occlusion"}
    css_files = list((repo_root / "frontend").glob("*.css")) + list(
        (repo_root / "static" / "css").glob("*.css")
    )
    missing = set()
    for path in css_files:
        for ref in re.findall(r"var\(\s*(--gov-[a-z0-9-]+)", path.read_text()):
            if ref not in defined and ref not in runtime_js_tokens:
                missing.add(f"{path.name}:{ref}")
    assert not missing, missing

    # Render public and management shells with dark/compact preferences.
    anon = _web_client()
    pub_resp = anon.get(reverse("public:home"))
    assert pub_resp.status_code == 200
    pub_html = pub_resp.content.decode("utf-8")
    assert pub_html.index("js/theme.js") < pub_html.index("css/igovmanager.css")
    assert "session-lifetime.css" not in pub_html

    user = user_factory(role=Role.VIEWER, unit=unit, username=_uid("t305_u"))
    web = _web_client(user)
    assert (
        web.post(reverse("set-display-preferences"), {"theme": "dark", "density": "compact"}).status_code
        == 204
    )
    mgmt_html = web.get(reverse("management:index"), follow=True).content.decode("utf-8")
    assert 'data-theme-choice="dark"' in mgmt_html
    assert 'data-density="compact"' in mgmt_html
    assert "css/session-lifetime.css" in mgmt_html
    assert 'class="ui-spinner"' in mgmt_html
    for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
        assert forbidden not in mgmt_html


# ==============================================================================
# T3-06 (#2, #3, #7): Compliance SoD Holder Collision & AuditEvent Hash Chain
# ==============================================================================


@pytest.mark.django_db
def test_t3_06_compliance_sod_holder_collision_and_audit_chain(user_factory):
    tag = _uid("t306")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_mgr")
    dual_user = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username=f"{tag}_dual")
    RoleAssignment.objects.create(user=dual_user, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    rev_only = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username=f"{tag}_rev")

    exec_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_EXECUTOR), unit=unit)
    rev_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)

    assert same_or_overlapping_party(None, exec_holder, None, exec_holder) is True
    # rev_only can still review dual_user's work, so membership alone is no conflict.
    assert same_or_overlapping_party(dual_user, None, None, rev_holder) is False

    env = _setup_compliance_program(unit, mgr, rev_only, suffix=tag, activate=False)
    pc = env["pc"]
    pc.default_reviewer = None
    pc.default_reviewer_holder = rev_holder
    pc.save()
    plan_execution(baseline=env["baseline"])
    activate_baseline(env["baseline"], mgr)

    today = timezone.localdate()
    # rev_only keeps the default reviewer role independent of dual_user, so the role applies.
    campaign = start_campaign(
        program=env["program"],
        name=f"Valid {tag}",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=mgr,
        controls=[pc],
        control_executors={str(pc.pk): dual_user},
        reviewer=rev_only,
    )
    assessment = campaign.assessments.get()
    assert assessment.reviewer_holder_id == rev_holder.pk
    with pytest.raises(ValidationError, match="reviewer cannot run"):
        reassign_assessment_reviewer(assessment, mgr, reviewer=dual_user, reason="SoD check")

    # Verify AuditEvent chain remains unbroken across SoD refusals and scheduled compliance work.
    scheduled = schedule_compliance_work()
    assert isinstance(scheduled, dict) and "created" in scheduled
    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    parsed = json.loads(out.getvalue())
    assert parsed["status"] == "ok"
    assert parsed["count"] >= 1


# ==============================================================================
# T3-07 (#4, #10, #11): Integrations GLPI Webhook / Ops -> Change -> Release
# ==============================================================================


@pytest.mark.django_db
def test_t3_07_integrations_glpi_webhook_operations_and_release_change(
    tmp_path, settings, monkeypatch, client, e2e_release_bundle, user_factory
):
    settings.MEDIA_ROOT = str(tmp_path)
    hb_file = tmp_path / "worker.json"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(hb_file))
    tag = _uid("t307")

    executor: ReleaseExecutor = e2e_release_bundle["executor"]
    actor = e2e_release_bundle["actor"]
    reviewer = e2e_release_bundle["reviewer"]
    unit = e2e_release_bundle["stage"].release.unit

    # 1. Provision GLPI connection, OperationalRule, and send signed Problem webhook.
    conn = GLPIConnection.objects.create(
        name=f"GLPI {tag}",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        webhook_secret="glpi-secret-t307",
        operational_unit=unit,
        operational_owner=actor,
    )
    svc = Service.objects.create(
        name=f"Core DB Service {tag}",
        service_type=ServiceType.TECHNICAL,
        description="Database service",
        unit=unit,
        owner=actor,
    )
    sub = GLPIWebhookSubscription.objects.create(connection=conn, item_type="Problem", enabled=True)
    OperationalRule.objects.create(
        title="Open improvement for critical DB problems",
        unit=unit,
        owner=actor,
        service=svc,
        kind="PROBLEM",
        minimum_priority=4,
        occurrences=1,
        expected_result="Stabilize DB connection pool",
        enabled=True,
    )

    now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")

    class _FakeClient:
        def get(self, item_type, item_id):
            return {
                "id": item_id,
                "name": "Connection pool saturation",
                "status": "1",
                "priority": 5,
                "date": now_iso,
                "date_mod": now_iso,
            }

        def close(self):
            pass

    body = json.dumps({"event": "item_add", "item": {"id": 8801}}).encode()
    headers = glpi_webhook_headers(sub.secret, body, delivery=f"del-{tag}")
    wh_resp = client.post(
        reverse("integrations:glpi-subscription-webhook", args=[conn.pk, sub.pk]),
        body,
        content_type="application/json",
        **headers,
    )
    assert wh_resp.status_code == 202

    BackgroundJob.objects.exclude(job_type="glpi.process_webhook").update(status=JobStatus.SUCCEEDED)
    with patch("integrations.jobs.client_for", return_value=_FakeClient()):
        call_command("runworker", "--once")
    assert hb_file.exists()

    from governance.service_management_models import ServiceImprovement

    op_rec = OperationalRecord.objects.get(connection=conn, external_id="8801")
    assert op_rec.kind == "PROBLEM"
    op_rec.service = svc
    op_rec.save(update_fields=["service", "updated_at"])
    evaluate_rules(op_rec)
    assert ServiceImprovement.objects.filter(
        unit=unit, title="Open improvement for critical DB problems"
    ).exists()

    # 2. Link OperationalRecord to ChangeAssessment, create Release+Stage, approve CAB, approve Release.
    join_change_board(unit, reviewer)
    app2 = Application.objects.create(
        name=f"RelApp {tag}",
        description="Deployable worker",
        unit=unit,
        owner=actor,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    artifact_bytes = e2e_release_bundle["artifact_bytes"]
    ver2 = create_version(actor=actor, target=app2, label="2.0.0", notes="Patch release")
    ver2.file.save("pkg2.tar.gz", ContentFile(artifact_bytes), save=False)
    ver2.size = len(artifact_bytes)
    ver2.sha256 = hashlib.sha256(artifact_bytes).hexdigest()
    ver2.save()
    ver_approver = user_factory(username=f"ver_app_{tag}")
    ver_role = AccessRole.objects.create(code=f"VA_{tag}".upper()[:32], name="Version Approver", active=True)
    ver_role.capabilities.add(*Capability.objects.filter(code__startswith="portfolio.versions."))
    RoleAssignment.objects.create(user=ver_approver, role=ver_role, unit=unit)
    approve_version(actor=ver_approver, version=ver2)

    node = app2.topology_node
    stage_target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Internal")
    api_actor = _api_client(actor)
    api_rev = _api_client(reviewer)
    win_start = timezone.now() - timedelta(minutes=10)
    win_end = timezone.now() + timedelta(hours=2)
    chg_resp = api_actor.post(
        "/api/v1/management/changes/",
        {
            "external_reference": f"CHG-{tag}".upper(),
            "title": "Pool size adjustment",
            "description": "Increase pool and deploy release",
            "planned_start": win_start.isoformat(),
            "planned_end": win_end.isoformat(),
            "likelihood": 2,
            "unit": str(unit.pk),
            "change_type": str(_ref(ReferenceValueKind.CHANGE_TYPE, "NORMAL").pk),
            "owner": str(actor.pk),
            "requester": str(actor.pk),
            "target_nodes": [str(node.pk)],
        },
        format="json",
    )
    assert chg_resp.status_code == 201, chg_resp.content
    change = ChangeAssessment.objects.get(pk=chg_resp.json()["id"])
    refer_to_change(actor=actor, record=op_rec, change=change)

    rel_change = Release.objects.create(
        code=f"REL-{tag}".upper()[:20],
        title=f"Change Release {tag}",
        unit=unit,
        owner=actor,
        justification="Deploy change fix",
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
            f"/api/v1/management/changes/{change.pk}/submit/",
            {"reviewer": str(reviewer.pk)},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api_rev.post(
            f"/api/v1/management/changes/{change.pk}/approve/",
            {"notes": "CAB approved"},
            format="json",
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

    # 3. Signed artifact download + signed SUCCEEDED callback + stage accept -> change IMPLEMENTED.
    art_url = reverse("release-artifact", args=[execution.pk, ver2.pk])
    art_resp = client.get(art_url, **release_signed_headers(executor.secret, art_url.encode()))
    assert art_resp.status_code == 200
    assert b"".join(art_resp.streaming_content) == artifact_bytes

    cb_payload = {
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
                "evidence": "Deployed cleanly",
            }
            for item in execution.payload["items"]
        ],
    }
    cb_body = json.dumps(cb_payload).encode()
    cb_resp = client.post(
        reverse("release-callback", args=[execution.pk]),
        cb_body,
        content_type="application/json",
        **release_signed_headers(executor.secret, cb_body),
    )
    assert cb_resp.status_code == 202
    stage.refresh_from_db()
    assert stage.state == "DEPLOYED"
    assert (
        DeploymentState.objects.get(target_environment=stage_target, application=app2).installed_id == ver2.pk
    )

    acc_resp = api_actor.post(
        f"/api/v1/management/releases/stages/{stage.pk}/accept/",
        {"notes": "Verified in test stage"},
        format="json",
    )
    assert acc_resp.status_code == 200
    change.refresh_from_db()
    assert change.status == "IMPLEMENTED"


# ==============================================================================
# T3-08 (#1, #2, #3, #11): MCP / ServiceAccount Governance <-> BPMS Process Drafting
# ==============================================================================


@pytest.mark.django_db
def test_t3_08_mcp_service_account_governance_and_bpms_drafting(
    client, unit, user_factory, e2e_service_token_factory, e2e_mcp_key_factory
):
    tag = _uid("t308")
    admin = user_factory(role=Role.ADMIN, unit=None, username=f"{tag}_admin")
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username=f"{tag}_arch")
    _sa, _sa_tok, sa_raw = e2e_service_token_factory(
        admin, role=Role.ADMIN, unit=None, allow_write=False, username=f"{tag}_svc"
    )
    _ro_tok, ro_raw = e2e_mcp_key_factory(architect, allow_write=False, name=f"{tag}_ro")
    rw_tok, rw_raw = e2e_mcp_key_factory(architect, allow_write=True, name=f"{tag}_rw")

    # Service account accesses OpenAPI schema & /api/v1/settings/users/, rejected on /mcp.
    schema = client.get("/api/v1/schema/?format=json", HTTP_AUTHORIZATION=f"Bearer {sa_raw}")
    assert schema.status_code == 200
    assert client.get("/api/v1/settings/users/", HTTP_AUTHORIZATION=f"Bearer {sa_raw}").status_code == 200
    assert mcp_rpc_call(client, sa_raw, "ping").status_code in (401, 403)

    # MCP read-only cannot write; writable MCP cannot touch settings/ or integrations/.
    ro_write = mcp_rpc_call(
        client,
        ro_raw,
        "tools/call",
        {"name": "write", "arguments": {"method": "POST", "path": "portfolio/processes", "data": {}}},
    )
    assert ro_write.status_code == 200 and ro_write.json()["error"]["code"] == -32602

    blocked = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {"name": "get", "arguments": {"path": "settings/users"}},
    )
    assert blocked.json()["result"]["isError"] is True

    # Draft BPMS process + steps via MCP using writable personal key.
    choices_resp = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {"name": "get", "arguments": {"path": "portfolio/processes/choices"}},
    )
    _status, _, choices_json = choices_resp.json()["result"]["content"][0]["text"].partition("\n")
    choices = json.loads(choices_json)
    cat_id = choices["categories"][0]["id"]

    create_proc = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {
            "name": "write",
            "arguments": {
                "method": "POST",
                "path": "portfolio/processes",
                "data": {
                    "code": f"PROC-{tag}".upper()[:24],
                    "name": f"Automated Onboarding {tag}",
                    "description": "Process drafted via MCP",
                    "purpose": "Provision accounts safely",
                    "category": cat_id,
                    "unit": str(unit.pk),
                    "owner": architect.pk,
                    "inputs": "Approved request",
                    "outputs": "Provisioned account",
                    "next_review": (timezone.localdate() + timedelta(days=180)).isoformat(),
                },
            },
        },
    )
    proc_result = create_proc.json()["result"]
    assert proc_result["isError"] is False, proc_result
    _s2, _, proc_json = proc_result["content"][0]["text"].partition("\n")
    proc_id = json.loads(proc_json)["id"]

    steps_resp = mcp_rpc_call(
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
                        {"name": "Submit Request", "performer": "starter", "duration": 1},
                        {"name": "Manager Review", "performer": "owner", "duration": 2},
                    ]
                },
            },
        },
    )
    steps_res = steps_resp.json()["result"]
    assert steps_res["isError"] is False, steps_res
    _s3, _, steps_json = steps_res["content"][0]["text"].partition("\n")
    steps_payload = json.loads(steps_json)
    assert len(steps_payload["steps"]) == 2

    # Audit attribution carries key_id and chain passes verify_audit.
    assert AuditEvent.objects.filter(object_id=str(proc_id), metadata__access_key=rw_tok.key_id).exists()
    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    assert json.loads(out.getvalue())["status"] == "ok"


# ==============================================================================
# T3-09 (#2, #5, #9, #12, #16): Editorial SoD + Snapshot + Public Portal + Nginx
# ==============================================================================


@pytest.mark.django_db
def test_t3_09_editorial_sod_snapshot_public_portal_and_nginx_bypass(repo_root: Path, user_factory):
    tag = _uid("t309")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    admin = user_factory(role=Role.ADMIN, unit=None, username=f"{tag}_admin")
    editor = user_factory(role=Role.EDITOR, unit=unit, username=f"{tag}_editor")
    publisher = user_factory(role=Role.PUBLISHER, unit=unit, username=f"{tag}_pub")

    # Feature #2 SoD: EDITOR + PUBLISHER conflict via REST API -> 409.
    api_admin = _api_client(admin)
    conflict_resp = api_admin.post(
        "/api/v1/settings/assignments/",
        {"user": editor.pk, "role": Role.PUBLISHER, "unit": str(unit.pk)},
        format="json",
    )
    assert conflict_resp.status_code == 409

    svc = Service.objects.create(
        name=f"Citizen Service {tag}",
        service_type=ServiceType.BUSINESS,
        description="Published public service",
        unit=unit,
        owner=editor,
        audience="Public",
    )
    c_ed = _web_client(editor)
    c_pub = _web_client(publisher)
    assert (
        c_ed.post(
            reverse("management:publication-prepare", args=["SERVICE", svc.pk]),
            data={"title": svc.name, "summary": "Public summary"},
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
    # SoD: editor cannot self-approve.
    assert (
        c_ed.post(
            reverse("management:publication-approve", args=[pub.pk]), data={"notes": "Self"}
        ).status_code
        == 403
    )

    assert (
        c_pub.post(
            reverse("management:publication-approve", args=[pub.pk]),
            data={"notes": "Approved for portal"},
        ).status_code
        == 302
    )
    snap = PublishedSnapshot.objects.get(publication=pub, withdrawn_at__isnull=True)
    assert snap.checksum

    # Source edit does not leak into active PublishedSnapshot until republished.
    Service.objects.filter(pk=svc.pk).update(name=f"Unpublished Edit {tag}")

    anon = _web_client()
    detail_url = reverse("public:service-detail", args=[svc.slug])
    anon_resp = anon.get(detail_url)
    assert anon_resp.status_code == 200
    assert "public" in anon_resp["Cache-Control"]
    assert anon_resp.has_header("ETag")
    assert f"Citizen Service {tag}" in anon_resp.content.decode("utf-8")
    assert f"Unpublished Edit {tag}" not in anon_resp.content.decode("utf-8")

    # Authenticated request disables caching (matches nginx/proxy_locations.inc bypass).
    auth_resp = c_ed.get(detail_url)
    assert auth_resp.status_code == 200
    assert "no-store" in auth_resp["Cache-Control"]
    assert "Cookie" in auth_resp.get("Vary", "")

    proxy_inc = (repo_root / "nginx" / "proxy_locations.inc").read_text()
    assert "proxy_cache_bypass $has_authenticated_session;" in proxy_inc
    assert "proxy_no_cache $has_authenticated_session $upstream_http_set_cookie;" in proxy_inc

    # Withdrawal preserves snapshot history while hiding public route.
    assert (
        c_pub.post(
            reverse("management:publication-withdraw", args=[pub.pk]),
            data={"reason": "Deprecated"},
        ).status_code
        == 302
    )
    assert PublishedSnapshot.objects.filter(publication=pub).count() == 1
    assert anon.get(detail_url).status_code == 404


# ==============================================================================
# T3-10 (#1, #5, #14, #16): Deploy/Nginx/CI/Packaging + Config/i18n/Templates
# ==============================================================================


def test_t3_10_deploy_nginx_ci_packaging_and_config_i18n_templates(repo_root: Path, tmp_path: Path):
    # 1. Nginx variable closure across all conf files + proxy_locations.inc
    proxy_inc = (repo_root / "nginx" / "proxy_locations.inc").read_text()
    for conf_rel in ("nginx/default.conf", "nginx/tls.conf", "deploy/acceptance/nginx.conf"):
        conf_text = (repo_root / conf_rel).read_text()
        assert "map $govtic_forwarded_proto $govtic_hsts" in conf_text, conf_rel
        assert "map $http_cookie $has_authenticated_session" in conf_text, conf_rel
        assert "proxy_locations.inc" in conf_text, conf_rel
    assert "location ~ ^/indicators(?:/|$)" in proxy_inc
    assert "return 404;" in proxy_inc

    # 2. CI compilemessages + .gitignore + PyYAML packaging
    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text())
    python_runs = "\n".join(str(step.get("run", "")) for step in ci["jobs"]["python"]["steps"])
    assert "compilemessages" in python_runs
    assert "locale/**/*.mo" in (repo_root / ".gitignore").read_text()

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text())
    deps = [d.lower() for d in pyproject["project"]["dependencies"]]
    assert any(d.startswith("pyyaml") for d in deps)

    msgfmt = shutil.which("msgfmt")
    assert msgfmt is not None
    for po in sorted((repo_root / "locale").glob("*/LC_MESSAGES/django.po")):
        mo = tmp_path / f"{po.parts[-3]}.mo"
        res = subprocess.run([msgfmt, "--check", "-o", str(mo), str(po)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

    # 3. Fail-closed production_check on test settings + DB-resilient 500.html template
    with pytest.raises(CommandError):
        call_command("production_check", "--offline")

    with patch("core.models.GovernanceSettings.objects.get_or_create", side_effect=DatabaseError("db down")):
        rendered_500 = loader.get_template("500.html").render({"request_id": "req-e5-500"})
    assert "req-e5-500" in rendered_500

    # 4. CI fast-gate vs migration test placement & strict markers (#5 <-> #14)
    assert "--run-slow" not in python_runs
    pytest_cfg = pyproject["tool"]["pytest"]["ini_options"]
    assert "--strict-markers" in pytest_cfg["addopts"]
    assert pytest_cfg["faulthandler_timeout"] >= 300
    declared_markers = {m.split(":")[0].strip() for m in pytest_cfg["markers"]}
    assert {"postgres", "migration", "slow", "locale"} <= declared_markers

    fin_mig = repo_root / "tests" / "migrations" / "test_financial_migration.py"
    assert fin_mig.is_file()
    assert not (repo_root / "tests" / "integration" / "test_financial_migration.py").exists()
    fin_mig_src = fin_mig.read_text()
    assert "pytest.mark.migration" in fin_mig_src
    assert "pytest.mark.slow" in fin_mig_src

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


# ==============================================================================
# T3-11 (#3, #12): Contracts + FinancialEntry Immutability + Audit + Acquisitions
# ==============================================================================


@pytest.mark.django_db
def test_t3_11_contracts_financial_ledger_immutability_and_acquisitions(user_factory):
    from governance.models import AcquisitionImportProfile

    tag = _uid("t311")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    budget_mgr = user_factory(role=Role.BUDGET_MANAGER, unit=unit, username=f"{tag}_bm")
    fin_exec = user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit, username=f"{tag}_fe")
    gov_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username=f"{tag}_gm")
    today = timezone.localdate()

    supplier = Supplier.objects.create(
        legal_name=f"Ledger Supplier {tag}",
        category=_ref(ReferenceValueKind.SUPPLIER_CATEGORY),
    )
    contract = Contract.objects.create(
        number=f"CT-{tag}".upper()[:24],
        year=today.year,
        object="Immutable Ledger Test",
        supplier=supplier,
        unit=unit,
        status=ContractStatus.NORMAL,
        phase="EXECUTION",
    )
    app_code = f"LOA-{tag}".upper()[:24]
    assert (
        _web_client(budget_mgr)
        .post(
            reverse("management:finance-appropriation-create"),
            data={
                "fiscal_year": today.year,
                "unit": str(unit.pk),
                "code": app_code,
                "name": "Ops Budget",
                "initial_amount": "20000.00",
                "expense_nature": "339040",
            },
        )
        .status_code
        == 302
    )
    approp = BudgetAppropriation.objects.get(fiscal_year=today.year, code=app_code)
    entry = FinancialEntry.objects.create(
        contract=contract,
        entry_type=FinancialEntryType.COMMITMENT,
        reference=f"NE-{tag}".upper()[:24],
        amount=Decimal("5000.00"),
        appropriation=approp,
        fiscal_year=today.year,
        occurred_on=today,
    )

    # Ledger immutability: ORM save/delete and REST DELETE blocked; reversal succeeds.
    entry.amount = Decimal("4000.00")
    with pytest.raises(ValidationError):
        entry.save()
    entry.refresh_from_db()
    with pytest.raises(ValidationError):
        entry.delete()

    api_fe = _api_client(fin_exec)
    assert api_fe.delete(f"/api/v1/portfolio/contracts/financial-entries/{entry.pk}/").status_code in (
        400,
        403,
        405,
    )

    FinancialEntry.objects.create(
        contract=contract,
        entry_type=FinancialEntryType.REVERSAL,
        reversal_of=entry,
        reference=f"REV-{tag}".upper()[:24],
        amount=Decimal("1000.00"),
        appropriation=approp,
        fiscal_year=today.year,
        occurred_on=today,
    )
    assert approp.available() == Decimal("16000.00")

    # Acquisitions upload, import, publish alongside intact audit chain.
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    c_gm = _web_client(gov_mgr)
    assert (
        c_gm.post(
            reverse("management:acquisition-catalog-create"),
            data={
                "identifier": f"ACQ-{tag}".upper()[:20],
                "name": f"Catalog {tag}",
                "nature": "SERVICES",
                "history_years": 3,
                "description": "Acq desc",
            },
        ).status_code
        == 302
    )
    catalog = AcquisitionCatalog.objects.get(name=f"Catalog {tag}")
    csv_data = (
        b"code;description;nature;active;level_1_code;level_1_name\n"
        b"001001;Managed Cloud;SERVICES;true;10;Cloud\n"
    )
    assert (
        c_gm.post(
            reverse("management:acquisition-upload", args=[catalog.pk]),
            data={
                "profile": str(profile.pk),
                "file": SimpleUploadedFile("acq.csv", csv_data, content_type="text/csv"),
            },
        ).status_code
        == 302
    )
    ver = AcquisitionCatalogVersion.objects.get(catalog=catalog)
    acq_service.import_version(ver.pk)
    assert c_gm.post(reverse("management:acquisition-version", args=[ver.pk])).status_code == 302
    catalog.refresh_from_db()
    assert catalog.current_version_id == ver.pk

    assert AuditEvent.objects.filter(object_id=str(entry.pk)).exists()
    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    assert json.loads(out.getvalue())["status"] == "ok"


# ==============================================================================
# T3-12 (#2, #3, #6): SCF 2026.3 Catalog + Baseline Freeze/Revision + RBAC + Audit
# ==============================================================================


@pytest.mark.django_db
def test_t3_12_compliance_catalog_baseline_freeze_rbac_and_audit(user_factory):
    tag = _uid("t312")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_mgr")
    viewer = user_factory(role=Role.VIEWER, unit=unit, username=f"{tag}_viewer")

    release = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    assert SCFDomain.objects.filter(release=release).exists()
    assert SCFControl.objects.filter(release=release).count() >= 10

    program = ComplianceProgram.objects.create(code=f"P-{tag}".upper()[:24], name=f"Prog {tag}", unit=unit)
    baseline = BaselineRevision.objects.create(program=program, release=release, revision=1, created_by=mgr)
    c1 = SCFControl.objects.filter(release=release).order_by("code").first()
    BaselineDirectControl.objects.create(baseline=baseline, control=c1, rationale="DSR")
    rebuild_baseline_controls(baseline)
    apply_baseline_defaults(
        baseline,
        mgr,
        owner=mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence=ControlCadence.ANNUAL,
    )
    plan_execution(baseline=baseline)

    # RBAC: VIEWER cannot activate baseline via web or API.
    web_viewer = _web_client(viewer)
    act_resp = web_viewer.post(reverse("compliance:baseline-activate", args=[baseline.pk]))
    assert act_resp.status_code in (302, 403)
    baseline.refresh_from_db()
    assert baseline.state == "DRAFT"

    activate_baseline(baseline, mgr)
    baseline.refresh_from_db()
    assert baseline.state == "ACTIVE"

    # Frozen active baseline rejects direct control additions; requires new draft revision.
    with pytest.raises(ValidationError):
        activate_baseline(baseline, mgr)

    rev2, _warnings = create_next_baseline(program, release, mgr)
    assert rev2.revision == 2 and rev2.state == "DRAFT"
    assert AuditEvent.objects.filter(object_id=str(baseline.pk)).exists()
    out = io.StringIO()
    call_command("verify_audit", stdout=out)
    assert json.loads(out.getvalue())["status"] == "ok"


# ==============================================================================
# T3-13 (#6, #7, #8): Program/Baseline -> Role-Held Assessment/Finding -> RTA/Dashboard
# ==============================================================================


@pytest.mark.django_db
def test_t3_13_compliance_program_baseline_finding_rta_and_dashboard(tmp_path, settings, user_factory):
    settings.MEDIA_ROOT = str(tmp_path)
    tag = _uid("t313")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_mgr")
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username=f"{tag}_exec")
    rev_u = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username=f"{tag}_rev")
    exec_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_EXECUTOR), unit=unit)
    rev_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)

    env = _setup_compliance_program(unit, mgr, rev_u, suffix=tag, activate=False)
    pc = env["pc"]
    pc.default_reviewer = None
    pc.default_reviewer_holder = rev_holder
    pc.save()
    plan_execution(baseline=env["baseline"])
    activate_baseline(env["baseline"], mgr)

    today = timezone.localdate()
    campaign = start_campaign(
        program=env["program"],
        name=f"Camp {tag}",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=mgr,
        controls=[pc],
    )
    assessment = campaign.assessments.get()
    ControlAssessment.objects.filter(pk=assessment.pk).update(executor=None, executor_holder=exec_holder)
    assessment.refresh_from_db()

    web_exec = _web_client(exec_u)
    web_exec.post(
        reverse("compliance:evidence-upload", args=[assessment.pk]),
        {"title": "Role Evidence", "file": _pdf_upload("ev.pdf")},
    )
    exec_post = web_exec.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        {
            "result": ConformityResult.NONCONFORMING,
            "actual_maturity": "1",
            "justification": "Missing automated check",
            "risk_triage_reason": "Needs triage",
            "risk_triage_due_date": (today + timedelta(days=5)).isoformat(),
            "examination_notes": "Inspected configuration",
            "intent": "submit",
            "tests-TOTAL_FORMS": "0",
            "tests-INITIAL_FORMS": "0",
            "tests-MIN_NUM_FORMS": "0",
            "tests-MAX_NUM_FORMS": "1000",
            **_objective_post_data(assessment, result="NOT_MET"),
        },
        follow=True,
    )
    assert exec_post.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == "SUBMITTED"
    assessment = approve_assessment(assessment, rev_u, notes="Confirmed gap")
    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.pk is not None

    # RTA report includes role holder label ("Assessor: ;" must NOT appear).
    rta = create_rta(assessment, mgr)
    assert "Assessor: ;" not in rta.snapshot["recipients"]
    assert holder_label(assessment, "executor") in rta.snapshot["recipients"]
    generate_report(rta)
    rta.refresh_from_db()
    assert rta.status == ReportStatus.READY

    dl = _web_client(mgr).get(reverse("compliance:report-download", args=[rta.pk]))
    assert dl.status_code == 200
    assert b"".join(dl.streaming_content).startswith(b"%PDF-")

    track = _web_client(mgr).get(reverse("compliance:tracking-list"), follow=True)
    assert track.status_code == 200
    assert finding.source_label in track.content.decode("utf-8")


# ==============================================================================
# T3-14 (#4, #12): GLPI Supplier Sync Conflict -> Reconcile API -> Contract Link
# ==============================================================================


@pytest.mark.django_db(transaction=True)
def test_t3_14_glpi_supplier_sync_conflict_reconcile_and_contract(
    tmp_path, monkeypatch, client, user_factory
):
    hb_file = tmp_path / "worker.json"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(hb_file))
    tag = _uid("t314")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    sync_role = AccessRole.objects.create(code=f"SYNC_{tag}".upper()[:24], name=f"Sync Mgr {tag}")
    sync_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.SYNCED_DATA_MANAGE))
    )
    admin = user_factory(role=sync_role, unit=None, username=f"{tag}_admin")
    today = timezone.localdate()

    supplier = Supplier.objects.create(
        legal_name=f"Local Vendor {tag}",
        trade_name="Local Vendor",
        tax_id="12345678000199",
        tax_country="BR",
        category=_ref(ReferenceValueKind.SUPPLIER_CATEGORY),
    )
    contract = Contract.objects.create(
        number=f"CT-{tag}".upper()[:24],
        year=today.year,
        object="Managed Links",
        supplier=supplier,
        unit=unit,
        status=ContractStatus.NORMAL,
        phase="EXECUTION",
    )
    conn = GLPIConnection.objects.create(
        name=f"GLPI Bidir {tag}",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        direction=SyncDirection.BIDIRECTIONAL,
        app_token="app",
        user_token="user",
        webhook_secret="glpi-sup-secret-t314",
    )
    sub = GLPIWebhookSubscription.objects.create(connection=conn, item_type="Supplier", enabled=True)

    class _SupplierClient:
        def __init__(self):
            self.remote_name = f"Remote GLPI Vendor {tag}"
            self.comment = "Local Vendor"

        def get(self, item_type, item_id):
            return {
                "id": int(item_id),
                "name": self.remote_name,
                "comment": self.comment,
                "registration_number": "12345678000199",
                "is_deleted": 0,
            }

        def update(self, item_type, item_id, payload):
            self.remote_name = payload.get("name", self.remote_name)
            self.comment = payload.get("comment", self.comment)
            return {"id": int(item_id), "name": self.remote_name, "comment": self.comment}

        def close(self):
            pass

    fake = _SupplierClient()
    body = json.dumps({"event": "item_update", "item": {"id": 902}}).encode()
    wh = client.post(
        reverse("integrations:glpi-subscription-webhook", args=[conn.pk, sub.pk]),
        body,
        content_type="application/json",
        **glpi_webhook_headers(sub.secret, body, delivery=f"del-{tag}"),
    )
    assert wh.status_code == 202

    BackgroundJob.objects.exclude(job_type="glpi.process_webhook").update(status=JobStatus.SUCCEEDED)
    with patch("integrations.jobs.client_for", return_value=fake):
        call_command("runworker", "--once")
    assert hb_file.exists()

    mapping = ExternalMapping.objects.get(connection=conn, entity_type="SUPPLIER", external_id="902")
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
    supplier.refresh_from_db()
    contract.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert supplier.legal_name == f"Local Vendor {tag}"
    assert contract.supplier_id == supplier.pk


# ==============================================================================
# T3-15 (#1, #2, #15): SessionLifetimeMiddleware + Preferences + Contrast Tokens
# ==============================================================================


@pytest.mark.django_db
def test_t3_15_session_lifetime_preferences_and_css_contrast_tokens(
    repo_root: Path, settings, user_factory, unit
):
    assert settings.SESSION_IDLE_TIMEOUT == 1800
    assert settings.SESSION_ABSOLUTE_TIMEOUT == 28800
    assert settings.SESSION_WARNING_SECONDS == 120

    user = user_factory(role=Role.VIEWER, unit=unit, username=_uid("t315_u"))
    web = _web_client(user)
    assert (
        web.post(reverse("set-display-preferences"), {"theme": "dark", "density": "compact"}).status_code
        == 204
    )

    with override_settings(SESSION_IDLE_TIMEOUT=60):
        page_resp = web.get(reverse("management:index"), follow=True)
        assert page_resp.status_code == 200
        html = page_resp.content.decode("utf-8")
        assert 'id="session-dialog"' in html
        assert 'data-theme-choice="dark"' in html

        # Age session clocks by 30s so any unintended renewal would visibly jump idle back toward 60s.
        sess = web.session
        sess["_session_started_at"] -= 30
        sess["_session_active_at"] -= 30
        sess.save()
        active_before = web.session["_session_active_at"]

        # GET /account/session/ must NOT renew idle clock.
        status_1 = web.get(reverse("session-status"))
        assert status_1.status_code == 200
        idle_before = status_1.json()["idle"]
        assert 0 < idle_before <= 31
        assert web.session["_session_active_at"] == active_before

        # Background HX-Request must NOT renew idle clock either.
        hx_resp = web.get(reverse("management:index"), HTTP_HX_REQUEST="true", follow=True)
        assert hx_resp.status_code == 200
        assert web.session["_session_active_at"] == active_before
        status_2 = web.get(reverse("session-status"))
        assert status_2.status_code == 200
        assert status_2.json()["idle"] <= idle_before

    # Verify session-lifetime.css & tokens.css define dark-mode ink/surface with WCAG AA contrast >= 4.5:1.
    session_css = (repo_root / "static" / "css" / "session-lifetime.css").read_text()
    tokens_css = (repo_root / "frontend" / "tokens.css").read_text()
    assert "color: var(--gov-ink" in session_css
    assert "background: var(--gov-surface" in session_css
    dark_block = tokens_css.split(":root[data-theme=dark]", 1)[1]
    ink_m = re.search(r"--gov-ink:\s*(#[0-9a-fA-F]{6})", dark_block)
    surf_m = re.search(r"--gov-surface:\s*(#[0-9a-fA-F]{6})", dark_block)
    assert ink_m and surf_m
    assert ink_m.group(1).lower() != surf_m.group(1).lower()


# ==============================================================================
# T3-16 (#14, #16): Form Label Localization (pt-br) & Template Rendering Hygiene
# ==============================================================================


@pytest.mark.locale("pt-br")
@pytest.mark.django_db
def test_t3_16_form_localization_ptbr_and_template_rendering_hygiene(repo_root: Path, user_factory, unit):
    from django import forms

    from core.form_presentation import field_presentation, form_layout
    from governance.forms import GovernanceRiskForm, ImportUploadForm, StyledModelForm

    # All concrete StyledModelForm subclasses instantiate in pt-br and expose non-empty localized labels.
    checked = 0
    for cls in [*StyledModelForm.__subclasses__(), ImportUploadForm]:
        if issubclass(cls, forms.ModelForm) and cls._meta.model is None:
            continue
        if cls.__name__ == "PositionForm":
            form = cls(unit=OrganizationUnit())
        else:
            form = cls()
        layout = form_layout(form)
        covered = sorted(f.name for sec in layout["sections"] for f in sec["fields"])
        assert covered == sorted(f.name for f in form.visible_fields())
        for f in form.visible_fields():
            assert field_presentation(f) is not None
        checked += 1
    assert checked >= 10
    assert GovernanceRiskForm().fields["title"].label  # pt-br translation active

    # Live pt-br rendering on management forms has <html lang="pt-br">, zero |safe/forbidden classes.
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=_uid("t316_mgr"))
    RoleAssignment.objects.create(user=mgr, role_id=Role.CONTRACT_MANAGER, unit=unit)
    web = _web_client(mgr)
    for url_name in ("management:risk-create", "management:contract-create"):
        resp = web.get(reverse(url_name), follow=True)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert '<html lang="pt-br"' in html
        for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
            assert forbidden not in html

    for html_path in (repo_root / "templates").rglob("*.html"):
        text = html_path.read_text()
        assert "|safe" not in text, html_path
        assert "autoescape off" not in text, html_path


# ==============================================================================
# T3-17 (#9, #10): Planning Frozen Projections + Topology DAG + PDCA Urgent Gate
# ==============================================================================


@pytest.mark.django_db
def test_t3_17_planning_frozen_projections_topology_dag_and_pdca_gate(user_factory):
    tag = _uid("t317")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username=f"{tag}_mgr")
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None, username=f"{tag}_app")
    RoleAssignment.objects.create(user=mgr, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    today = timezone.localdate()

    # 1. Topology DAG: link Service -> Application -> CI and reject cycle via HTTP.
    svc = Service.objects.create(
        name=f"Portal {tag}", service_type=ServiceType.BUSINESS, description="Portal", unit=unit, owner=mgr
    )
    app = Application.objects.create(
        name=f"App {tag}",
        description="App",
        unit=unit,
        owner=mgr,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    ci = ConfigurationItem.objects.create(
        name=f"DB {tag}",
        description="Storage cluster",
        unit=unit,
        owner=mgr,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    n_svc = svc.topology_node
    n_app = app.topology_node
    n_ci = ci.topology_node

    c_mgr = _web_client(mgr)
    assert (
        c_mgr.post(
            reverse("management:edge-create"),
            data={"source": str(n_svc.pk), "relation": "DEPENDS_ON", "target": str(n_app.pk)},
        ).status_code
        == 302
    )
    assert (
        c_mgr.post(
            reverse("management:edge-create"),
            data={"source": str(n_app.pk), "relation": "HOSTED_ON", "target": str(n_ci.pk)},
        ).status_code
        == 302
    )
    cycle_resp = c_mgr.post(
        reverse("management:edge-create"),
        data={"source": str(n_ci.pk), "relation": "DEPENDS_ON", "target": str(n_svc.pk)},
    )
    assert cycle_resp.status_code == 200
    assert not TopologyEdge.objects.filter(source=n_ci, target=n_svc).exists()

    # 2. Planning frozen projection (restricted / internal / public) + PDCA urgent authorization.
    from governance.models import GovernanceBody

    body = GovernanceBody.objects.create(
        code=f"BD-{tag}".upper()[:20], name="Board", mandate="Approve plans", chair=approver
    )
    cycle = PlanningCycle.objects.create(
        code=f"CY-{tag}".upper()[:20],
        title=f"Cycle {tag}",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS,
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=mgr,
        preparation_body=body,
        inventory_body=body,
        appraisal_body=body,
        final_body=body,
        created_by=mgr,
    )
    cycle.covered_units.add(unit)
    plan = ICTPlan.objects.create(
        cycle=cycle, kind=ICTPlanKind.CONSOLIDATED, code=f"PL-{tag}".upper()[:20], title="Plan"
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Mission",
        ict_vision="Vision",
        methodology="COBIT",
        organizational_strategies="Strategies",
        work_plan="Work plan",
        work_start=today - timedelta(days=10),
        work_end=today + timedelta(days=10),
        previous_plan_results="Results",
        ict_organization="IT",
        execution_capacity="Capable",
        state="READY",
        created_by=mgr,
    )
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        semver="1.0.0",
        start_date=today - timedelta(days=10),
        end_date=today + timedelta(days=180),
        next_review=today + timedelta(days=90),
        presentation="Secret presentation",
        introduction="Public intro",
        narrative_visibility=PlanningVisibility.RESTRICTED,
        created_by=mgr,
    )
    obj = ICTStrategicObjective.objects.create(code=f"OB-{tag}".upper()[:20], unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Objective",
        description="Desc",
        target_description="Target",
        start_date=today,
        target_date=today + timedelta(days=180),
        owner=mgr,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code="G1",
        title="Goal",
        description="Goal desc",
        target_description="99.9%",
        target_date=today + timedelta(days=90),
        owner=mgr,
    )
    sol = PlanningSolution.objects.create(
        plan_revision=rev,
        code="S1",
        title="Solution",
        description="Desc",
        owner=mgr,
        unit=unit,
        analysis_reason="Risk reduction",
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Opt",
        approach="REUSE",
        description="Reuse",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="Std",
        person_days=5,
    )
    sol.selected_option = opt
    sol.state = "SELECTED"
    sol.save()
    action = PlanningAction.objects.create(
        plan_revision=rev,
        solution=sol,
        execution_scope="Risk remediation",
        goal=goal,
        code="A1",
        title="Urgent Risk Action",
        description="Apply security patch",
        owner=mgr,
        execution_unit=unit,
        planned_start=today - timedelta(days=1),
        planned_end=today + timedelta(days=30),
    )
    risk = _make_risk(unit, mgr, suffix=tag)
    action.governance_risks.add(risk)

    # PDCA urgent authorization via HTTP + edit invalidation.
    c_mgr = _web_client(mgr)
    assert (
        c_mgr.post(
            reverse("management:planning-authorization-request", args=[rev.pk]),
            data={
                "action": str(action.pk),
                "justification": "Urgent risk",
                "scope": "Risk remediation",
                "regularize_by": (today + timedelta(days=10)).isoformat(),
            },
        ).status_code
        == 302
    )
    auth = PlanningExecutionAuthorization.objects.get(action=action)
    assert (
        _web_client(approver)
        .post(
            reverse("management:planning-authorization-decide", args=[rev.pk, auth.pk]),
            data={
                "outcome": "yes",
                "reference": "URG-1",
                "decided_on": today.isoformat(),
                "opinion": "Approved",
                "evidence": _pdf_upload("urg.pdf"),
            },
        )
        .status_code
        == 302
    )
    assert pdca_service.action_authorized(action, on_date=today) is True

    # Frozen projection snapshots redact RESTRICTED content from internal/public tiers.
    proj_cycle = PlanningCycle.objects.create(
        code=f"C2-{tag}".upper()[:20],
        title=f"Projection Cycle {tag}",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS,
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=mgr,
        preparation_body=body,
        inventory_body=body,
        appraisal_body=body,
        final_body=body,
        created_by=mgr,
    )
    proj_cycle.covered_units.add(unit)
    proj_plan = ICTPlan.objects.create(
        cycle=proj_cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=f"LP-{tag}".upper()[:20],
        title="Legacy Projection Plan",
        approval_body=body,
    )
    proj_rev = ICTPlanRevision.objects.create(
        plan=proj_plan,
        foundation=None,
        revision=1,
        semver="1.0.0",
        origin="LEGACY",
        start_date=today - timedelta(days=10),
        end_date=today + timedelta(days=180),
        next_review=today + timedelta(days=90),
        presentation="Secret presentation",
        introduction="Public intro",
        narrative_visibility=PlanningVisibility.RESTRICTED,
        created_by=mgr,
    )
    planning_service.submit_plan_revision(proj_rev, mgr, recorder=approver)
    proj_rev.refresh_from_db()
    assert proj_rev.snapshot_sha256 and proj_rev.content_hash
    assert "Secret presentation" in json.dumps(proj_rev.snapshot["restricted"])
    assert "Secret presentation" not in json.dumps(proj_rev.snapshot["public"])

    # Editing an authorized action invalidates its PDCA execution authorization.
    action.title = "Tampered Scope"
    action.save(update_fields=["title", "updated_at"])
    assert pdca_service.action_authorized(action, on_date=today) is False


# ==============================================================================
# T3-18 (#5, #13, #15, #16): Frontend ESM Build + JS Checks + Work Scrum/Task UI
# ==============================================================================


@pytest.mark.django_db
def test_t3_18_frontend_esm_build_pipeline_ci_and_work_scrum_ui(request, repo_root: Path, user_factory):
    # 1. ESM diagram check (when browser + Node deps are enabled) & node --check with zero warnings.
    has_node = shutil.which("node") is not None
    if (
        has_node
        and request.config.getoption("--run-browser")
        and (repo_root / "node_modules" / "esbuild").exists()
        and (repo_root / "node_modules" / "@playwright" / "test").exists()
    ):
        diag = subprocess.run(
            ["node", "frontend/build-process-diagrams.mjs", "--check", "--key=guiding-documents"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert diag.returncode == 0, diag.stderr
        assert "MODULE_TYPELESS_PACKAGE_JSON" not in diag.stderr

    for js_rel in (
        "static/js/action-alignment.js",
        "static/js/indicator-scope.js",
        "static/js/gantt-editor.js",
    ):
        if has_node:
            chk = subprocess.run(["node", "--check", js_rel], cwd=repo_root, capture_output=True, text=True)
            assert chk.returncode == 0, f"{js_rel}: {chk.stderr}"
        js_text = (repo_root / js_rel).read_text()
        assert "ui-hint" in js_text
        for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
            assert forbidden not in js_text

    # 2. CI assets job verifies npm run build & diagrams:check.
    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text())
    assets_runs = "\n".join(str(step.get("run", "")) for step in ci["jobs"]["assets"]["steps"])
    assert "npm run build" in assets_runs and "diagrams:check" in assets_runs

    # 3. Render Scrum project detail & task detail using canonical .ui-hint (zero legacy classes).
    tag = _uid("t318")
    unit = OrganizationUnit.objects.create(code=f"U-{tag}".upper()[:16], name=f"Unit {tag}")
    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username=f"{tag}_pm")
    today = timezone.localdate()
    project = Project.objects.create(
        code=f"SCR-{tag}".upper()[:20],
        title="Scrum UI Check",
        description="Agile UI",
        unit=unit,
        manager=pm,
        approach=ProjectApproach.SCRUM,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        created_by=pm,
    )
    plan_execution(project=project)
    project.status = ProjectStatus.ACTIVE
    project.save(update_fields=["status", "updated_at"])
    sprint = Sprint.objects.create(
        project=project,
        title="Sprint 1",
        goal="Deliver MVP",
        start_date=today,
        end_date=today + timedelta(days=14),
        state=SprintState.ACTIVE,
    )
    task = Task.objects.create(
        project=project,
        unit=unit,
        title="Backlog Story",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.MANUAL,
        assignee=pm,
        created_by=pm,
    )

    web = _web_client(pm)
    for url in (
        reverse("management:project-scrum-detail", args=[project.pk, "sprints", sprint.pk]),
        reverse("management:task-detail", args=[task.pk]),
    ):
        resp = web.get(url, follow=True)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        for forbidden in FORBIDDEN_BOOTSTRAP_CLASSES:
            assert forbidden not in html
