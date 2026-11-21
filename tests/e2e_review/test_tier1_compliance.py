from __future__ import annotations

import csv
import html
import io
import time
import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
from rest_framework.test import APIClient

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineDirectControl,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlException,
    ControlTest,
    DiligenceArtifactDirection,
    EvidenceArtifact,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingActionStatus,
    FindingConfirmation,
    FindingDisposition,
    FindingResponse,
    FindingResponseStatus,
    FindingRetest,
    FindingSeverity,
    ProgramStatus,
    ReportFormat,
    ReportStatus,
    RequirementClass,
    ResponsibilityKind,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.services.confirmation import confirm_correction
from compliance.services.evidence import reusable_evidence, reuse_evidence
from compliance.services.findings import (
    create_finding_action,
    finding_verifications,
    transition_finding_action,
)
from compliance.services.followup import (
    finding_followup,
    pending_followup_q,
    reconcile_verification_tasks,
    with_followup,
)
from compliance.services.journey import control_readiness, finding_guidance
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.programs import (
    activate_baseline,
    apply_baseline_defaults,
    baseline_readiness,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.reports import generate_report
from compliance.services.workflow import approve_assessment, start_campaign
from core.holders import holder_for, holder_label
from core.models import AccessRole, AuditEvent, OrganizationUnit, Role, RoleAssignment
from governance.models import (
    GovernanceBody,
    GovernanceRisk,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    PlanningAction,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningManagementCommitment,
    PlanningMode,
    PlanningOperationalObjective,
    PlanningScope,
    PlanningSolution,
    PlanningSolutionOption,
    PlanningTacticalObjective,
    PlanningTemplate,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
)
from governance.services import pdca
from work.models import Task, TaskStatus

# ---------------------------------------------------------------------------
# Self-contained local factories & helpers (opaque-box isolation)
# ---------------------------------------------------------------------------


def _uid(prefix: str = "id") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _make_unit(code: str | None = None, name: str = "Unit", *, parent=None) -> OrganizationUnit:
    return OrganizationUnit.objects.create(
        code=code or _uid("U").upper(),
        name=name,
        parent=parent,
    )


def _make_user(
    username: str | None = None,
    *,
    role: str | None = None,
    unit: OrganizationUnit | None = None,
    roles: list[tuple[str, OrganizationUnit | None]] | None = None,
):
    user = get_user_model().objects.create_user(
        username=username or _uid("user"),
        password="test-password-123",
        first_name="Test",
        last_name="User",
    )
    if role is not None:
        RoleAssignment.objects.create(user=user, role=role, unit=unit)
    for extra_role, extra_unit in roles or []:
        RoleAssignment.objects.create(user=user, role=extra_role, unit=extra_unit)
    return user


def _web(user) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _api(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _builtin_release() -> SCFCatalogRelease:
    return SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")


def _pdf_bytes(title: str = "Evidence") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": title})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _pdf_upload(name: str = "evidence.pdf", title: str = "Evidence") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _pdf_bytes(title), content_type="application/pdf")


def _txt_upload(name: str = "evidence.txt", body: str = "Valid compliance evidence.\n") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, body.encode("utf-8"), content_type="text/plain")


def _authorize_baseline_planning(baseline: BaselineRevision) -> None:
    """Create an approved ICTPlanRevision with a PlanningManagementCommitment for baseline."""
    if PlanningManagementCommitment.objects.filter(baseline=baseline).exists():
        return
    today = timezone.localdate()
    start = today - timedelta(days=90)
    end = today + timedelta(days=730)
    PlanningTemplate.objects.get_or_create(
        code="STANDARD",
        defaults={"name": "Standard IT planning", "is_default": True},
    )
    planner = _make_user(_uid("planner"), role=Role.GOVERNANCE_MANAGER)
    chair = _make_user(_uid("chair"), role=Role.GOVERNANCE_MANAGER)
    body = GovernanceBody.objects.create(
        code=_uid("BODY").upper(),
        name="Planning Board",
        mandate="Authorize IT planning",
        chair=chair,
    )
    unit = baseline.program.unit
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC").upper(),
        title="Planning Cycle",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS if unit else PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=planner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=planner,
    )
    if unit:
        cycle.covered_units.add(unit)
    plan = ICTPlan.objects.create(
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=_uid("PLAN").upper(),
        title="Consolidated Plan",
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Mission",
        ict_vision="Vision",
        methodology="Methodology",
        organizational_strategies="Strategies",
        work_plan="Work plan",
        work_start=today - timedelta(days=30),
        work_end=today + timedelta(days=30),
        previous_plan_results="Results",
        ict_organization="IT Org",
        execution_capacity="Capacity",
        created_by=planner,
    )
    revision = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=start,
        end_date=end,
        next_review=today + timedelta(days=90),
        presentation="Presentation",
        introduction="Introduction",
        created_by=planner,
    )
    objective = ICTStrategicObjective.objects.create(
        code=_uid("OBJ").upper(),
        unit=unit,
        status="ACTIVE",
        progress_percent=0,
    )
    strategic = ICTStrategicObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=revision,
        title="Strategic Objective",
        description="Strategic Description",
        target_description="Target",
        start_date=today,
        target_date=today + timedelta(days=365),
        owner=planner,
    )
    tactical = PlanningTacticalObjective.objects.create(
        plan_revision=revision,
        strategic_objective=strategic,
        code="TAC1",
        title="Tactical",
        description="Tactical description",
        owner=planner,
    )
    operational = PlanningOperationalObjective.objects.create(
        plan_revision=revision,
        tactical_objective=tactical,
        code="OP1",
        title="Operational",
        description="Operational description",
        owner=planner,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=revision,
        operational_objective=operational,
        code="GOAL1",
        title="Goal",
        description="Goal description",
        target_description="Verified",
        target_date=end,
        owner=planner,
    )
    sol_unit = unit or _make_unit(name="Planning Sol Unit")
    solution = PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL1",
        title="Solution",
        description="Solution description",
        owner=planner,
        unit=sol_unit,
        analysis_reason="Compliance baseline execution",
    )
    solution.goals.add(goal)
    option = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Option A",
        approach="REUSE",
        description="Reuse existing capability",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="Standard",
        person_days=5,
    )
    solution.selected_option = option
    solution.state = "SELECTED"
    solution.save()
    action = PlanningAction.objects.create(
        solution=solution,
        execution_scope="Compliance baseline execution",
        plan_revision=revision,
        operational_objective=operational,
        goal=goal,
        code="ACT1",
        title="Execute compliance baseline",
        description="Execute and review controls",
        owner=planner,
        planned_start=start,
        planned_end=end,
    )
    PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="Full baseline scope",
        expected_result="Controls assessed",
        verification_method="Evidence review",
        resources="Allocated team",
    )
    payload = {"management": pdca.management_payload(revision)}
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=revision)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_by=planner,
        approved_at=timezone.now(),
        snapshot={
            "restricted": payload,
            "internal": payload,
            "public": {"management": {"annexes": [], "commitments": []}},
        },
    )


def _make_risk(unit: OrganizationUnit, owner) -> GovernanceRisk:
    today = timezone.localdate()
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="COMPLIANCE",
        defaults={"label": "Compliance"},
    )
    return GovernanceRisk.objects.create(
        code=_uid("RSK").upper(),
        title="Operational Compliance Risk",
        description="Risk description",
        category=category,
        unit=unit,
        owner=owner,
        probability=4,
        impact=4,
        residual_probability=3,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Implement mitigating controls",
        due_date=today + timedelta(days=30),
        next_review=today + timedelta(days=90),
        status=RiskStatus.OPEN,
    )


def _setup_active_unit_program(
    *,
    unit: OrganizationUnit | None = None,
    owner=None,
    reviewer=None,
    executor=None,
    control: SCFControl | None = None,
    with_test: bool = True,
    cadence: str = "ANNUAL",
    execution_mode: str = ExecutionMode.LOCAL,
):
    """Create institutional parent + active unit program + active baseline with 1 control."""
    unit = unit or _make_unit(name="IT Governance")
    inst_mgr = _make_user(_uid("instmgr"), role=Role.GOVERNANCE_MANAGER)
    owner = owner or _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = reviewer or _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    release = _builtin_release()
    control = control or SCFControl.objects.get(release=release, code="GOV-01")

    inst_prog = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Institutional")
    inst_base = BaselineRevision.objects.create(
        program=inst_prog,
        release=release,
        revision=1,
        created_by=inst_mgr,
    )
    BaselineDirectControl.objects.create(baseline=inst_base, control=control, rationale="Core")
    rebuild_baseline_controls(inst_base)
    apply_baseline_defaults(
        inst_base,
        inst_mgr,
        owner=inst_mgr,
        target_maturity=3,
        execution_mode=execution_mode,
        cadence=cadence,
    )
    _authorize_baseline_planning(inst_base)
    activate_baseline(inst_base, inst_mgr)

    prog = ComplianceProgram.objects.create(
        code=_uid("PROG").upper(),
        name="Unit Program",
        unit=unit,
        parent=inst_prog,
    )
    base = BaselineRevision.objects.create(
        program=prog,
        release=release,
        parent_revision=inst_base,
        revision=1,
        created_by=owner,
    )
    rebuild_baseline_controls(base)
    pc = base.controls.get(control=control)
    pc.owner = owner
    pc.default_reviewer = reviewer
    pc.target_maturity = 3
    pc.cadence = cadence
    pc.execution_mode = execution_mode
    pc.save()

    test = None
    if with_test:
        test = ControlTest.objects.create(
            program_control=pc,
            name="Control Verification Test",
            objective="Verify control operation",
            procedure="Inspect policy and logs",
            expected_result="Control operates effectively",
            default_executor=executor,
            active=True,
        )
        rev = draft_revision(
            test,
            owner,
            name=test.name,
            objective=test.objective,
            procedure=test.procedure,
            expected_result=test.expected_result,
        )
        submit_revision(rev, owner, reviewer)
        review_revision(rev, reviewer, approve=True, notes="Approved procedure")
        test.refresh_from_db()

    _authorize_baseline_planning(base)
    activate_baseline(base, owner)
    prog.refresh_from_db()
    base.refresh_from_db()
    pc.refresh_from_db()
    return {
        "unit": unit,
        "inst_program": inst_prog,
        "inst_baseline": inst_base,
        "program": prog,
        "baseline": base,
        "pc": pc,
        "control": control,
        "owner": owner,
        "reviewer": reviewer,
        "test": test,
    }


def _objective_post_data(
    assessment: ControlAssessment, *, result: str = "MET", notes: str = "Verified"
) -> dict:
    """Build AssessmentObjectiveForm POST entries for all objectives in assessment.snapshot."""
    data: dict[str, str | list[str]] = {}
    for obj in assessment.snapshot.get("assessment_objectives", []):
        prefix = f"objective-{obj['code']}"
        data[f"{prefix}-result"] = result
        data[f"{prefix}-notes"] = notes
        data[f"{prefix}-sources"] = ["EXAMINE"]
    return data


def _test_formset_post_data(
    assessment: ControlAssessment, *, result: str = "PASS", notes: str = "Passed"
) -> dict:
    """Build TestExecutionFormSet POST entries (prefix='tests')."""
    runs = list(assessment.test_runs.order_by("pk"))
    data: dict[str, str] = {
        "tests-TOTAL_FORMS": str(len(runs)),
        "tests-INITIAL_FORMS": str(len(runs)),
        "tests-MIN_NUM_FORMS": "0",
        "tests-MAX_NUM_FORMS": "1000",
    }
    for idx, run in enumerate(runs):
        data[f"tests-{idx}-id"] = str(run.pk)
        data[f"tests-{idx}-result"] = result
        data[f"tests-{idx}-notes"] = notes
        data[f"tests-{idx}-skip_reason"] = ""
    return data


# ===========================================================================
# FEATURE #6: Compliance Catalog, Programs & Baselines (6 Happy-Path Tests)
# ===========================================================================


@pytest.mark.django_db
def test_f6_builtin_scf_2026_3_catalog_query_and_references():
    """Built-in SCF 2026.3 catalog querying & reference resolution via web and API."""
    user = _make_user(role=Role.COMPLIANCE_EXECUTOR)
    release = _builtin_release()
    assert release.controls.count() == 1591
    gov01 = SCFControl.objects.get(release=release, code="GOV-01")
    assert gov01.assessment_objectives.exists()
    assert gov01.evidence_requests.exists()

    web = _web(user)
    resp_list = web.get(reverse("compliance:catalog-list"), {"version": "2026.3"}, follow=True)
    assert resp_list.status_code == 200
    assert "2026.3" in resp_list.content.decode()

    resp_detail = web.get(
        reverse("compliance:catalog-detail", args=[release.pk]),
        {"q": "GOV-01"},
        follow=True,
    )
    assert resp_detail.status_code == 200
    assert "GOV-01" in resp_detail.content.decode()

    resp_ctrl = web.get(reverse("compliance:control-detail", args=[gov01.pk]), follow=True)
    assert resp_ctrl.status_code == 200
    body = resp_ctrl.content.decode()
    assert html.escape(gov01.title) in body
    assert gov01.assessment_objectives.first().code in body

    api = _api(user)
    api_cat = api.get("/api/v1/management/compliance/catalog/")
    assert api_cat.status_code == 200
    assert any(row["version"] == "2026.3" and row["is_builtin"] for row in api_cat.data["results"])

    api_ctrl = api.get(
        "/api/v1/management/compliance/controls/",
        {"release": str(release.pk), "q": "GOV-01"},
    )
    assert api_ctrl.status_code == 200
    match = next(row for row in api_ctrl.data["results"] if row["code"] == "GOV-01")
    assert len(match["assessment_objectives"]) >= 1
    assert len(match["erl_codes"]) >= 1
    assert "risk_codes" in match and "threat_codes" in match

    api_domains = api.get("/api/v1/management/compliance/domains/", {"release": str(release.pk)})
    assert api_domains.status_code == 200
    assert api_domains.data["count"] >= 1


@pytest.mark.django_db
def test_f6_institutional_and_unit_program_creation_and_inheritance():
    """Institutional & child unit program creation, activation, and control inheritance."""
    unit = _make_unit("TIC", "Information Technology")
    inst_mgr = _make_user(role=Role.GOVERNANCE_MANAGER)
    unit_mgr = _make_user(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release = _builtin_release()
    ctrl = SCFControl.objects.get(release=release, code="GOV-01")

    web_inst = _web(inst_mgr)
    resp = web_inst.post(
        reverse("compliance:program-create"),
        {"code": " inst-01 ", "name": "Institutional Compliance", "unit": "", "parent": ""},
        follow=True,
    )
    assert resp.status_code == 200
    inst_prog = ComplianceProgram.objects.get(code="INST-01")
    assert inst_prog.unit is None

    resp = web_inst.post(
        reverse("compliance:baseline-create", args=[inst_prog.pk]),
        {"release": str(release.pk), "notes": "Initial institutional baseline"},
        follow=True,
    )
    assert resp.status_code == 200
    inst_base = inst_prog.baselines.get(revision=1)

    resp = web_inst.post(
        reverse("compliance:baseline-add-direct", args=[inst_base.pk]),
        {"control": str(ctrl.pk), "rationale": "Mandatory governance baseline"},
        follow=True,
    )
    assert resp.status_code == 200
    assert inst_base.controls.filter(control=ctrl).exists()

    resp = web_inst.post(
        reverse("compliance:baseline-defaults", args=[inst_base.pk]),
        {
            "owner": str(inst_mgr.pk),
            "target_maturity": "3",
            "execution_mode": ExecutionMode.LOCAL,
            "cadence": "ANNUAL",
            "only_unset": "on",
            "confirm": "1",
        },
        follow=True,
    )
    assert resp.status_code == 200

    _authorize_baseline_planning(inst_base)
    resp = web_inst.post(reverse("compliance:baseline-activate", args=[inst_base.pk]), follow=True)
    assert resp.status_code == 200
    inst_base.refresh_from_db()
    inst_prog.refresh_from_db()
    assert inst_base.state == BaselineState.ACTIVE
    assert inst_base.snapshot_hash
    assert inst_prog.status == ProgramStatus.ACTIVE
    assert inst_prog.current_baseline == inst_base

    web_unit = _web(unit_mgr)
    resp = web_unit.post(
        reverse("compliance:program-create"),
        {
            "code": "tic-01",
            "name": "TIC Program",
            "unit": str(unit.pk),
            "parent": str(inst_prog.pk),
        },
        follow=True,
    )
    assert resp.status_code == 200
    unit_prog = ComplianceProgram.objects.get(code="TIC-01")
    assert unit_prog.parent == inst_prog

    resp = web_unit.post(
        reverse("compliance:baseline-create", args=[unit_prog.pk]),
        {
            "release": str(release.pk),
            "parent_revision": str(inst_base.pk),
            "notes": "Unit adoption",
        },
        follow=True,
    )
    assert resp.status_code == 200
    unit_base = unit_prog.baselines.get(revision=1)
    inherited_pc = unit_base.controls.get(control=ctrl)
    assert inherited_pc.inherited is True
    assert any(origin.get("type") == "INHERITED" for origin in inherited_pc.origins)


@pytest.mark.django_db
def test_f6_normative_mcr_and_direct_dsr_merge_and_rasci():
    """Normative MCR + direct DSR merge (MCR wins) and RASCI auto-population + readiness."""
    mgr = _make_user(role=Role.GOVERNANCE_MANAGER)
    rev_user = _make_user(role=Role.COMPLIANCE_MANAGER)
    sup_user = _make_user(role=Role.GOVERNANCE_MANAGER)
    release = _builtin_release()
    c1 = SCFControl.objects.get(release=release, code="GOV-01")
    c2 = SCFControl.objects.get(release=release, code="GOV-02")

    doc = GuidingDocument.objects.create(
        code=_uid("LAW").upper(),
        kind=GuidingDocumentKind.LAW,
        owner=mgr,
    )
    doc_rev = GuidingDocumentRevision.objects.create(
        document=doc,
        revision=1,
        state=GuidingDocumentRevisionState.DRAFT,
        title="Cybersecurity Decree",
        summary="Decree establishing mandatory cybersecurity controls",
        issuer="Presidency",
        reference="DECREE-2026-01",
        source_kind="LINK",
        url="https://example.gov/decree-2026-01",
        effective_from=timezone.localdate() - timedelta(days=10),
        effective_to=timezone.localdate() + timedelta(days=365),
        catalog_release=release,
        content_hash="a" * 64,
        created_by=mgr,
    )
    doc_rev.controls.add(c1)
    GuidingDocumentRevision.objects.filter(pk=doc_rev.pk).update(
        state=GuidingDocumentRevisionState.APPROVED,
        approved_by=mgr,
        approved_at=timezone.now(),
        content_hash="a" * 64,
    )
    doc_rev.refresh_from_db()

    prog = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Normative Program")
    base = BaselineRevision.objects.create(program=prog, release=release, revision=1, created_by=mgr)

    web = _web(mgr)
    resp = web.post(
        reverse("compliance:baseline-add-requirement", args=[base.pk]),
        {"source_revision": str(doc_rev.pk), "classification": RequirementClass.MCR, "rationale": "Legal"},
        follow=True,
    )
    assert resp.status_code == 200

    # Add C1 also as direct (DSR) and C2 as direct (DSR)
    for ctrl in (c1, c2):
        resp = web.post(
            reverse("compliance:baseline-add-direct", args=[base.pk]),
            {"control": str(ctrl.pk), "rationale": "Direct inclusion"},
            follow=True,
        )
        assert resp.status_code == 200

    pc1 = base.controls.get(control=c1)
    pc2 = base.controls.get(control=c2)
    assert pc1.classification == RequirementClass.MCR
    assert {o.get("type") for o in pc1.origins} >= {"NORMATIVE", "DIRECT"}
    assert pc2.classification == RequirementClass.DSR

    for pc in (pc1, pc2):
        resp = web.post(
            reverse("compliance:program-control-edit", args=[pc.pk]),
            {
                "owner": str(mgr.pk),
                "default_reviewer": str(rev_user.pk),
                "target_maturity": "3",
                "cadence": "ANNUAL",
                "execution_mode": ExecutionMode.CENTRAL,
            },
            follow=True,
        )
        assert resp.status_code == 200
        pc.refresh_from_db()
        assert pc.responsibilities.filter(user=mgr, responsibility=ResponsibilityKind.RESPONSIBLE).exists()
        assert pc.responsibilities.filter(user=mgr, responsibility=ResponsibilityKind.ACCOUNTABLE).exists()

    resp = web.post(
        reverse("compliance:control-responsibility-add", args=[pc1.pk]),
        {"user": str(sup_user.pk), "responsibility": ResponsibilityKind.SUPPORTIVE},
        follow=True,
    )
    assert resp.status_code == 200
    assert pc1.responsibilities.filter(user=sup_user, responsibility=ResponsibilityKind.SUPPORTIVE).exists()

    _authorize_baseline_planning(base)
    readiness = baseline_readiness(base, include_planning=True)
    assert all(check["ready"] for check in readiness)


@pytest.mark.django_db
def test_f6_baseline_revision_upgrade_preserves_config_and_supersedes_previous():
    """create_next_baseline / API adopt preserves config & procedure reuse and supersedes rev 1."""
    env = _setup_active_unit_program(with_test=True)
    prog = env["program"]
    rev1 = env["baseline"]
    pc1 = env["pc"]
    owner = env["owner"]
    release = _builtin_release()

    api = _api(owner)
    resp = api.post(
        f"/api/v1/management/compliance/programs/{prog.pk}/adopt/",
        {
            "release": str(release.pk),
            "parent_revision": str(env["inst_baseline"].pk),
            "semver": "1.0.0",
            "notes": "Revision 2 upgrade",
        },
        format="json",
    )
    assert resp.status_code == 201
    assert resp.data["baseline"]["revision"] == 2
    assert resp.data["baseline"]["state"] == BaselineState.DRAFT
    assert "diff" in resp.data

    rev2 = BaselineRevision.objects.get(pk=resp.data["baseline"]["id"])
    pc2 = rev2.controls.get(control=env["control"])
    assert pc2.owner == pc1.owner
    assert pc2.default_reviewer == pc1.default_reviewer
    assert pc2.target_maturity == pc1.target_maturity
    assert pc2.cadence == pc1.cadence
    assert pc2.tests.filter(approved_revision__isnull=False).exists()
    assert pc2.tests.first().reuses.filter(source_revision=env["test"].approved_revision).exists()

    _authorize_baseline_planning(rev2)
    act_resp = api.post(f"/api/v1/management/compliance/baselines/{rev2.pk}/activate/", format="json")
    assert act_resp.status_code == 200
    rev1.refresh_from_db()
    rev2.refresh_from_db()
    prog.refresh_from_db()
    assert rev1.state == BaselineState.SUPERSEDED
    assert rev2.state == BaselineState.ACTIVE
    assert prog.current_baseline == rev2


@pytest.mark.django_db
def test_f6_baseline_readiness_scheduling_and_draft_discard():
    """schedule_baseline_controls spreads next_due dates and discard_baseline supersedes draft."""
    env = _setup_active_unit_program(with_test=False)
    prog = env["program"]
    rev1 = env["baseline"]
    owner = env["owner"]
    release = _builtin_release()
    c2 = SCFControl.objects.get(release=release, code="GOV-02")

    # Create draft rev 2 with 2 controls so we can test both scheduling on rev1 and discard on rev2
    rev2, _ = create_next_baseline(prog, release, owner, parent_revision=env["inst_baseline"])
    BaselineDirectControl.objects.create(baseline=rev2, control=c2, rationale="Second control")
    rebuild_baseline_controls(rev2)
    pc2 = rev2.controls.get(control=c2)
    pc2.owner = owner
    pc2.default_reviewer = env["reviewer"]
    pc2.target_maturity = 3
    pc2.cadence = "QUARTERLY"
    pc2.execution_mode = ExecutionMode.LOCAL
    pc2.save()

    web = _web(owner)
    first_due = timezone.localdate() + timedelta(days=7)
    resp = web.post(
        reverse("compliance:baseline-schedule", args=[rev1.pk]),
        {
            "first_due": first_due.isoformat(),
            "spread_days": "30",
            "only_unscheduled": "on",
        },
        follow=True,
    )
    assert resp.status_code == 200
    env["pc"].refresh_from_db()
    assert env["pc"].next_due is not None
    assert first_due <= env["pc"].next_due <= first_due + timedelta(days=30)

    resp = web.post(reverse("compliance:baseline-discard", args=[rev2.pk]), follow=True)
    assert resp.status_code == 200
    rev2.refresh_from_db()
    assert rev2.state == BaselineState.SUPERSEDED
    assert AuditEvent.objects.filter(
        action="COMPLIANCE_BASELINE_DISCARDED",
        object_id=str(rev2.pk),
    ).exists()

    # Fresh draft can be created after discarding rev2
    rev3, _ = create_next_baseline(prog, release, owner, parent_revision=env["inst_baseline"])
    assert rev3.state == BaselineState.DRAFT


@pytest.mark.django_db
def test_f6_inherited_dsr_exception_request_approve_renewal_and_revoke():
    """Inherited DSR control exception lifecycle: request -> approve -> renewal -> revoke."""
    env = _setup_active_unit_program(with_test=True)
    pc = env["pc"]
    assert pc.inherited is True
    assert pc.classification == RequirementClass.DSR

    unit_mgr = env["owner"]
    global_rev1 = _make_user(_uid("grev1"), role=Role.COMPLIANCE_MANAGER)
    global_rev2 = _make_user(_uid("grev2"), role=Role.COMPLIANCE_MANAGER)

    today = timezone.localdate()
    web_mgr = _web(unit_mgr)
    resp = web_mgr.post(
        reverse("compliance:exception-create", args=[pc.pk]),
        {
            "justification": "Legacy platform migration pending",
            "compensating_controls": "Manual weekly access log review",
            "valid_until": (today + timedelta(days=20)).isoformat(),
        },
        follow=True,
    )
    assert resp.status_code == 200
    exc = ControlException.objects.get(program_control=pc)
    assert exc.status == ExceptionStatus.REQUESTED

    web_rev1 = _web(global_rev1)
    resp = web_rev1.post(
        reverse("compliance:exception-decide", kwargs={"pk": exc.pk, "decision": "approve"}),
        {"notes": "Compensating controls verified"},
        follow=True,
    )
    assert resp.status_code == 200
    exc.refresh_from_db()
    assert exc.status == ExceptionStatus.APPROVED

    readiness = control_readiness(pc, on_date=today)
    assert readiness["reason"] == "exception"

    # Within 30-day renewal window (20 <= 30), request renewal
    resp = web_mgr.post(
        reverse("compliance:exception-create", args=[pc.pk]),
        {
            "justification": "Migration extended",
            "compensating_controls": "Manual weekly review continues",
            "valid_until": (today + timedelta(days=60)).isoformat(),
        },
        follow=True,
    )
    assert resp.status_code == 200
    renewal = (
        ControlException.objects.filter(program_control=pc, status=ExceptionStatus.REQUESTED)
        .exclude(pk=exc.pk)
        .get()
    )
    assert renewal.status == ExceptionStatus.REQUESTED

    # Revoke original via global_rev2 -> revokes both original and pending renewal
    web_rev2 = _web(global_rev2)
    resp = web_rev2.post(
        reverse("compliance:exception-revoke", args=[exc.pk]),
        {"reason": "Migration completed early"},
        follow=True,
    )
    assert resp.status_code == 200
    exc.refresh_from_db()
    renewal.refresh_from_db()
    assert exc.status == ExceptionStatus.REVOKED
    assert renewal.status == ExceptionStatus.REVOKED
    assert control_readiness(pc, on_date=today)["reason"] != "exception"


# ===========================================================================
# FEATURE #7: Compliance Campaigns, Assessments & Evidence (6 Happy-Path Tests)
# ===========================================================================


@pytest.mark.django_db
def test_f7_end_to_end_campaign_execution_evidence_submit_approve_and_completion(tmp_path, settings):
    """Campaign -> execution -> test run -> evidence upload -> submit -> approve -> complete."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("SEC", "Security Operations")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=True, cadence="QUARTERLY")
    prog = env["program"]
    pc = env["pc"]
    owner = env["owner"]
    reviewer = env["reviewer"]
    erl_code = pc.control.evidence_requests.first().code

    today = timezone.localdate()
    web_mgr = _web(owner)
    resp = web_mgr.post(
        reverse("compliance:campaign-create", args=[prog.pk]),
        {
            "name": "Q1 Verification Campaign",
            "starts_on": today.isoformat(),
            "due_date": (today + timedelta(days=10)).isoformat(),
            "reviewer": str(reviewer.pk),
            "controls": [str(pc.pk)],
            "visibility": "UNIT",
        },
        follow=True,
    )
    assert resp.status_code == 200
    campaign = AssessmentCampaign.objects.get(program=prog, name="Q1 Verification Campaign")
    assessment = campaign.assessments.get(program_control=pc)
    assert assessment.state == AssessmentState.DRAFT
    assert assessment.test_runs.count() == 1

    web_exec = _web(executor)
    up_resp = web_exec.post(
        reverse("compliance:evidence-upload", args=[assessment.pk]),
        {
            "title": "Policy Approval PDF",
            "description": "Signed policy document",
            "file": _pdf_upload("policy.pdf", "Policy"),
            "erl_code": erl_code,
        },
        follow=True,
    )
    assert up_resp.status_code == 200
    artifact = assessment.evidence.get()
    assert len(artifact.sha256) == 64
    assert artifact.size > 0
    assert artifact.erl_code == erl_code

    dl_resp = web_exec.get(reverse("compliance:evidence-download", args=[artifact.pk]))
    assert dl_resp.status_code == 200
    assert b"%PDF-" in b"".join(dl_resp.streaming_content)

    post_data = {
        "result": ConformityResult.CONFORMS,
        "actual_maturity": "4",
        "justification": "All objectives satisfied and tested",
        "examination_notes": "Examined policy and logs for Q1",
        "interview_notes": "Interviewed control owner",
        "intent": "submit",
        **_test_formset_post_data(assessment, result="PASS", notes="All samples passed"),
        **_objective_post_data(assessment, result="MET", notes="Verified via examination"),
    }
    exec_resp = web_exec.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        post_data,
        follow=True,
    )
    assert exec_resp.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.submitted_by == executor

    web_rev = _web(reviewer)
    rev_resp = web_rev.post(
        reverse("compliance:assessment-review", kwargs={"pk": assessment.pk, "decision": "approve"}),
        {"notes": "Verified and approved"},
        follow=True,
    )
    assert rev_resp.status_code == 200
    assessment.refresh_from_db()
    campaign.refresh_from_db()
    pc.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    assert assessment.approved_by == reviewer
    assert assessment.approved_at is not None
    assert campaign.status == CampaignStatus.COMPLETED
    assert pc.next_due is not None and pc.next_due > today


@pytest.mark.django_db
def test_f7_deficiency_assessment_approval_creates_finding_and_action(tmp_path, settings):
    """Deficiency assessment approval auto-creates ComplianceFinding, Disposition, and Action."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("OPS", "Operations")
    executor = _make_user(
        _uid("exec"),
        roles=[(Role.COMPLIANCE_EXECUTOR, unit), (Role.VIEWER, unit)],
    )
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    risk = _make_risk(unit, env["owner"])
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Deficiency Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=env["reviewer"],
    )
    assessment = campaign.assessments.get()

    web_exec = _web(executor)
    web_exec.post(
        reverse("compliance:evidence-upload", args=[assessment.pk]),
        {"title": "Gap Evidence", "file": _txt_upload("gap.txt")},
        follow=True,
    )
    post_data = {
        "result": ConformityResult.PARTIAL,
        "actual_maturity": "2",
        "justification": "Partial implementation observed in backup logs",
        "risks": [str(risk.pk)],
        "examination_notes": "Examined backup configuration",
        "interview_notes": "",
        "intent": "submit",
        **_test_formset_post_data(assessment),
        **_objective_post_data(assessment, result="MET", notes="Partially checked"),
    }
    # Ensure at least one objective is NOT_MET to reflect PARTIAL honestly if objectives exist
    objs = assessment.snapshot.get("assessment_objectives", [])
    if objs:
        post_data[f"objective-{objs[0]['code']}-result"] = "NOT_MET"
    web_exec.post(reverse("compliance:assessment-execute", args=[assessment.pk]), post_data, follow=True)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    web_rev = _web(env["reviewer"])
    resp = web_rev.post(
        reverse("compliance:assessment-review", kwargs={"pk": assessment.pk, "decision": "approve"}),
        {
            "notes": "Confirmed deficiency",
            "severity": FindingSeverity.HIGH,
            "remediation_due_date": (today + timedelta(days=30)).isoformat(),
            "create_action": "on",
            "action_title": "Automate daily backup verification",
            "action_description": "Enable automated alert on backup job failure",
            "action_owner": str(env["owner"].pk),
            "action_due_date": (today + timedelta(days=15)).isoformat(),
        },
        follow=True,
    )
    assert resp.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED

    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.severity == FindingSeverity.HIGH
    assert risk in finding.risks.all()
    assert finding.disposition.decision == "PENDING"
    action = finding.actions.get()
    assert action.title == "Automate daily backup verification"
    assert action.owner == env["owner"]


@pytest.mark.django_db
def test_f7_assessment_return_edit_resubmit_and_withdraw_flow(tmp_path, settings):
    """Return -> edit -> resubmit and executor withdrawal -> resubmit -> approve."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RET", "Return Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Return & Withdraw Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=env["reviewer"],
    )
    assessment = campaign.assessments.get()
    web_exec = _web(executor)
    web_rev = _web(env["reviewer"])

    web_exec.post(
        reverse("compliance:evidence-upload", args=[assessment.pk]),
        {"title": "Initial Evidence", "file": _txt_upload("init.txt")},
        follow=True,
    )
    base_post = {
        "result": ConformityResult.CONFORMS,
        "actual_maturity": "3",
        "justification": "Initial justification",
        "examination_notes": "Initial examination",
        "interview_notes": "",
        "intent": "submit",
        **_test_formset_post_data(assessment),
        **_objective_post_data(assessment),
    }
    web_exec.post(reverse("compliance:assessment-execute", args=[assessment.pk]), base_post, follow=True)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    # Reviewer returns assessment
    resp = web_rev.post(
        reverse("compliance:assessment-review", kwargs={"pk": assessment.pk, "decision": "return"}),
        {"return-notes": "Clarify sample selection", "return-section": "methods"},
        follow=True,
    )
    assert resp.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.RETURNED
    assert "Clarify sample selection" in assessment.review_notes

    # Executor edits and resubmits
    base_post["examination_notes"] = "Sample of 25 controls selected randomly"
    web_exec.post(reverse("compliance:assessment-execute", args=[assessment.pk]), base_post, follow=True)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    # Executor withdraws before review
    resp = web_exec.post(
        reverse("compliance:assessment-withdraw", args=[assessment.pk]),
        {"reason": "Need to attach supplemental PDF"},
        follow=True,
    )
    assert resp.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.RETURNED
    assert AuditEvent.objects.filter(
        action="WORKFLOW_ASSESSMENT_WITHDRAW",
        object_id=str(assessment.pk),
    ).exists()

    # Attach extra evidence, resubmit, and approve
    web_exec.post(
        reverse("compliance:evidence-upload", args=[assessment.pk]),
        {"title": "Supplemental Evidence", "file": _pdf_upload("supp.pdf")},
        follow=True,
    )
    web_exec.post(reverse("compliance:assessment-submit", args=[assessment.pk]), follow=True)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    web_rev.post(
        reverse("compliance:assessment-review", kwargs={"pk": assessment.pk, "decision": "approve"}),
        {"notes": "All clear now"},
        follow=True,
    )
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED


@pytest.mark.django_db
def test_f7_evidence_reuse_supersedes_replacement_and_removal(tmp_path, settings):
    """Evidence reuse across campaigns, supersedes replacement, removal, and lineage delete guard."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("EVD", "Evidence Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    today = timezone.localdate()

    # Campaign 1 -> Approved assessment with Evidence E1
    c1 = start_campaign(
        program=env["program"],
        name="Campaign 1",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=env["reviewer"],
    )
    a1 = c1.assessments.get()
    web_exec = _web(executor)
    web_exec.post(
        reverse("compliance:evidence-upload", args=[a1.pk]),
        {"title": "Baseline Policy E1", "file": _pdf_upload("e1.pdf")},
        follow=True,
    )
    e1 = a1.evidence.get()
    web_exec.post(
        reverse("compliance:assessment-execute", args=[a1.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "4",
            "justification": "Conforms",
            "examination_notes": "Examined E1",
            "intent": "submit",
            **_test_formset_post_data(a1),
            **_objective_post_data(a1),
        },
        follow=True,
    )
    a1.refresh_from_db()
    approve_assessment(a1, env["reviewer"], notes="Approved C1")

    # Campaign 2 -> Reuse E1, upload E2 superseding E1, upload & remove E3
    c2 = start_campaign(
        program=env["program"],
        name="Campaign 2",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=env["reviewer"],
    )
    a2 = c2.assessments.get()
    assert e1 in list(reusable_evidence(a2))

    reused = reuse_evidence(actor=executor, assessment=a2, source=e1)
    assert reused.reused_from == e1
    assert reused.sha256 == e1.sha256
    assert reused.file.name == e1.file.name

    web_exec.post(
        reverse("compliance:evidence-upload", args=[a2.pk]),
        {
            "title": "Updated Policy E2",
            "file": _pdf_upload("e2.pdf"),
            "supersedes": str(e1.pk),
        },
        follow=True,
    )
    e2 = a2.evidence.get(title="Updated Policy E2")
    assert e2.supersedes == e1

    web_exec.post(
        reverse("compliance:evidence-upload", args=[a2.pk]),
        {"title": "Temporary E3", "file": _txt_upload("temp.txt")},
        follow=True,
    )
    e3 = a2.evidence.get(title="Temporary E3")
    rm_resp = web_exec.post(reverse("compliance:evidence-remove", args=[e3.pk]), follow=True)
    assert rm_resp.status_code == 200
    assert not EvidenceArtifact.objects.filter(pk=e3.pk).exists()

    # E1 has reuses and successors (and is on an approved assessment), so delete is blocked
    with pytest.raises(ValidationError):
        e1.delete()


@pytest.mark.django_db
def test_f7_campaign_visibility_team_reassignment_removal_and_close_open(tmp_path, settings):
    """Campaign visibility (TEAM), assessment reassignment, and close with open items."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("VIS", "Visibility Unit")
    exec1 = _make_user(_uid("exec1"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    exec2 = _make_user(_uid("exec2"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    rev1 = _make_user(_uid("rev1"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    rev2 = _make_user(_uid("rev2"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    outsider = _make_user(_uid("outsider"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, reviewer=rev1, with_test=False)

    # Add a second control to draft rev2 and activate it so campaign has 2 assessments
    release = _builtin_release()
    c2 = SCFControl.objects.get(release=release, code="GOV-02")
    rev2_base, _ = create_next_baseline(
        env["program"], release, env["owner"], parent_revision=env["inst_baseline"]
    )
    BaselineDirectControl.objects.create(baseline=rev2_base, control=c2, rationale="Second control")
    rebuild_baseline_controls(rev2_base)
    pc2 = rev2_base.controls.get(control=c2)
    pc2.owner = env["owner"]
    pc2.default_reviewer = rev1
    pc2.target_maturity = 3
    pc2.cadence = "ANNUAL"
    pc2.execution_mode = ExecutionMode.LOCAL
    pc2.save()
    _authorize_baseline_planning(rev2_base)
    activate_baseline(rev2_base, env["owner"])
    env["program"].refresh_from_db()

    pc1 = rev2_base.controls.get(control=env["control"])
    today = timezone.localdate()
    campaign = start_campaign(
        program=env["program"],
        name="Team Restricted Campaign",
        starts_on=today,
        due_date=today + timedelta(days=15),
        actor=env["owner"],
        controls=[pc1, pc2],
        control_executors={str(pc1.pk): exec1, str(pc2.pk): exec1},
        reviewer=rev1,
    )
    a1 = campaign.assessments.get(program_control=pc1)
    a2 = campaign.assessments.get(program_control=pc2)

    web_mgr = _web(env["owner"])
    vis_resp = web_mgr.post(
        reverse("compliance:campaign-visibility", args=[campaign.pk]),
        {"visibility": "TEAM", "team_users": [str(exec2.pk), str(rev2.pk)]},
        follow=True,
    )
    assert vis_resp.status_code == 200
    campaign.refresh_from_db()
    assert campaign.visibility == "TEAM"

    # Outsider in same unit cannot view TEAM-restricted campaign
    web_out = _web(outsider)
    assert (
        web_out.get(reverse("compliance:campaign-detail", args=[campaign.pk]), follow=True).status_code == 404
    )

    # Reassign A1 executor -> exec2, reviewer -> rev2
    web_mgr.post(
        reverse("compliance:assessment-reassign", args=[a1.pk]),
        {"field": "executor", "executor-person": str(exec2.pk), "executor-reason": "Workload balance"},
        follow=True,
    )
    web_mgr.post(
        reverse("compliance:assessment-reassign", args=[a1.pk]),
        {"field": "reviewer", "reviewer-person": str(rev2.pk), "reviewer-reason": "Dedicated reviewer"},
        follow=True,
    )
    a1.refresh_from_db()
    assert a1.executor == exec2
    assert a1.reviewer == rev2

    # exec2 executes & submits A1; rev2 approves A1
    web_exec2 = _web(exec2)
    web_exec2.post(
        reverse("compliance:evidence-upload", args=[a1.pk]),
        {"title": "Exec2 Evidence", "file": _txt_upload("exec2.txt")},
        follow=True,
    )
    web_exec2.post(
        reverse("compliance:assessment-execute", args=[a1.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "3",
            "justification": "Met",
            "examination_notes": "Examined by exec2",
            "intent": "submit",
            **_test_formset_post_data(a1),
            **_objective_post_data(a1),
        },
        follow=True,
    )
    _web(rev2).post(
        reverse("compliance:assessment-review", kwargs={"pk": a1.pk, "decision": "approve"}),
        {"notes": "Approved by rev2"},
        follow=True,
    )
    a1.refresh_from_db()
    assert a1.state == AssessmentState.APPROVED

    # Close campaign with open A2 -> A2 REMOVED, campaign COMPLETED
    close_resp = web_mgr.post(
        reverse("compliance:campaign-close", args=[campaign.pk]),
        {"reason": "Closing period with partial completion"},
        follow=True,
    )
    assert close_resp.status_code == 200
    a2.refresh_from_db()
    campaign.refresh_from_db()
    assert a2.state == AssessmentState.REMOVED
    assert a2.removal_reason == "Closing period with partial completion"
    assert campaign.status == CampaignStatus.COMPLETED
    assert campaign.closure_note == "Closing period with partial completion"


@pytest.mark.django_db
def test_f7_role_held_assignments_campaign_preview_execution_and_review(tmp_path, settings):
    """Role-held assignments in campaign preview (Bug #14 contract), execution & review."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RHC", "Role Holder Unit")
    mgr = _make_user(_uid("mgr"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    exec_user = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    rev_user = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    exec_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_EXECUTOR), unit=unit)
    rev_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)

    release = _builtin_release()
    c1 = SCFControl.objects.get(release=release, code="GOV-01")
    c2 = SCFControl.objects.get(release=release, code="GOV-02")

    inst_prog = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Inst")
    inst_mgr = _make_user(_uid("imgr"), role=Role.GOVERNANCE_MANAGER)
    inst_base = BaselineRevision.objects.create(
        program=inst_prog, release=release, revision=1, created_by=inst_mgr
    )
    for c in (c1, c2):
        BaselineDirectControl.objects.create(baseline=inst_base, control=c)
    rebuild_baseline_controls(inst_base)
    apply_baseline_defaults(
        inst_base,
        inst_mgr,
        owner=inst_mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence="ANNUAL",
    )
    _authorize_baseline_planning(inst_base)
    activate_baseline(inst_base, inst_mgr)

    prog = ComplianceProgram.objects.create(
        code=_uid("UNITP").upper(), name="Unit Role Prog", unit=unit, parent=inst_prog
    )
    base = BaselineRevision.objects.create(
        program=prog, release=release, parent_revision=inst_base, revision=1, created_by=mgr
    )
    rebuild_baseline_controls(base)

    # PC1: role-held test executor (COMPLIANCE_EXECUTOR in unit) & role-held reviewer (COMPLIANCE_MANAGER in unit)
    pc1 = base.controls.get(control=c1)
    pc1.owner = mgr
    pc1.default_reviewer = None
    pc1.default_reviewer_holder = rev_holder
    pc1.target_maturity = 3
    pc1.cadence = "ANNUAL"
    pc1.execution_mode = ExecutionMode.LOCAL
    pc1.save()
    t1 = ControlTest.objects.create(
        program_control=pc1,
        name="Role-held Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor=None,
        default_executor_holder=exec_holder,
        active=True,
    )
    tr1 = draft_revision(
        t1,
        mgr,
        name=t1.name,
        objective=t1.objective,
        procedure=t1.procedure,
        expected_result=t1.expected_result,
    )
    submit_revision(tr1, mgr, rev_user)
    review_revision(tr1, rev_user, approve=True, notes="OK")

    # PC2: direct user owner & reviewer
    mgr2 = _make_user(_uid("mgr2"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    pc2 = base.controls.get(control=c2)
    pc2.owner = mgr2
    pc2.default_reviewer = rev_user
    pc2.target_maturity = 3
    pc2.cadence = "ANNUAL"
    pc2.execution_mode = ExecutionMode.LOCAL
    pc2.save()

    _authorize_baseline_planning(base)
    activate_baseline(base, mgr)
    prog.refresh_from_db()

    # Check campaign preview labels (Bug #14 contract: role-held PC1 must show role-holder label, NOT "Not allocated" / "Campaign default / review pool")
    web_mgr = _web(mgr)
    preview_resp = web_mgr.get(reverse("compliance:campaign-create", args=[prog.pk]), follow=True)
    assert preview_resp.status_code == 200
    preview_rows = {row["code"]: row for row in preview_resp.context["campaign_preview"]}
    expected_exec_label = holder_label(t1, "default_executor")
    expected_rev_label = holder_label(pc1, "default_reviewer")
    assert expected_exec_label
    assert expected_rev_label
    assert preview_rows["GOV-01"]["default_executor_label"] == expected_exec_label
    assert preview_rows["GOV-01"]["default_reviewer_label"] == expected_rev_label
    assert "Not allocated" not in preview_rows["GOV-01"]["default_executor_label"]
    assert "Campaign default" not in preview_rows["GOV-01"]["default_reviewer_label"]

    # Start campaign and verify role-holder execution and review via holds(...)
    today = timezone.localdate()
    campaign = start_campaign(
        program=prog,
        name="Role Held Execution",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=mgr,
        controls=[pc1],
    )
    a1 = campaign.assessments.get(program_control=pc1)
    assert a1.executor is None and a1.executor_holder == exec_holder
    assert a1.reviewer is None and a1.reviewer_holder == rev_holder

    web_exec = _web(exec_user)
    web_exec.post(
        reverse("compliance:evidence-upload", args=[a1.pk]),
        {"title": "Role Holder Evidence", "file": _txt_upload("rh.txt")},
        follow=True,
    )
    web_exec.post(
        reverse("compliance:assessment-execute", args=[a1.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "3",
            "justification": "Executed by role holder",
            "examination_notes": "Examined",
            "intent": "submit",
            **_test_formset_post_data(a1),
            **_objective_post_data(a1),
        },
        follow=True,
    )
    a1.refresh_from_db()
    assert a1.state == AssessmentState.SUBMITTED

    _web(rev_user).post(
        reverse("compliance:assessment-review", kwargs={"pk": a1.pk, "decision": "approve"}),
        {"notes": "Reviewed by role holder"},
        follow=True,
    )
    a1.refresh_from_db()
    assert a1.state == AssessmentState.APPROVED


# ===========================================================================
# FEATURE #8: Compliance Findings, Followup, Audits & Reports (6 Happy-Path Tests)
# ===========================================================================


@pytest.mark.django_db
def test_f8_internal_finding_full_remediation_confirmation_and_closure(tmp_path, settings):
    """Internal finding full remediation -> action completion -> independent confirmation -> closure."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("FND", "Finding Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    owner = env["owner"]
    reviewer = env["reviewer"]
    risk = _make_risk(unit, owner)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Internal Finding Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=reviewer,
    )
    a = campaign.assessments.get()
    web_exec = _web(executor)
    web_exec.post(
        reverse("compliance:assessment-execute", args=[a.pk]),
        {
            "result": ConformityResult.NONCONFORMING,
            "actual_maturity": "1",
            "justification": "Control missing automated enforcement",
            "risk_triage_reason": "Needs risk review",
            "risk_triage_due_date": (today + timedelta(days=5)).isoformat(),
            "examination_notes": "Examined configs",
            "intent": "submit",
            **_test_formset_post_data(a),
            **_objective_post_data(a, result="NOT_MET", notes="Gap confirmed"),
        },
        follow=True,
    )
    a.refresh_from_db()
    approve_assessment(a, reviewer, notes="Approved nonconforming")
    finding = ComplianceFinding.objects.get(assessment=a)

    # Link risk via web
    web_owner = _web(owner)
    resp = web_owner.post(
        reverse("compliance:finding-link-risks", args=[finding.pk]),
        {"risks": [str(risk.pk)]},
        follow=True,
    )
    assert resp.status_code == 200
    assert risk in finding.risks.all()

    # Decide disposition CORRECT + severity HIGH + create action
    resp = web_owner.post(
        reverse("compliance:finding-disposition", args=[finding.pk]),
        {
            "severity": FindingSeverity.HIGH,
            "decision": "CORRECT",
            "rationale": "Fix configuration directly",
            "title": "Enforce MFA policy",
            "description": "Configure IdP policy for all users",
            "owner": str(owner.pk),
            "due_date": (today + timedelta(days=14)).isoformat(),
        },
        follow=True,
    )
    assert resp.status_code == 200
    finding.refresh_from_db()
    assert finding.severity == FindingSeverity.HIGH
    assert finding.disposition.decision == "CORRECT"
    action = finding.actions.get()

    # Move action -> IN_PROGRESS, upload evidence, complete action
    web_owner.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.IN_PROGRESS},
        ),
        follow=True,
    )
    web_owner.post(
        reverse("compliance:finding-action-evidence-upload", args=[action.pk]),
        {"title": "MFA Enforcement Screenshot", "file": _pdf_upload("mfa.pdf")},
        follow=True,
    )
    web_owner.post(
        reverse(
            "compliance:finding-action-move",
            kwargs={"pk": action.pk, "target": FindingActionStatus.COMPLETED},
        ),
        {"completion_notes": "MFA enforced across all accounts"},
        follow=True,
    )
    action.refresh_from_db()
    assert action.status == FindingActionStatus.COMPLETED

    # Verify verification task is open before confirmation, then closed after confirmation
    reconcile_verification_tasks()
    open_tasks = Task.objects.filter(
        source_type="compliance.compliancefinding",
        source_object_id=str(finding.pk),
        source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction",
        status__in=[TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.WAITING, TaskStatus.BLOCKED],
    )
    assert open_tasks.exists()

    # Independent confirmation by reviewer (COMPLIANCE_MANAGER)
    web_rev = _web(reviewer)
    conf_resp = web_rev.post(
        reverse("compliance:finding-confirm", args=[finding.pk]),
        {"result": "PASS", "notes": "Independently verified MFA policy"},
        follow=True,
    )
    assert conf_resp.status_code == 200
    assert FindingConfirmation.objects.filter(finding=finding, result="PASS").exists()

    reconcile_verification_tasks()
    assert not open_tasks.exists()

    finding.refresh_from_db()
    assert finding_followup(finding)["pending"] is False
    assert (
        not with_followup(ComplianceFinding.objects.filter(pk=finding.pk))
        .filter(pending_followup_q())
        .exists()
    )
    assert finding_guidance(finding, owner)["step"] == 5

    # Cleared from tracking-list
    track_resp = web_owner.get(reverse("compliance:tracking-list"), follow=True)
    assert track_resp.status_code == 200
    assert finding.source_label not in track_resp.content.decode()


@pytest.mark.django_db
def test_f8_external_audit_engagement_and_diligence_full_lifecycle(tmp_path, settings):
    """External audit engagement + diligence full lifecycle including extension & closure."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("EXT", "External Audit Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev1 = _make_user(_uid("rev1"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    rev2 = _make_user(_uid("rev2"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=rev1, with_test=False)
    prog = env["program"]
    today = timezone.localdate()

    web_rev1 = _web(rev1)
    web_rev2 = _web(rev2)
    web_owner = _web(owner)

    # Create engagement
    resp = web_rev1.post(
        reverse("compliance:external-audit-engagement-create", args=[prog.pk]),
        {
            "reference": "AUD-2026-01",
            "title": "Annual External Audit",
            "audit_firm": "Court of Auditors",
            "scope": "IT Governance and Access Controls",
            "starts_on": today.isoformat(),
            "expected_report_on": (today + timedelta(days=45)).isoformat(),
        },
        follow=True,
    )
    assert resp.status_code == 200
    engagement = ExternalAuditEngagement.objects.get(program=prog, reference="AUD-2026-01")

    # Create diligence
    resp = web_rev1.post(
        reverse("compliance:external-audit-diligence-create", args=[engagement.pk]),
        {
            "reference": "REQ-01",
            "title": "Access Review Logs",
            "request_text": "Provide Q1 privileged access review logs",
            "received_on": today.isoformat(),
            "response_due_date": (today + timedelta(days=10)).isoformat(),
            "owner": str(owner.pk),
        },
        follow=True,
    )
    assert resp.status_code == 200
    diligence = ExternalAuditDiligence.objects.get(engagement=engagement, reference="REQ-01")

    # Upload RECEIVED (2nd line) & RESPONSE (1st line) artifacts
    web_rev1.post(
        reverse("compliance:external-audit-diligence-artifact-upload", args=[diligence.pk]),
        {
            "direction": DiligenceArtifactDirection.RECEIVED,
            "title": "Official Request Letter",
            "file": _pdf_upload("letter.pdf"),
        },
        follow=True,
    )
    web_owner.post(
        reverse("compliance:external-audit-diligence-artifact-upload", args=[diligence.pk]),
        {
            "direction": DiligenceArtifactDirection.RESPONSE,
            "title": "Access Review Export",
            "file": _txt_upload("access_logs.txt"),
        },
        follow=True,
    )
    assert diligence.artifacts.count() == 2

    # Request & approve diligence deadline extension before submitting/sending
    web_owner.post(
        reverse("compliance:external-audit-diligence-extension-request", args=[diligence.pk]),
        {
            "requested_due_date": (today + timedelta(days=20)).isoformat(),
            "justification": "Consolidating branch logs",
        },
        follow=True,
    )
    ext = diligence.deadline_extensions.get()
    web_rev1.post(
        reverse(
            "compliance:external-audit-diligence-extension-decide",
            kwargs={"pk": ext.pk, "decision": "approve"},
        ),
        {"notes": "Extension granted"},
        follow=True,
    )
    diligence.refresh_from_db()
    assert diligence.response_due_date == today + timedelta(days=20)

    # Submit response, independent 2nd-line review approve, send, upload delivery proof, close diligence & engagement
    web_owner.post(
        reverse("compliance:external-audit-diligence-response-submit", args=[diligence.pk]),
        {"response_text": "Attached complete Q1 privileged access review logs."},
        follow=True,
    )
    dresp = diligence.responses.get()
    web_rev2.post(
        reverse(
            "compliance:external-audit-diligence-response-review",
            kwargs={"pk": dresp.pk, "decision": "approve"},
        ),
        {"notes": "Complete and accurate"},
        follow=True,
    )
    web_rev2.post(
        reverse("compliance:external-audit-diligence-response-send", args=[dresp.pk]),
        {"delivery_reference": "OFICIO-2026-100"},
        follow=True,
    )
    web_rev2.post(
        reverse("compliance:external-audit-diligence-artifact-upload", args=[diligence.pk]),
        {
            "direction": DiligenceArtifactDirection.DELIVERY,
            "title": "Delivery Receipt",
            "file": _pdf_upload("receipt.pdf"),
        },
        follow=True,
    )
    web_rev2.post(
        reverse("compliance:external-audit-diligence-close", args=[diligence.pk]),
        {"notes": "Delivery confirmed by external auditor."},
        follow=True,
    )
    diligence.refresh_from_db()
    assert diligence.status == ExternalAuditDiligenceStatus.CLOSED

    web_rev2.post(
        reverse("compliance:external-audit-engagement-close", args=[engagement.pk]),
        {"justification": "All audit diligences fulfilled with no open report findings."},
        follow=True,
    )
    engagement.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    from compliance.services.dashboard import external_audit_followups

    assert external_audit_followups(engagement) == []


@pytest.mark.django_db
def test_f8_external_audit_report_finding_parallel_response_and_remediation(tmp_path, settings):
    """External audit report + finding parallel response (submit/approve/send) + confirmation."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("EAR", "External Report Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=rev, with_test=False)
    prog = env["program"]
    risk = _make_risk(unit, owner)
    today = timezone.localdate()

    engagement = ExternalAuditEngagement.objects.create(
        program=prog,
        reference="EXT-ENG-01",
        title="External Security Audit",
        audit_firm="Independent Auditors",
        scope="Access controls",
        starts_on=today - timedelta(days=20),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=rev,
    )

    web_rev = _web(rev)
    web_owner = _web(owner)

    # Register ExternalAuditReport
    resp = web_rev.post(
        reverse("compliance:external-report-create", args=[engagement.pk]),
        {
            "reference": "REL-2026-09",
            "title": "Audit Findings Report",
            "issued_on": (today - timedelta(days=2)).isoformat(),
            "received_on": today.isoformat(),
            "response_due_date": (today + timedelta(days=15)).isoformat(),
            "file": _pdf_upload("audit_report.pdf"),
            "notes": "Received formally",
        },
        follow=True,
    )
    assert resp.status_code == 200
    report = ExternalAuditReport.objects.get(engagement=engagement, reference="REL-2026-09")
    assert len(report.sha256) == 64

    # Create External Finding linked to GOV-01
    resp = web_rev.post(
        reverse("compliance:external-finding-create", args=[report.pk]),
        {
            "reference": "ACH-01",
            "title": "Weak Password Rotation",
            "description": "Service account keys not rotated annually",
            "recommendation": "Implement 90-day key rotation",
            "severity": FindingSeverity.HIGH,
            "owner": str(owner.pk),
            "response_due_date": (today + timedelta(days=15)).isoformat(),
            "remediation_due_date": (today + timedelta(days=45)).isoformat(),
            "related_controls": [str(env["control"].pk)],
        },
        follow=True,
    )
    assert resp.status_code == 200
    finding = ComplianceFinding.objects.get(external_report=report, reference="ACH-01")
    finding.risks.add(risk)

    # Submit, approve, and send FindingResponse
    web_owner.post(
        reverse("compliance:finding-response-submit", args=[finding.pk]),
        {"response_text": "We accept the recommendation and scheduled rotation."},
        follow=True,
    )
    fresp = FindingResponse.objects.get(finding=finding)
    web_rev.post(
        reverse("compliance:finding-response-review", kwargs={"pk": fresp.pk, "decision": "approve"}),
        {"notes": "Clear response"},
        follow=True,
    )
    web_rev.post(
        reverse("compliance:finding-response-send", args=[fresp.pk]),
        {"delivery_reference": "MSG-EXT-77"},
        follow=True,
    )
    fresp.refresh_from_db()
    assert fresp.status == FindingResponseStatus.SENT

    # Parallel obligation check: response is sent, but verification is still open -> finding still pending!
    fu_mid = finding_followup(finding)
    assert fu_mid["response"] == "sent"
    assert fu_mid["pending"] is True

    # Complete corrective action & confirm
    web_owner.post(
        reverse("compliance:finding-disposition", args=[finding.pk]),
        {
            "severity": FindingSeverity.HIGH,
            "decision": "CORRECT",
            "rationale": "Automate rotation",
            "title": "Rotate service keys",
            "description": "Rotate all keys and enable policy",
            "owner": str(owner.pk),
            "due_date": (today + timedelta(days=20)).isoformat(),
        },
        follow=True,
    )
    action = finding.actions.get()
    transition_finding_action(action, owner, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        action,
        owner,
        FindingActionStatus.COMPLETED,
        completion_notes="Keys rotated",
        evidence={"title": "Rotation Log", "upload": _txt_upload("rotation.txt")},
    )
    confirm_correction(finding, rev, result="PASS", notes="Verified rotated keys")

    finding.refresh_from_db()
    fu_done = finding_followup(finding)
    assert fu_done["response"] == "sent"
    assert fu_done["verification"] == "verified"
    assert fu_done["pending"] is False
    assert (
        not with_followup(ComplianceFinding.objects.filter(pk=finding.pk))
        .filter(pending_followup_q())
        .exists()
    )


@pytest.mark.django_db
def test_f8_finding_targeted_retest_verification_workflow(tmp_path, settings):
    """Targeted retest campaign verifies finding while non-targeted campaign does not."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RETST", "Retest Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=True)
    owner = env["owner"]
    reviewer = env["reviewer"]
    risk = _make_risk(unit, owner)
    today = timezone.localdate()

    # Initial failing campaign -> internal finding
    c1 = start_campaign(
        program=env["program"],
        name="Initial Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=reviewer,
    )
    a1 = c1.assessments.get()
    for run in a1.test_runs.all():
        run.result = "FAIL"
        run.notes = "Failed check"
        run.save()
    a1.result = ConformityResult.NONCONFORMING
    a1.actual_maturity = 1
    a1.justification = "Control not implemented"
    a1.examination_notes = "Checked system"
    a1.objective_results = [
        {
            "code": o["code"],
            "result": "NOT_MET",
            "notes": "Missing",
            "methods": ["EXAMINE"],
            "test_executions": [],
        }
        for o in a1.snapshot.get("assessment_objectives", [])
    ]
    a1.risks.add(risk)
    a1.state = AssessmentState.SUBMITTED
    a1.submitted_by = executor
    a1.save()
    approve_assessment(a1, reviewer, notes="Approved gap")
    finding = ComplianceFinding.objects.get(assessment=a1)
    FindingDisposition.objects.filter(finding=finding).update(
        decision="CORRECT", rationale="Fix", decided_by=owner
    )
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Implement control",
        description="Deploy configuration",
        owner=owner,
        due_date=today + timedelta(days=10),
    )
    transition_finding_action(action, owner, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        action,
        owner,
        FindingActionStatus.COMPLETED,
        completion_notes="Deployed",
        evidence={"title": "Deploy proof", "upload": _txt_upload("deploy.txt")},
    )

    # Non-targeted campaign does NOT verify the finding even when approved CONFORMS
    c_other = start_campaign(
        program=env["program"],
        name="Regular Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=reviewer,
    )
    a_other = c_other.assessments.get()
    _web(executor).post(
        reverse("compliance:evidence-upload", args=[a_other.pk]),
        {"title": "Regular Ev", "file": _txt_upload("reg.txt")},
        follow=True,
    )
    _web(executor).post(
        reverse("compliance:assessment-execute", args=[a_other.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "3",
            "justification": "Conforms",
            "examination_notes": "Examined",
            "intent": "submit",
            **_test_formset_post_data(a_other),
            **_objective_post_data(a_other),
        },
        follow=True,
    )
    a_other.refresh_from_db()
    approve_assessment(a_other, reviewer, notes="Approved regular")
    assert finding_verifications([finding])[finding.pk]["state"] != "verified"

    # Targeted reassessment campaign via REST API
    api = _api(owner)
    resp = api.post(
        "/api/v1/management/compliance/campaigns/",
        {
            "program": str(env["program"].pk),
            "name": "Targeted Retest Campaign",
            "starts_on": today.isoformat(),
            "due_date": (today + timedelta(days=10)).isoformat(),
            "reviewer": reviewer.pk,
            "controls": [str(env["pc"].pk)],
            "finding": str(finding.pk),
        },
        format="json",
    )
    assert resp.status_code == 201
    c_retest = AssessmentCampaign.objects.get(pk=resp.data["id"])
    a_retest = c_retest.assessments.get()
    retest = FindingRetest.objects.get(assessment=a_retest, finding=finding)

    # Ensure at least one integer-second boundary elapses past action.completed_at and
    # capture tested_at strictly before uploading fresh_ev so
    # action.completed_at < tested_at.replace(microsecond=0) <= fresh_ev.created_at.
    action.refresh_from_db()
    while timezone.localtime().replace(microsecond=0) <= timezone.localtime(action.completed_at):
        time.sleep(0.05)
    tested_at = timezone.localtime()

    # Execute targeted retest via web with fresh evidence and FindingRetest fields
    web_exec = _web(executor)
    web_exec.post(
        reverse("compliance:evidence-upload", args=[a_retest.pk]),
        {"title": "Fresh Retest Evidence", "file": _pdf_upload("retest.pdf")},
        follow=True,
    )
    fresh_ev = a_retest.evidence.get()
    assert action.completed_at < tested_at.replace(microsecond=0) <= fresh_ev.created_at
    web_exec.post(
        reverse("compliance:assessment-execute", args=[a_retest.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "3",
            "justification": "Retested and confirmed resolved",
            "examination_notes": "Re-examined after remediation",
            "retest-corrected_at": (tested_at - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S"),
            "retest-tested_at": tested_at.strftime("%Y-%m-%dT%H:%M:%S"),
            "retest-result": "PASS",
            "retest-notes": "Verified remediation on fresh sample",
            "retest-evidence": str(fresh_ev.pk),
            "intent": "submit",
            **_test_formset_post_data(a_retest),
            **_objective_post_data(a_retest),
        },
        follow=True,
    )
    a_retest.refresh_from_db()
    assert a_retest.state == AssessmentState.SUBMITTED
    retest.refresh_from_db()
    assert retest.result == "PASS"

    approve_assessment(a_retest, reviewer, notes="Retest verified")
    assert finding_verifications([finding])[finding.pk]["state"] == "verified"
    assert finding_followup(finding)["verification"] == "verified"


@pytest.mark.django_db
def test_f8_compliance_csv_pdf_and_rta_report_generation_and_download(tmp_path, settings):
    """CSV, PDF, and RTA report generation + authorized web & API downloads + DOWNLOAD audit."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RPT", "Report Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    owner = env["owner"]
    reviewer = env["reviewer"]
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Report Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=reviewer,
    )
    a = campaign.assessments.get()
    _web(executor).post(
        reverse("compliance:evidence-upload", args=[a.pk]),
        {"title": "Report Evidence", "file": _txt_upload("rpt.txt")},
        follow=True,
    )
    _web(executor).post(
        reverse("compliance:assessment-execute", args=[a.pk]),
        {
            "result": ConformityResult.CONFORMS,
            "actual_maturity": "4",
            "justification": "Conforms",
            "examination_notes": "Examined",
            "intent": "submit",
            **_test_formset_post_data(a),
            **_objective_post_data(a),
        },
        follow=True,
    )
    a.refresh_from_db()
    approve_assessment(a, reviewer, notes="Approved for report")

    web_owner = _web(owner)
    resp = web_owner.post(
        reverse("compliance:report-request", args=[env["program"].pk]),
        {"campaign": str(campaign.pk), "format": "BOTH"},
        follow=True,
    )
    assert resp.status_code == 200
    csv_report = ComplianceReport.objects.get(program=env["program"], format=ReportFormat.CSV)
    pdf_report = ComplianceReport.objects.get(program=env["program"], format=ReportFormat.PDF)

    generate_report(csv_report)
    generate_report(pdf_report)
    csv_report.refresh_from_db()
    pdf_report.refresh_from_db()
    assert csv_report.status == ReportStatus.READY
    assert pdf_report.status == ReportStatus.READY
    assert len(csv_report.sha256) == 64
    assert len(pdf_report.sha256) == 64

    # RTA request via web + generate
    rta_resp = web_owner.post(reverse("compliance:assessment-rta", args=[a.pk]), follow=True)
    assert rta_resp.status_code == 200
    rta_report = (
        ComplianceReport.objects.filter(program=env["program"], format=ReportFormat.PDF)
        .exclude(pk=pdf_report.pk)
        .get()
    )
    generate_report(rta_report)
    rta_report.refresh_from_db()
    assert rta_report.status == ReportStatus.READY
    assert rta_report.snapshot.get("rta") is True

    # Download CSV via web
    dl_csv = web_owner.get(reverse("compliance:report-download", args=[csv_report.pk]))
    assert dl_csv.status_code == 200
    csv_text = b"".join(dl_csv.streaming_content).decode("utf-8")
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert any("GOV-01" in ",".join(row) for row in rows)

    # Download PDF & RTA via API
    api = _api(owner)
    dl_pdf = api.get(f"/api/v1/management/compliance/reports/{pdf_report.pk}/download/")
    assert dl_pdf.status_code == 200
    assert b"".join(dl_pdf.streaming_content).startswith(b"%PDF-")

    dl_rta = api.get(f"/api/v1/management/compliance/reports/{rta_report.pk}/download/")
    assert dl_rta.status_code == 200
    assert b"".join(dl_rta.streaming_content).startswith(b"%PDF-")

    assert AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(csv_report.pk)).exists()
    assert AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(pdf_report.pk)).exists()


@pytest.mark.django_db
def test_f8_api_finding_workflow_dispositions_actions_and_worklists(tmp_path, settings):
    """End-to-end REST API workflow for findings, dispositions, actions, responses, and worklists."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("API8", "API Feature 8 Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=rev, with_test=False)
    risk = _make_risk(unit, owner)
    today = timezone.localdate()

    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="API-AUD-01",
        title="API External Audit",
        audit_firm="Audit Corp",
        scope="Controls",
        starts_on=today - timedelta(days=5),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=rev,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="API-RPT-01",
        title="Report 1",
        issuer="Audit Corp",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file=_pdf_upload("api_rpt.pdf"),
        original_name="api_rpt.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="a" * 64,
        registered_by=rev,
    )

    api_rev = _api(rev)
    api_owner = _api(owner)

    create_resp = api_rev.post(
        f"/api/v1/management/compliance/audit-reports/{report.pk}/findings/",
        {
            "reference": "F-API-1",
            "title": "API External Finding",
            "description": "Gap in log retention",
            "recommendation": "Retain logs 365 days",
            "severity": FindingSeverity.MEDIUM,
            "owner": owner.pk,
            "response_due_date": (today + timedelta(days=10)).isoformat(),
            "remediation_due_date": (today + timedelta(days=30)).isoformat(),
        },
        format="multipart",
    )
    assert create_resp.status_code == 201
    finding = ComplianceFinding.objects.get(pk=create_resp.data["id"])
    finding.related_controls.add(env["control"])
    finding.risks.add(risk)

    # Check tracking worklist API includes pending finding
    track = api_owner.get("/api/v1/management/compliance/tracking/")
    assert track.status_code == 200
    assert any(
        str(finding.pk) in item["url"] or item["reference"] == "F-API-1" for item in track.data["results"]
    )

    # Decide disposition via API
    disp_resp = api_owner.post(
        f"/api/v1/management/compliance/finding-dispositions/{finding.pk}/decide/",
        {
            "decision": "CORRECT",
            "rationale": "Update retention policy",
            "severity": FindingSeverity.MEDIUM,
            "title": "Configure 365-day log retention",
            "description": "Update SIEM retention settings",
            "owner": str(owner.pk),
            "due_date": (today + timedelta(days=20)).isoformat(),
        },
        format="json",
    )
    assert disp_resp.status_code == 200
    action = finding.actions.get()

    # Start action -> upload evidence -> complete action via API
    assert api_owner.post(f"/api/v1/management/compliance/actions/{action.pk}/start/").status_code == 200
    ev_resp = api_owner.post(
        "/api/v1/management/compliance/evidence/",
        {
            "title": "SIEM Retention Config",
            "finding_action": str(action.pk),
            "file": _txt_upload("siem.txt"),
        },
        format="multipart",
    )
    assert ev_resp.status_code == 201
    comp_resp = api_owner.post(
        f"/api/v1/management/compliance/actions/{action.pk}/complete/",
        {"completion_notes": "SIEM configured to 365 days"},
        format="json",
    )
    assert comp_resp.status_code == 200

    # Submit, approve, send response via API
    resp_sub = api_owner.post(
        f"/api/v1/management/compliance/findings/{finding.pk}/respond/",
        {"response_text": "Retention updated to 365 days.", "semver": "1.0.0"},
        format="json",
    )
    assert resp_sub.status_code == 201
    fresp_id = resp_sub.data["id"]

    assert (
        api_rev.post(
            f"/api/v1/management/compliance/finding-responses/{fresp_id}/approve/",
            {"notes": "Verified"},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api_rev.post(
            f"/api/v1/management/compliance/finding-responses/{fresp_id}/send/",
            {"delivery_reference": "API-PROTO-9"},
            format="json",
        ).status_code
        == 200
    )

    confirm_correction(finding, rev, result="PASS", notes="Confirmed SIEM retention")
    assert finding_followup(finding)["pending"] is False
    # Decisions endpoint stays responsive
    assert api_owner.get("/api/v1/management/compliance/decisions/").status_code == 200
