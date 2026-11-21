from __future__ import annotations

import io
import uuid
import zipfile
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, TextStringObject
from rest_framework.test import APIClient

from compliance.lifecycle import ProgramArchived
from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlResponsibility,
    ControlTest,
    ExecutionMode,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineKind,
    FindingSeverity,
    ProgramStatus,
    ReportFormat,
    ReportStatus,
    RequirementClass,
    ResponsibilityKind,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.models import (
    TestResult as ComplianceTestResult,
)
from compliance.services.catalog import CatalogParseError, parse_scf_csv
from compliance.services.confirmation import can_confirm_correction, confirm_correction
from compliance.services.dashboard import decision_sources, external_audit_followups
from compliance.services.diligences import (
    close_external_audit_engagement,
    create_external_audit_diligence,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.dispositions import create_pending, decide_disposition
from compliance.services.evidence import create_evidence, delete_evidence, reuse_evidence
from compliance.services.findings import (
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    finding_next_action,
    reassign_finding,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.followup import (
    finding_followup,
    pending_followup_q,
    reconcile_verification_tasks,
    with_followup,
)
from compliance.services.journey import finding_guidance
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    apply_baseline_defaults,
    archive_program,
    create_next_baseline,
    rebuild_baseline_controls,
    schedule_baseline_controls,
)
from compliance.services.reports import create_rta, generate_report
from compliance.services.workflow import (
    approve_assessment,
    assessment_submission_issues,
    close_campaign_with_open_items,
    decide_exception,
    reassign_assessment_reviewer,
    request_exception,
    return_assessment,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.holders import assign, holder_for, holder_label, unassigned
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    Holder,
    JobPosition,
    JobPositionKind,
    Notification,
    OrganizationUnit,
    Position,
    Role,
    RoleAssignment,
)
from core.permissions import action_capability_candidates
from core.positions import save_position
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
    Service,
    ServiceType,
)
from governance.services import pdca
from work.models import Task, TaskStatus

# ---------------------------------------------------------------------------
# Self-contained local factories & helpers (opaque-box isolation)
# ---------------------------------------------------------------------------


def _uid(prefix: str = "t2") -> str:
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
    is_active: bool = True,
):
    user = get_user_model().objects.create_user(
        username=username or _uid("user"),
        password="test-password-123",
        first_name="Test",
        last_name="User",
        is_active=is_active,
    )
    if role is not None:
        RoleAssignment.objects.create(user=user, role=role, unit=unit)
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


def _pdf_bytes(title: str = "Doc") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": title})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _pdf_with_js_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
        {
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert(1);"),
        }
    )
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _pdf_upload(name: str = "evidence.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, _pdf_bytes(), content_type="application/pdf")


def _txt_upload(name: str = "evidence.txt", body: str = "Valid evidence\n") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, body.encode("utf-8"), content_type="text/plain")


def _authorize_baseline_planning(baseline: BaselineRevision) -> None:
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
        name="Board",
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
        title="Plan",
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
        ict_organization="IT",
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
        title="Objective",
        description="Description",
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
        description="Tactical",
        owner=planner,
    )
    operational = PlanningOperationalObjective.objects.create(
        plan_revision=revision,
        tactical_objective=tactical,
        code="OP1",
        title="Operational",
        description="Operational",
        owner=planner,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=revision,
        operational_objective=operational,
        code="GOAL1",
        title="Goal",
        description="Goal",
        target_description="Verified",
        target_date=end,
        owner=planner,
    )
    sol_unit = unit or _make_unit(name="Planning Sol Unit")
    solution = PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL1",
        title="Solution",
        description="Solution",
        owner=planner,
        unit=sol_unit,
        analysis_reason="Compliance",
    )
    solution.goals.add(goal)
    option = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Opt",
        approach="REUSE",
        description="Desc",
        expected_benefit="Ben",
        risks="Low",
        assumptions="Std",
        person_days=5,
    )
    solution.selected_option = option
    solution.state = "SELECTED"
    solution.save()
    action = PlanningAction.objects.create(
        solution=solution,
        execution_scope="Compliance",
        plan_revision=revision,
        operational_objective=operational,
        goal=goal,
        code="ACT1",
        title="Execute",
        description="Execute",
        owner=planner,
        planned_start=start,
        planned_end=end,
    )
    PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="Scope",
        expected_result="Result",
        verification_method="Review",
        resources="Team",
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
        title="Compliance Risk",
        description="Risk desc",
        category=category,
        unit=unit,
        owner=owner,
        probability=4,
        impact=4,
        residual_probability=3,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Remediate",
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
    control_code: str = "GOV-01",
    with_test: bool = False,
):
    unit = unit or _make_unit(name="Unit")
    inst_mgr = _make_user(_uid("imgr"), role=Role.GOVERNANCE_MANAGER)
    owner = owner or _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = reviewer or _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    release = _builtin_release()
    control = SCFControl.objects.get(release=release, code=control_code)

    inst_prog = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Institutional")
    inst_base = BaselineRevision.objects.create(
        program=inst_prog, release=release, revision=1, created_by=inst_mgr
    )
    BaselineDirectControl.objects.create(baseline=inst_base, control=control)
    rebuild_baseline_controls(inst_base)
    apply_baseline_defaults(
        inst_base,
        inst_mgr,
        owner=inst_mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence=ControlCadence.ANNUAL,
    )
    _authorize_baseline_planning(inst_base)
    activate_baseline(inst_base, inst_mgr)

    prog = ComplianceProgram.objects.create(
        code=_uid("UNIT").upper(), name="Unit Program", unit=unit, parent=inst_prog
    )
    base = BaselineRevision.objects.create(
        program=prog, release=release, parent_revision=inst_base, revision=1, created_by=owner
    )
    rebuild_baseline_controls(base)
    pc = base.controls.get(control=control)
    pc.owner = owner
    pc.default_reviewer = reviewer
    pc.target_maturity = 3
    pc.cadence = ControlCadence.ANNUAL
    pc.execution_mode = ExecutionMode.LOCAL
    pc.save()

    test = None
    if with_test:
        test = ControlTest.objects.create(
            program_control=pc,
            name="Test 1",
            objective="Obj",
            procedure="Proc",
            expected_result="Exp",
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
        review_revision(rev, reviewer, approve=True, notes="Approved")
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


def _complete_objectives(assessment: ControlAssessment, *, result: str = "MET") -> None:
    assessment.objective_results = [
        {
            "code": obj["code"],
            "result": result,
            "notes": "Verified",
            "methods": ["EXAMINE"],
            "test_executions": [],
        }
        for obj in assessment.snapshot.get("assessment_objectives", [])
    ]
    assessment.save()


def _assert_post_refused(resp) -> None:
    if resp.status_code == 403:
        return
    assert resp.status_code == 302
    messages = list(get_messages(resp.wsgi_request))
    client = getattr(resp, "client", None)
    if client is not None:
        client.cookies.pop("messages", None)
    session = getattr(resp.wsgi_request, "session", None)
    if session is not None and "_messages" in session:
        session.pop("_messages", None)
        session.save()
    assert any(m.level_tag == "error" for m in messages)


# ===========================================================================
# FEATURE #6: Boundary, Corner & Negative Tests (7 Tests)
# ===========================================================================


@pytest.mark.django_db
def test_t2_f6_immutable_scf_catalog_and_parse_scf_csv_rejections():
    """Built-in SCF 2026.3 catalog immutability and parse_scf_csv rejection boundaries."""
    release = _builtin_release()
    ctrl = SCFControl.objects.get(release=release, code="GOV-01")
    erl = ctrl.evidence_requests.first()
    assert erl is not None

    with pytest.raises(ValidationError):
        release.source_name = "Tampered"
        release.save()

    with pytest.raises(ValidationError):
        ctrl.delete()

    with pytest.raises(ValidationError):
        erl.controls.remove(ctrl)

    # Non-UTF-8 bytes
    with pytest.raises(CatalogParseError):
        parse_scf_csv(b"\xff\xfe\x00\x01")

    # NUL byte
    with pytest.raises(CatalogParseError):
        parse_scf_csv(b"col1,col2\x00\n")

    # Too few columns (<24)
    with pytest.raises(CatalogParseError):
        parse_scf_csv(b"SCF Domain,SCF #,SCF Control\nGovernance,GOV-01,Title\n")

    # Missing required column / errata / duplicate code / invalid weight / missing parent
    # Build minimal 24-column header matching SCF CSV schema
    headers = [
        "SCF Domain",
        "SCF Identifier",
        "SCF Control",
        "Secure Controls Framework (SCF)\nControl Description",
        "SCF Control Question",
        "Relative Control Weighting",
        "Control Cadence",
        "PPTDF\nApplicability",
        "NIST CSF\nFunction",
        "SCRM\nFocus",
        "Possible Solutions & Considerations",
        "C|P-CMM 0",
        "C|P-CMM 1",
        "C|P-CMM 2",
        "C|P-CMM 3",
        "C|P-CMM 4",
        "C|P-CMM 5",
        "SCF\nControl\nMaturity",
        "NIST\n800-53\nrev5",
        "ISO\n27001\n2022",
        "Errata\n2026.3",
        "Evidence Request List (ERL) #",
        "Risk\nRef",
        "Threat\nRef",
    ]
    header_line = ",".join(f'"{h}"' for h in headers)
    bad_weight_row = ",".join(
        [
            '"Governance"',
            '"GOV-01"',
            '"Title"',
            '"Desc"',
            '"Question?"',
            '"11"',
            '"Annual"',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
            '""',
        ]
    )
    with pytest.raises(CatalogParseError):
        parse_scf_csv(f"{header_line}\n{bad_weight_row}\n".encode())

    dup_row = bad_weight_row.replace('"11"', '"5"')
    with pytest.raises(CatalogParseError):
        parse_scf_csv(f"{header_line}\n{dup_row}\n{dup_row}\n".encode())

    missing_parent_row = dup_row.replace('"GOV-01"', '"GOV-01.1"')
    with pytest.raises(CatalogParseError):
        parse_scf_csv(f"{header_line}\n{missing_parent_row}\n".encode())


@pytest.mark.django_db
def test_t2_f6_program_scope_inheritance_and_duplicate_code_constraints():
    """Program scope/inheritance rules, duplicate code normalization, and concurrent draft lock."""
    unit1 = _make_unit("U1", "Unit 1")
    unit2 = _make_unit("U2", "Unit 2")
    mgr = _make_user(role=Role.GOVERNANCE_MANAGER)
    release = _builtin_release()

    inst = ComplianceProgram.objects.create(code="INST", name="Institutional")
    BaselineRevision.objects.create(program=inst, release=release, revision=1, created_by=mgr)
    child = ComplianceProgram.objects.create(code="CHILD", name="Child", unit=unit1, parent=inst)

    # Duplicate normalized institutional code
    with pytest.raises(ValidationError):
        dup = ComplianceProgram(code=" inst ", name="Duplicate")
        dup.full_clean()

    # Unit program without parent
    with pytest.raises(ValidationError):
        orphan = ComplianceProgram(code="ORPHAN", name="Orphan", unit=unit1, parent=None)
        orphan.full_clean()

    # Institutional program with parent
    with pytest.raises(ValidationError):
        bad_inst = ComplianceProgram(code="BADINST", name="Bad", unit=None, parent=inst)
        bad_inst.full_clean()

    # 3-level nesting disallowed (parent cannot itself be a unit program)
    with pytest.raises(ValidationError):
        grandchild = ComplianceProgram(code="GRAND", name="Grand", unit=unit2, parent=child)
        grandchild.full_clean()

    # Cannot change unit/parent once a baseline exists
    with pytest.raises(ValidationError):
        inst.unit = unit1
        inst.full_clean()

    # Concurrent second DRAFT baseline refused
    with pytest.raises(ValidationError):
        create_next_baseline(inst, release, mgr)


@pytest.mark.django_db
def test_t2_f6_active_and_superseded_baseline_lifecycle_locks():
    """Active/superseded baseline lifecycle locks on fields, components, M2Ms, and RASCI."""
    env = _setup_active_unit_program(with_test=True)
    prog = env["program"]
    rev1 = env["baseline"]
    pc1 = env["pc"]
    owner = env["owner"]
    release = _builtin_release()
    c2 = SCFControl.objects.get(release=release, code="GOV-02")

    web = _web(owner)
    api = _api(owner)

    # Web/API mutations on ACTIVE baseline rejected
    direct_count = BaselineDirectControl.objects.filter(baseline=rev1).count()
    resp_count = ControlResponsibility.objects.filter(program_control=pc1).count()
    _assert_post_refused(
        web.post(
            reverse("compliance:program-control-edit", args=[pc1.pk]),
            {
                "owner": str(owner.pk),
                "target_maturity": "5",
                "cadence": ControlCadence.MONTHLY,
                "execution_mode": ExecutionMode.LOCAL,
            },
        )
    )
    _assert_post_refused(
        web.post(
            reverse("compliance:baseline-add-direct", args=[rev1.pk]),
            {"control": str(c2.pk), "rationale": "Should fail"},
        )
    )
    _assert_post_refused(
        web.post(
            reverse("compliance:control-responsibility-add", args=[pc1.pk]),
            {"user": str(owner.pk), "responsibility": ResponsibilityKind.CONSULTED},
        )
    )
    pc1.refresh_from_db()
    assert pc1.target_maturity == 3
    assert BaselineDirectControl.objects.filter(baseline=rev1).count() == direct_count
    assert ControlResponsibility.objects.filter(program_control=pc1).count() == resp_count
    assert (
        api.patch(
            f"/api/v1/management/compliance/program-controls/{pc1.pk}/",
            {"target_maturity": 5},
            format="json",
        ).status_code
        == 400
    )

    # Model-level locks on ACTIVE baseline
    with pytest.raises(ValidationError):
        rev1.notes = "Changed"
        rev1.save()
    with pytest.raises(ValidationError):
        rev1.delete()
    with pytest.raises(ValidationError):
        pc1.target_maturity = 5
        pc1.save()
    with pytest.raises(ValidationError):
        BaselineDirectControl.objects.create(baseline=rev1, control=c2)
    with pytest.raises(ValidationError):
        ControlResponsibility.objects.create(
            program_control=pc1, user=owner, responsibility=ResponsibilityKind.INFORMED
        )

    svc = Service.objects.create(
        name="Service",
        service_type=ServiceType.TECHNICAL,
        description="Desc",
        unit=env["unit"],
        owner=owner,
    )
    with pytest.raises(ValidationError):
        with transaction.atomic():
            pc1.services.add(svc)

    # Scheduling next_due on ACTIVE baseline remains intentionally permitted
    count = schedule_baseline_controls(rev1, owner, first_due=timezone.localdate() + timedelta(days=5))
    assert count >= 1

    # Upgrade to rev2 so rev1 becomes SUPERSEDED, then verify rev1 test creation blocked
    rev2, _ = create_next_baseline(prog, release, owner, parent_revision=env["inst_baseline"])
    _authorize_baseline_planning(rev2)
    activate_baseline(rev2, owner)
    rev1.refresh_from_db()
    assert rev1.state == BaselineState.SUPERSEDED
    test_count = pc1.tests.count()
    _assert_post_refused(
        web.post(
            reverse("compliance:control-test-create", args=[pc1.pk]),
            {"name": "New test", "objective": "O", "procedure": "P", "expected_result": "E"},
        )
    )
    assert pc1.tests.count() == test_count


@pytest.mark.django_db
def test_t2_f6_program_archival_readonly_lock_and_report_exception(tmp_path, settings):
    """Program archival locks mutations (403 / ProgramArchived) while allowing reads & reports."""
    settings.MEDIA_ROOT = str(tmp_path)
    env = _setup_active_unit_program(with_test=False)
    prog = env["program"]
    owner = env["owner"]

    with pytest.raises(ValidationError):
        archive_program(prog, owner, reason="   ")

    archive_program(prog, owner, reason="System decommissioned")
    prog.refresh_from_db()
    assert prog.status == ProgramStatus.ARCHIVED

    web = _web(owner)
    assert web.get(reverse("compliance:program-detail", args=[prog.pk]), follow=True).status_code == 200
    _assert_post_refused(
        web.post(
            reverse("compliance:program-edit", args=[prog.pk]),
            {
                "code": prog.code,
                "name": "Renamed",
                "unit": str(env["unit"].pk),
                "parent": str(env["inst_program"].pk),
            },
        )
    )
    _assert_post_refused(web.post(reverse("compliance:baseline-create", args=[prog.pk])))
    _assert_post_refused(web.post(reverse("compliance:campaign-create", args=[prog.pk])))
    _assert_post_refused(web.post(reverse("compliance:program-archive", args=[prog.pk]), {"reason": "Again"}))

    with pytest.raises(ProgramArchived):
        create_next_baseline(prog, _builtin_release(), owner, parent_revision=env["inst_baseline"])

    # Derived ComplianceReport generation still succeeds for archived program
    report = ComplianceReport.objects.create(program=prog, format=ReportFormat.CSV, requested_by=owner)
    generate_report(report)
    report.refresh_from_db()
    assert report.status == ReportStatus.READY


@pytest.mark.django_db
def test_t2_f6_baseline_activation_gate_rejections():
    """Baseline activation rejects empty, missing planning, unapproved normative, unset fields, SoD, pending exc."""
    unit = _make_unit("GATE", "Gate Unit")
    mgr = _make_user(_uid("mgr"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    release = _builtin_release()
    ctrl = SCFControl.objects.get(release=release, code="GOV-01")

    # Institutional parent for exception test later
    inst_mgr = _make_user(_uid("imgr"), role=Role.GOVERNANCE_MANAGER)
    inst = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Inst")
    inst_b = BaselineRevision.objects.create(program=inst, release=release, revision=1, created_by=inst_mgr)
    BaselineDirectControl.objects.create(baseline=inst_b, control=ctrl)
    rebuild_baseline_controls(inst_b)
    apply_baseline_defaults(
        inst_b,
        inst_mgr,
        owner=inst_mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence=ControlCadence.ANNUAL,
    )
    _authorize_baseline_planning(inst_b)
    activate_baseline(inst_b, inst_mgr)

    prog = ComplianceProgram.objects.create(code=_uid("UP").upper(), name="Unit P", unit=unit, parent=inst)
    # 1. Empty baseline (0 controls)
    empty_prog = ComplianceProgram.objects.create(code=_uid("EMP").upper(), name="Empty")
    empty_b = BaselineRevision.objects.create(
        program=empty_prog, release=release, revision=1, created_by=inst_mgr
    )
    _authorize_baseline_planning(empty_b)
    with pytest.raises(ValidationError):
        activate_baseline(empty_b, inst_mgr)

    # 2. Unapproved normative or LAW marked DSR
    draft_doc = GuidingDocument.objects.create(
        code=_uid("DOC").upper(), kind=GuidingDocumentKind.LAW, owner=inst_mgr
    )
    draft_rev = GuidingDocumentRevision.objects.create(
        document=draft_doc,
        revision=1,
        state=GuidingDocumentRevisionState.DRAFT,
        title="Draft Law",
        summary="Draft law summary",
        issuer="Presidency",
        reference="DRAFT-LAW-01",
        source_kind="LINK",
        url="https://example.gov/draft-law",
        catalog_release=release,
        content_hash="d" * 64,
        created_by=inst_mgr,
    )
    draft_rev.controls.add(ctrl)
    with pytest.raises(ValidationError):
        snap = BaselineRequirementSnapshot(
            baseline=empty_b,
            source_revision=draft_rev,
            source_type="NORMATIVE",
            classification=RequirementClass.MCR,
            title="Draft Law",
            starts_on=timezone.localdate(),
            ends_on=timezone.localdate() + timedelta(days=30),
        )
        snap.full_clean()

    # 3. Missing owner / maturity / cadence / RASCI A
    base = BaselineRevision.objects.create(
        program=prog, release=release, parent_revision=inst_b, revision=1, created_by=mgr
    )
    rebuild_baseline_controls(base)
    pc = base.controls.get(control=ctrl)
    with pytest.raises(ValidationError):
        activate_baseline(base, mgr)

    # 4. Holder SoD (owner_holder == default_reviewer_holder)
    dual = _make_user(_uid("dual"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=dual, role=Role.COMPLIANCE_MANAGER, unit=unit)
    same_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)
    pc.owner = None
    pc.owner_holder = same_holder
    pc.default_reviewer = None
    pc.default_reviewer_holder = same_holder
    pc.target_maturity = 3
    pc.cadence = ControlCadence.ANNUAL
    with pytest.raises(ValidationError):
        pc.full_clean()

    # Set valid owner & reviewer, but omit PlanningManagementCommitment -> fails planning gate
    pc.owner = mgr
    pc.owner_holder = None
    pc.default_reviewer = rev
    pc.default_reviewer_holder = None
    pc.save()
    with pytest.raises(ValidationError):
        activate_baseline(base, mgr)

    # Add planning, but add pending ControlException -> blocks activation
    _authorize_baseline_planning(base)
    request_exception(
        pc,
        mgr,
        justification="Pending waiver",
        compensating_controls="Compensating",
        valid_until=timezone.localdate() + timedelta(days=20),
    )
    with pytest.raises(ValidationError):
        activate_baseline(base, mgr)
    base.refresh_from_db()
    assert base.state == BaselineState.DRAFT


@pytest.mark.django_db
def test_t2_f6_exception_eligibility_renewal_window_and_self_decision_sod():
    """Exception eligibility (inherited DSR only), valid_until, 30d renewal window, and self-decision SoD."""
    unit = _make_unit("EXC", "Exception Unit")
    unit_mgr = _make_user(_uid("umgr"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    unit_only_rev = _make_user(_uid("urev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    dual_req = _make_user(_uid("dual"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=dual_req, role=Role.COMPLIANCE_MANAGER, unit=None)
    global_rev = _make_user(_uid("grev"), role=Role.COMPLIANCE_MANAGER, unit=None)

    env = _setup_active_unit_program(unit=unit, owner=unit_mgr, reviewer=unit_only_rev, with_test=False)
    prog = env["program"]
    release = _builtin_release()
    c_mcr = SCFControl.objects.get(release=release, code="GOV-02")
    c_local = SCFControl.objects.get(release=release, code="GOV-03")
    today = timezone.localdate()

    # Add an MCR normative and a non-inherited direct DSR in draft rev 2
    inst_mgr = _make_user(_uid("imgr"), role=Role.GOVERNANCE_MANAGER)
    doc = GuidingDocument.objects.create(code=_uid("L").upper(), kind=GuidingDocumentKind.LAW, owner=inst_mgr)
    doc_rev = GuidingDocumentRevision.objects.create(
        document=doc,
        revision=1,
        state=GuidingDocumentRevisionState.DRAFT,
        title="Mandatory Law",
        summary="Mandatory law summary",
        issuer="Presidency",
        reference="LAW-2026-01",
        source_kind="LINK",
        url="https://example.gov/law-2026-01",
        effective_from=today - timedelta(days=5),
        effective_to=today + timedelta(days=365),
        catalog_release=release,
        content_hash="b" * 64,
        created_by=inst_mgr,
    )
    doc_rev.controls.add(c_mcr)
    GuidingDocumentRevision.objects.filter(pk=doc_rev.pk).update(
        state=GuidingDocumentRevisionState.APPROVED,
        approved_by=inst_mgr,
        approved_at=timezone.now(),
        content_hash="b" * 64,
    )
    doc_rev.refresh_from_db()

    rev2, _ = create_next_baseline(prog, release, unit_mgr, parent_revision=env["inst_baseline"])
    add_normative_requirement(
        rev2,
        doc_rev,
        classification=RequirementClass.MCR,
        rationale="Legal",
    )
    BaselineDirectControl.objects.create(baseline=rev2, control=c_local)
    rebuild_baseline_controls(rev2)
    for pc in rev2.controls.all():
        pc.owner = unit_mgr
        pc.default_reviewer = unit_only_rev
        pc.target_maturity = 3
        pc.cadence = ControlCadence.ANNUAL
        pc.execution_mode = ExecutionMode.LOCAL
        pc.save()
    _authorize_baseline_planning(rev2)
    activate_baseline(rev2, unit_mgr)

    pc_dsr_inherited = rev2.controls.get(control=env["control"])
    pc_mcr = rev2.controls.get(control=c_mcr)
    pc_non_inh = rev2.controls.get(control=c_local)

    # MCR and non-inherited controls cannot request exceptions
    with pytest.raises(ValidationError):
        request_exception(
            pc_mcr,
            unit_mgr,
            justification="X",
            compensating_controls="Y",
            valid_until=today + timedelta(days=10),
        )
    with pytest.raises(ValidationError):
        request_exception(
            pc_non_inh,
            unit_mgr,
            justification="X",
            compensating_controls="Y",
            valid_until=today + timedelta(days=10),
        )

    # valid_until <= today rejected
    with pytest.raises(ValidationError):
        request_exception(
            pc_dsr_inherited, unit_mgr, justification="X", compensating_controls="Y", valid_until=today
        )

    # Self-decision SoD rejected even for global COMPLIANCE_MANAGER
    exc = request_exception(
        pc_dsr_inherited,
        dual_req,
        justification="Need grace period",
        compensating_controls="Manual check",
        valid_until=today + timedelta(days=45),
    )
    with pytest.raises(ValidationError):
        decide_exception(exc, dual_req, approve=True, notes="Self-approve")

    # Unit-scoped COMPLIANCE_MANAGER cannot decide exceptions via web (requires global)
    assert (
        _web(unit_only_rev)
        .post(
            reverse("compliance:exception-decide", kwargs={"pk": exc.pk, "decision": "approve"}),
            {"notes": "Nope"},
        )
        .status_code
        == 403
    )

    # Approve via global reviewer, then early renewal (>30 days remaining) rejected
    decide_exception(exc, global_rev, approve=True, notes="Approved")
    with pytest.raises(ValidationError):
        request_exception(
            pc_dsr_inherited,
            unit_mgr,
            justification="Too early",
            compensating_controls="Manual check",
            valid_until=today + timedelta(days=90),
        )


@pytest.mark.django_db
def test_t2_f6_catalog_program_baseline_rbac_boundaries():
    """RBAC boundaries for VIEWER, AUDITOR, COMPLIANCE_EXECUTOR, and out-of-unit manager."""
    unit_a = _make_unit("UA", "Unit A")
    unit_b = _make_unit("UB", "Unit B")
    env = _setup_active_unit_program(unit=unit_a, with_test=False)
    prog = env["program"]
    release = _builtin_release()

    no_role = _make_user(_uid("norole"))
    viewer = _make_user(_uid("viewer"), role=Role.VIEWER)
    auditor = _make_user(_uid("auditor"), role=Role.AUDITOR)
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit_a)
    mgr_b = _make_user(_uid("mgrb"), role=Role.GOVERNANCE_MANAGER, unit=unit_b)

    assert _web(no_role).get(reverse("compliance:catalog-list"), follow=True).status_code == 403
    assert _web(no_role).get(reverse("compliance:program-list"), follow=True).status_code == 403
    assert _web(viewer).get(reverse("compliance:program-list"), follow=True).status_code == 200

    for actor in (viewer, auditor, executor):
        w = _web(actor)
        assert w.post(reverse("compliance:program-create"), {"code": "X", "name": "X"}).status_code == 403
        assert w.post(
            reverse("compliance:baseline-create", args=[prog.pk]), {"release": str(release.pk)}
        ).status_code in {403, 404}
        act_resp = w.post(reverse("compliance:baseline-activate", args=[env["baseline"].pk]))
        if act_resp.status_code == 302:
            _assert_post_refused(act_resp)
        else:
            assert act_resp.status_code in {403, 404}
        arch_resp = w.post(reverse("compliance:program-archive", args=[prog.pk]), {"reason": "No"})
        if arch_resp.status_code == 302:
            _assert_post_refused(arch_resp)
        else:
            assert arch_resp.status_code in {403, 404}

    # Out-of-unit manager cannot mutate Unit A program/baseline
    w_b = _web(mgr_b)
    assert w_b.post(
        reverse("compliance:baseline-create", args=[prog.pk]), {"release": str(release.pk)}
    ).status_code in {403, 404}
    assert w_b.post(
        reverse("compliance:program-archive", args=[prog.pk]), {"reason": "Out of scope"}
    ).status_code in {403, 404}


# ===========================================================================
# FEATURE #7: Boundary, Corner & Negative Tests (7 Tests)
# ===========================================================================


@pytest.mark.django_db
def test_t2_f7_schedule_compliance_work_role_holder_sod_enforcement():
    """Bug #13 contract: schedule_compliance_work() enforces SoD when executor_holder == reviewer_holder."""
    unit = _make_unit("SOD13", "SoD Bug 13 Unit")
    mgr = _make_user(_uid("mgr"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev_user = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    shared_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)

    release = _builtin_release()
    ctrl = SCFControl.objects.get(release=release, code="GOV-01")
    inst_mgr = _make_user(_uid("imgr"), role=Role.GOVERNANCE_MANAGER)
    inst = ComplianceProgram.objects.create(code=_uid("INST").upper(), name="Inst")
    inst_b = BaselineRevision.objects.create(program=inst, release=release, revision=1, created_by=inst_mgr)
    BaselineDirectControl.objects.create(baseline=inst_b, control=ctrl)
    rebuild_baseline_controls(inst_b)
    apply_baseline_defaults(
        inst_b,
        inst_mgr,
        owner=inst_mgr,
        target_maturity=3,
        execution_mode=ExecutionMode.LOCAL,
        cadence=ControlCadence.ANNUAL,
    )
    _authorize_baseline_planning(inst_b)
    activate_baseline(inst_b, inst_mgr)

    prog = ComplianceProgram.objects.create(code=_uid("P13").upper(), name="P13", unit=unit, parent=inst)
    base = BaselineRevision.objects.create(
        program=prog, release=release, parent_revision=inst_b, revision=1, created_by=mgr
    )
    rebuild_baseline_controls(base)
    pc = base.controls.get(control=ctrl)
    # ProgramControl has direct owner mgr and role-held default_reviewer shared_holder;
    # ControlTest has role-held default_executor shared_holder -> control_readiness yields
    # executor=None, reviewer=None, executor_holder == reviewer_holder == shared_holder!
    pc.owner = mgr
    pc.default_reviewer = None
    pc.default_reviewer_holder = shared_holder
    pc.target_maturity = 3
    pc.cadence = ControlCadence.ANNUAL
    pc.execution_mode = ExecutionMode.LOCAL
    pc.next_due = timezone.localdate()
    pc.save()

    test = ControlTest.objects.create(
        program_control=pc,
        name="Role-held Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor=None,
        default_executor_holder=shared_holder,
        active=True,
    )
    rev = draft_revision(
        test,
        mgr,
        name=test.name,
        objective=test.objective,
        procedure=test.procedure,
        expected_result=test.expected_result,
    )
    submit_revision(rev, mgr, rev_user)
    review_revision(rev, rev_user, approve=True, notes="Approved")

    _authorize_baseline_planning(base)
    activate_baseline(base, mgr)

    schedule_compliance_work()
    assessment = ControlAssessment.objects.get(program_control=pc)
    assert assessment.executor_holder == shared_holder
    assert assessment.reviewer_holder != shared_holder
    assert assessment.reviewer_holder is None and assessment.reviewer is None


@pytest.mark.django_db
def test_t2_f7_assessment_sod_and_reassignment_conflict_boundaries():
    """Assessment SoD & reassignment conflict boundaries for direct users and role holders."""
    unit = _make_unit("ASOD", "Assessment SoD Unit")
    exec1 = _make_user(_uid("exec1"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    rev1 = _make_user(_uid("rev1"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    rev2 = _make_user(_uid("rev2"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    dual_user = _make_user(_uid("dual"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=dual_user, role=Role.COMPLIANCE_MANAGER, unit=unit)

    env = _setup_active_unit_program(unit=unit, executor=exec1, reviewer=rev1, with_test=False)
    today = timezone.localdate()

    # start_campaign refuses identical executor & reviewer (direct user and overlapping role holder)
    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Bad SoD User",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=env["owner"],
            controls=[env["pc"]],
            control_executors={str(env["pc"].pk): dual_user},
            control_reviewers={str(env["pc"].pk): dual_user},
            reviewer=dual_user,
        )

    # Valid campaign, then submit by dual_user -> dual_user cannot self-approve or self-return
    c = start_campaign(
        program=env["program"],
        name="SoD Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): dual_user},
        reviewer=rev1,
    )
    a = c.assessments.get()
    create_evidence(actor=dual_user, program=env["program"], assessment=a, title="Ev", upload=_txt_upload())
    a.result = ConformityResult.CONFORMS
    a.actual_maturity = 3
    a.examination_notes = "Examined"
    _complete_objectives(a)
    submit_assessment(a, dual_user)

    with pytest.raises(ValidationError):
        approve_assessment(a, dual_user, notes="Self approve")
    with pytest.raises(ValidationError):
        return_assessment(a, dual_user, notes="Self return")
    assert _web(dual_user).post(
        reverse("compliance:assessment-review", kwargs={"pk": a.pk, "decision": "approve"}), {"notes": "Self"}
    ).status_code in {200, 403}
    a.refresh_from_db()
    assert a.state == AssessmentState.SUBMITTED

    # Wrong assigned reviewer (rev2) cannot approve when assigned to rev1
    with pytest.raises(ValidationError):
        approve_assessment(a, rev2, notes="Wrong reviewer")

    # Cannot reassign reviewer to current executor
    with pytest.raises(ValidationError):
        reassign_assessment_reviewer(a, env["owner"], dual_user, reason="Conflict")

    # Role-held executor vs reviewer/holder reassignment conflict
    a.state = AssessmentState.RETURNED
    a.save()
    from compliance.services.workflow import cancel_campaign

    cancel_campaign(c, env["owner"], reason="Reset for holder test")

    both_role = AccessRole.objects.create(code="BOTH_GRC_T2", name="Both GRC T2")
    both_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve"),
            }
        )
    )
    both_holder = holder_for(role=both_role, unit=unit)
    RoleAssignment.objects.create(user=dual_user, role=both_role, unit=unit)
    holder_test = ControlTest.objects.create(
        program_control=env["pc"],
        name="Holder SoD Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor_holder=both_holder,
        active=True,
    )
    holder_rev = draft_revision(
        holder_test,
        env["owner"],
        name=holder_test.name,
        objective=holder_test.objective,
        procedure=holder_test.procedure,
        expected_result=holder_test.expected_result,
    )
    submit_revision(holder_rev, env["owner"], rev1)
    review_revision(holder_rev, rev1, approve=True, notes="Approved")

    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Bad SoD Holder",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=env["owner"],
            controls=[env["pc"]],
            control_reviewers={str(env["pc"].pk): dual_user},
            reviewer=dual_user,
        )

    c2 = start_campaign(
        program=env["program"],
        name="Holder Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=env["owner"],
        controls=[env["pc"]],
        reviewer=rev1,
    )
    a2 = c2.assessments.get()
    assert a2.executor is None and a2.executor_holder == both_holder
    with pytest.raises(ValidationError):
        reassign_assessment_reviewer(a2, env["owner"], both_holder, reason="Same holder")
    with pytest.raises(ValidationError):
        reassign_assessment_reviewer(a2, env["owner"], dual_user, reason="Overlapping holder user")


@pytest.mark.django_db
def test_t2_f7_assessment_submission_prerequisite_gates_negative_matrix(tmp_path, settings):
    """Assessment submission prerequisite gate negative matrix keeps state non-SUBMITTED."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("GATE7", "Gate 7 Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=True)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Prereq Gate Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        reviewer=env["reviewer"],
    )
    a = campaign.assessments.get()
    run = a.test_runs.get()

    # 1. No methods & unfinished TestExecution
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)
    assert len(assessment_submission_issues(a)) >= 1

    # 2. All tests skipped and no examination/interview notes
    run.skip_reason = "Environment unavailable"
    run.save()
    a.result = ConformityResult.CONFORMS
    a.actual_maturity = 3
    _complete_objectives(a)
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    # 3. CONFORMS with FAIL test
    run.skip_reason = ""
    run.result = ComplianceTestResult.FAIL
    run.save()
    a.examination_notes = "Examined"
    create_evidence(
        actor=executor,
        program=env["program"],
        assessment=a,
        title="Expired Ev",
        upload=_txt_upload(),
        valid_until=today - timedelta(days=1),
    )
    a.save()
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    # 4. CONFORMS with only expired evidence
    run.result = ComplianceTestResult.PASS
    run.save()
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    # 5. NONCONFORMING with blank justification
    a.result = ConformityResult.NONCONFORMING
    a.justification = ""
    a.save()
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    # 6. NONCONFORMING without risk or valid triage (past risk_triage_due_date)
    a.justification = "Deficiency found"
    a.risk_triage_reason = "Pending triage"
    a.risk_triage_due_date = today - timedelta(days=1)
    a.save()
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    # 7. NOT_APPLICABLE with actual_maturity set
    a.result = ConformityResult.NOT_APPLICABLE
    a.actual_maturity = 2
    a.risk_triage_reason = ""
    a.risk_triage_due_date = None
    a.save()
    with pytest.raises(ValidationError):
        submit_assessment(a, executor)

    a.refresh_from_db()
    assert a.state != AssessmentState.SUBMITTED


@pytest.mark.django_db
def test_t2_f7_evidence_file_security_and_integrity_rejections(tmp_path, settings):
    """Evidence file inspection and integrity rejections persist zero rows."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("EVSEC", "Evidence Sec Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=False)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Evidence Security Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): executor},
        reviewer=env["reviewer"],
    )
    a = campaign.assessments.get()
    api = _api(executor)

    bad_files = [
        SimpleUploadedFile("malware.exe", b"MZ\x90\x00", content_type="application/octet-stream"),
        SimpleUploadedFile("script.sh", b"#!/bin/sh\nrm -rf /\n", content_type="text/plain"),
        SimpleUploadedFile("page.html", b"<html><script>alert(1)</script></html>", content_type="text/html"),
        SimpleUploadedFile("empty.txt", b"", content_type="text/plain"),
        SimpleUploadedFile("spoof.pdf", b"NOT A PDF", content_type="application/pdf"),
        SimpleUploadedFile("active.pdf", _pdf_with_js_bytes(), content_type="application/pdf"),
        SimpleUploadedFile("spoof.png", b"MZ\x90\x00notpng", content_type="image/png"),
        SimpleUploadedFile("nul.txt", b"hello\x00world", content_type="text/plain"),
        SimpleUploadedFile("shebang.txt", b"#!/usr/bin/env python3\n", content_type="text/plain"),
        SimpleUploadedFile("badutf8.txt", b"\xff\xfe\xfd", content_type="text/plain"),
    ]
    # Also malformed office zip without required XML
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("evil.bin", b"payload")
    bad_files.append(
        SimpleUploadedFile(
            "bad.docx",
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    )

    for upload in bad_files:
        with pytest.raises(ValidationError):
            create_evidence(
                actor=executor,
                program=env["program"],
                assessment=a,
                title=f"Bad {upload.name}",
                upload=upload,
            )

    # API upload with spoofed PDF returns 400
    api_resp = api.post(
        "/api/v1/management/compliance/evidence/",
        {
            "title": "Spoofed API PDF",
            "assessment": str(a.pk),
            "file": SimpleUploadedFile("bad.pdf", b"not-a-pdf", content_type="application/pdf"),
        },
        format="multipart",
    )
    assert api_resp.status_code == 400

    # Invalid ERL code rejected
    with pytest.raises(ValidationError):
        create_evidence(
            actor=executor,
            program=env["program"],
            assessment=a,
            title="Bad ERL",
            upload=_txt_upload(),
            erl_code="ERL-NONEXISTENT-999",
        )

    assert a.evidence.count() == 0

    # Reuse from non-approved (DRAFT) assessment rejected; expired evidence reuse rejected
    draft_ev = create_evidence(
        actor=executor,
        program=env["program"],
        assessment=a,
        title="Draft Ev",
        upload=_txt_upload(),
        valid_until=today - timedelta(days=1),
    )
    with pytest.raises(ValidationError):
        reuse_evidence(actor=executor, assessment=a, source=draft_ev)


@pytest.mark.django_db
def test_t2_f7_immutability_and_invalid_state_transitions(tmp_path, settings):
    """Immutability & invalid state transitions on assessments, TestExecutions, Evidence, and close."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("IMM7", "Immutable 7 Unit")
    executor = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    env = _setup_active_unit_program(unit=unit, executor=executor, with_test=True)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="Immutability Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        reviewer=env["reviewer"],
    )
    a = campaign.assessments.get()
    run = a.test_runs.get()

    # close_campaign_with_open_items with 0 approved assessments rejected
    with pytest.raises(ValidationError):
        close_campaign_with_open_items(campaign, env["owner"], reason="Close with zero approved")

    # TestExecution cannot have both result and skip_reason
    with pytest.raises((ValidationError, IntegrityError)):
        run.result = ComplianceTestResult.PASS
        run.skip_reason = "Skipped too"
        run.save()
    run.refresh_from_db()

    # Direct state jump DRAFT -> APPROVED rejected
    with pytest.raises(ValidationError):
        a.state = AssessmentState.APPROVED
        a.save()
    a.refresh_from_db()

    ev = create_evidence(
        actor=executor, program=env["program"], assessment=a, title="Valid", upload=_txt_upload()
    )
    run.result = ComplianceTestResult.PASS
    run.save()
    a.result = ConformityResult.CONFORMS
    a.actual_maturity = 3
    a.examination_notes = "Examined"
    _complete_objectives(a)
    submit_assessment(a, executor)

    # While SUBMITTED: TestExecution & EvidenceArtifact immutable/undeletable
    with pytest.raises(ValidationError):
        run.notes = "Tamper"
        run.save()
    with pytest.raises(ValidationError):
        delete_evidence(actor=executor, evidence=ev)

    approve_assessment(a, env["reviewer"], notes="Approved")
    a.refresh_from_db()
    with pytest.raises(ValidationError):
        a.justification = "Tamper approved"
        a.save()


@pytest.mark.django_db
def test_t2_f7_duplicate_open_control_exclusion_and_campaign_eligibility_boundaries():
    """Duplicate open control exclusion, inverted dates, CENTRAL unit exclusion, and excepted control."""
    unit = _make_unit("ELIG", "Eligibility Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    global_rev = _make_user(_uid("grev"), role=Role.COMPLIANCE_MANAGER)
    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=rev, with_test=False)
    release = _builtin_release()
    c_central = SCFControl.objects.get(release=release, code="GOV-02")
    today = timezone.localdate()

    # Add a CENTRAL control on rev2
    rev2, _ = create_next_baseline(env["program"], release, owner, parent_revision=env["inst_baseline"])
    BaselineDirectControl.objects.create(baseline=rev2, control=c_central)
    rebuild_baseline_controls(rev2)
    pc_local = rev2.controls.get(control=env["control"])
    pc_central = rev2.controls.get(control=c_central)
    for pc, mode in ((pc_local, ExecutionMode.LOCAL), (pc_central, ExecutionMode.CENTRAL)):
        pc.owner = owner
        pc.default_reviewer = rev
        pc.target_maturity = 3
        pc.cadence = ControlCadence.ANNUAL
        pc.execution_mode = mode
        pc.save()
    _authorize_baseline_planning(rev2)
    activate_baseline(rev2, owner)
    env["program"].refresh_from_db()

    # Inverted dates rejected
    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Bad Dates",
            starts_on=today + timedelta(days=5),
            due_date=today,
            actor=owner,
            controls=[pc_local],
        )

    # Unit program selecting only CENTRAL control rejected
    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Central Only",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=owner,
            controls=[pc_central],
        )

    # Start Campaign 1 on pc_local, then Campaign 2 selecting ONLY pc_local is rejected (already open)
    c1 = start_campaign(
        program=env["program"],
        name="Open Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=owner,
        controls=[pc_local],
    )
    assert c1.assessments.filter(program_control=pc_local).exists()
    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Duplicate Open",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=owner,
            controls=[pc_local],
        )

    # Approve effective exception on pc_local after cancelling c1 -> campaign selecting only pc_local rejected
    from compliance.services.workflow import cancel_campaign

    cancel_campaign(c1, owner, reason="Cancelled")
    exc = request_exception(
        pc_local,
        owner,
        justification="Waived",
        compensating_controls="Manual",
        valid_until=today + timedelta(days=20),
    )
    decide_exception(exc, global_rev, approve=True, notes="Approved")
    with pytest.raises(ValidationError):
        start_campaign(
            program=env["program"],
            name="Excepted Only",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=owner,
            controls=[pc_local],
        )


@pytest.mark.django_db
def test_t2_f7_campaign_and_evidence_rbac_and_export_boundaries(tmp_path, settings):
    """Campaign & evidence RBAC boundaries for VIEWER, unassigned executor, and AUDITOR."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RBAC7", "RBAC 7 Unit")
    exec1 = _make_user(_uid("exec1"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    other_exec = _make_user(_uid("exec2"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    viewer = _make_user(_uid("viewer"), role=Role.VIEWER)
    auditor = _make_user(_uid("auditor"), role=Role.AUDITOR)
    env = _setup_active_unit_program(unit=unit, executor=exec1, with_test=False)
    today = timezone.localdate()

    campaign = start_campaign(
        program=env["program"],
        name="RBAC Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=env["owner"],
        controls=[env["pc"]],
        control_executors={str(env["pc"].pk): exec1},
        reviewer=env["reviewer"],
    )
    a = campaign.assessments.get()
    ev = create_evidence(actor=exec1, program=env["program"], assessment=a, title="Ev", upload=_txt_upload())

    no_role = _make_user(_uid("norole"))
    w_norole = _web(no_role)
    assert w_norole.get(reverse("compliance:campaign-list"), follow=True).status_code == 403
    assert w_norole.get(reverse("compliance:assessment-list"), follow=True).status_code == 403
    assert w_norole.get(reverse("compliance:evidence-list"), follow=True).status_code == 403

    w_viewer = _web(viewer)
    assert w_viewer.post(reverse("compliance:campaign-create", args=[env["program"].pk])).status_code == 403

    w_other = _web(other_exec)
    assert w_other.get(reverse("compliance:assessment-execute", args=[a.pk])).status_code == 403
    assert (
        w_other.post(
            reverse("compliance:evidence-upload", args=[a.pk]),
            {"title": "Hijack", "file": _txt_upload()},
        ).status_code
        == 403
    )
    assert w_other.post(reverse("compliance:evidence-remove", args=[ev.pk])).status_code == 403
    _assert_post_refused(w_other.post(reverse("compliance:assessment-submit", args=[a.pk])))
    a.refresh_from_db()
    assert a.state == AssessmentState.DRAFT

    # AUDITOR cannot mutate campaigns or review assessments, and export depends on export capability
    w_aud = _web(auditor)
    assert w_aud.post(reverse("compliance:campaign-create", args=[env["program"].pk])).status_code == 403
    assert (
        w_aud.post(
            reverse("compliance:assessment-review", kwargs={"pk": a.pk, "decision": "approve"}),
            {"notes": "Audit"},
        ).status_code
        == 403
    )
    # AUDITOR has COMPLIANCE_ASSURANCE_READ (read + export); verify VIEWER is denied download
    assert w_viewer.get(reverse("compliance:evidence-download", args=[ev.pk])).status_code == 403


# ===========================================================================
# FEATURE #8: Boundary, Negative & Role-Holder Parity Tests (5 Tests)
# ===========================================================================


@pytest.mark.django_db
def test_t2_f8_role_holder_finding_parity_followup_guidance_dispositions_and_dashboard(tmp_path, settings):
    """Bugs #6, #8, #9, #10, #11 contracts: role-holder-only parity (owner=None, owner_holder=role)."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RH8", "Role Holder 8 Unit")
    other_unit = _make_unit("OTH8", "Other Unit")
    gov_a = _make_user(_uid("gova"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    gov_b = _make_user(_uid("govb"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    other_gov = _make_user(_uid("ogov"), role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    reviewer = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    role_holder = holder_for(role=AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER), unit=unit)

    env = _setup_active_unit_program(unit=unit, owner=gov_a, reviewer=reviewer, with_test=False)
    risk = _make_risk(unit, gov_a)
    today = timezone.localdate()

    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="RH-AUD-01",
        title="Role Holder External Audit",
        audit_firm="External Auditors",
        scope="Governance",
        starts_on=today - timedelta(days=5),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="RH-RPT-01",
        title="Report",
        issuer="External Auditors",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=15),
        file=_pdf_upload("rh_rpt.pdf"),
        original_name="rh_rpt.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="b" * 64,
        registered_by=reviewer,
    )

    # Create external finding with role_holder ONLY (owner=None, owner_holder=role_holder)
    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="RH-F1",
        title="Role-Held External Finding",
        description="Finding description",
        recommendation="Fix it",
        severity=FindingSeverity.HIGH,
        owner=role_holder,
        response_due_date=today + timedelta(days=15),
        remediation_due_date=today + timedelta(days=30),
        related_controls=[env["control"]],
    )
    assert finding.owner is None
    assert finding.owner_holder == role_holder

    # Bug #6: finding_followup must treat role-held owner as "assigned", not "pending"
    assert finding_followup(finding)["owner"] == "assigned"

    # Bug #8: finding_next_action and finding_guidance must NOT stall on Step 1 ("Assign a person responsible")
    next_act = finding_next_action(finding, viewer=gov_a)
    assert next_act["step"] > 1
    guidance = finding_guidance(finding, gov_a)
    assert guidance["step"] > 1
    assert guidance["can_act"] is True

    # Bug #11 (decision_sources): role-held finding must NOT appear in "Assign an owner" queue
    sources = decision_sources(reviewer)
    assign_owner_ids = {
        row["source_object_id"]
        for qs, _field, build in sources
        for item in qs
        for row in [build(item)]
        if "owner" in str(row.get("status", "")).lower() or "assign" in str(row.get("status", "")).lower()
    }
    assert str(finding.pk) not in assign_owner_ids

    # Bug #11 (external_audit_followups): responsible must contain non-empty holder_label
    followups = external_audit_followups(engagement)
    ext_rows = [
        r
        for r in followups
        if r.get("title") == finding.display_title and "#finding-response" in r.get("url", "")
    ]
    assert ext_rows
    assert ext_rows[0]["responsible"] == holder_label(finding, "owner")
    assert ext_rows[0]["responsible"] != ""

    # Bug #9 (dispositions.refresh_pending): reassigning a PENDING-disposition finding to role_holder keeps/creates Task
    finding2 = create_external_finding(
        report=report,
        actor=reviewer,
        reference="RH-F2",
        title="Reassigned Role-Held Finding",
        description="Desc",
        severity=FindingSeverity.MEDIUM,
        owner=gov_a,
        response_due_date=today + timedelta(days=15),
        remediation_due_date=today + timedelta(days=30),
        related_controls=[env["control"]],
    )
    create_pending(finding2, reviewer)
    reassign_finding(finding2, reviewer, role_holder, reason="Hand off to governance role")
    disp_tasks = Task.objects.filter(
        source_type="compliance.findingdisposition",
        source_object_id=str(finding2.disposition.pk),
    ).exclude(status=TaskStatus.DONE)
    assert disp_tasks.exists()
    assert disp_tasks.first().required_role_id == Role.GOVERNANCE_MANAGER
    assert disp_tasks.first().unit_id == unit.pk

    # Bug #10 (send_finding_response): notifies ALL active role holders in unit (gov_a, gov_b) and NOT other_gov
    finding.risks.add(risk)
    fresp = submit_finding_response(finding, gov_a, response_text="Action plan submitted")
    review_finding_response(fresp, reviewer, approve=True, notes="Approved")
    Notification.objects.filter(dedup_key__startswith=f"compliance-finding-response-sent:{fresp.pk}").delete()
    send_finding_response(fresp, reviewer, delivery_reference="PROTO-RH-1")

    notified_users = set(
        Notification.objects.filter(
            dedup_key__startswith=f"compliance-finding-response-sent:{fresp.pk}"
        ).values_list("recipient_id", flat=True)
    )
    assert gov_a.pk in notified_users
    assert gov_b.pk in notified_users
    assert other_gov.pk not in notified_users

    # Complete disposition + action + confirmation -> Bug #6 pending_followup_q() must exclude settled role-held finding
    decide_disposition(
        finding,
        gov_a,
        decision="CORRECT",
        rationale="Fix directly",
        severity=FindingSeverity.HIGH,
        title="Action RH",
        description="Do work",
        owner=role_holder,
        due_date=today + timedelta(days=20),
    )
    act = finding.actions.get()
    transition_finding_action(act, gov_b, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        act,
        gov_b,
        FindingActionStatus.COMPLETED,
        completion_notes="Done",
        evidence={"title": "Proof", "upload": _txt_upload("rh_proof.txt")},
    )
    confirm_correction(finding, reviewer, result="PASS", notes="Confirmed")
    assert finding_followup(finding)["pending"] is False
    assert (
        not with_followup(ComplianceFinding.objects.filter(pk=finding.pk))
        .filter(pending_followup_q())
        .exists()
    )


@pytest.mark.django_db
def test_t2_f8_role_holder_verification_tasks_and_rta_report_parity(tmp_path, settings):
    """Bugs #7 & #12 contracts: reconcile_verification_tasks() & create_rta() with role holders."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("RH712", "Role Holder 7/12 Unit")
    gov_a = _make_user(_uid("gova"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    exec_user = _make_user(_uid("exec"), role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    reviewer = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    gov_holder = holder_for(role=AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER), unit=unit)
    exec_holder = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_EXECUTOR), unit=unit)

    env = _setup_active_unit_program(unit=unit, owner=gov_a, reviewer=reviewer, with_test=False)
    risk = _make_risk(unit, gov_a)
    today = timezone.localdate()

    # Create role-held assessment and approve it CONFORMS -> test Bug #12 create_rta()
    rta_test = ControlTest.objects.create(
        program_control=env["pc"],
        name="Role-held RTA Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor_holder=exec_holder,
        active=True,
    )
    rta_rev = draft_revision(
        rta_test,
        gov_a,
        name=rta_test.name,
        objective=rta_test.objective,
        procedure=rta_test.procedure,
        expected_result=rta_test.expected_result,
    )
    submit_revision(rta_rev, gov_a, reviewer)
    review_revision(rta_rev, reviewer, approve=True, notes="Approved")
    c_rta = start_campaign(
        program=env["program"],
        name="RTA Role Holder Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=gov_a,
        controls=[env["pc"]],
        reviewer=reviewer,
    )
    a_rta = c_rta.assessments.get()
    assert a_rta.executor is None and a_rta.executor_holder == exec_holder
    for run in a_rta.test_runs.all():
        run.result = ComplianceTestResult.PASS
        run.notes = "Passed"
        run.save()
    create_evidence(
        actor=exec_user, program=env["program"], assessment=a_rta, title="RTA Ev", upload=_txt_upload()
    )
    a_rta.result = ConformityResult.CONFORMS
    a_rta.actual_maturity = 4
    a_rta.examination_notes = "Examined"
    _complete_objectives(a_rta)
    submit_assessment(a_rta, exec_user)
    approve_assessment(a_rta, reviewer, notes="Approved")
    a_rta.refresh_from_db()

    rta = create_rta(a_rta, reviewer)
    expected_exec_label = holder_label(a_rta, "executor")
    assert expected_exec_label
    assert expected_exec_label in rta.snapshot["recipients"]
    assert "Assessor: ;" not in rta.snapshot["recipients"]

    # Bug #7: role-held finding awaiting confirmation -> reconcile_verification_tasks()
    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="RH-VT-01",
        title="VT Audit",
        audit_firm="Firm",
        scope="Scope",
        starts_on=today - timedelta(days=2),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="RH-VTR-01",
        title="Report",
        issuer="Firm",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file=_pdf_upload("vtr.pdf"),
        original_name="vtr.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="c" * 64,
        registered_by=reviewer,
    )
    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="VT-F1",
        title="Verification Task Role Finding",
        description="Desc",
        severity=FindingSeverity.HIGH,
        owner=gov_holder,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=20),
        related_controls=[env["control"]],
    )
    finding.risks.add(risk)
    decide_disposition(
        finding,
        gov_a,
        decision="CORRECT",
        rationale="Fix",
        severity=FindingSeverity.HIGH,
        title="Action",
        description="Do fix",
        owner=gov_holder,
        due_date=today + timedelta(days=15),
    )
    act = finding.actions.get()
    transition_finding_action(act, gov_a, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        act,
        gov_a,
        FindingActionStatus.COMPLETED,
        completion_notes="Done",
        evidence={"title": "Proof", "upload": _txt_upload("vt.txt")},
    )
    reconcile_verification_tasks()
    vt_tasks = Task.objects.filter(
        source_type="compliance.compliancefinding",
        source_object_id=str(finding.pk),
        source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction",
    ).exclude(status=TaskStatus.DONE)
    assert vt_tasks.exists()

    # Returning correction keeps/creates open task assigned to role holder; PASS closes it
    confirm_correction(finding, reviewer, result="FAIL", notes="Needs more proof")
    reconcile_verification_tasks()
    assert vt_tasks.exists()
    assert vt_tasks.first().required_role_id == Role.GOVERNANCE_MANAGER

    act2 = create_finding_action(
        finding=finding,
        actor=gov_a,
        title="Extra Proof",
        description="Add extra proof",
        owner=gov_holder,
        due_date=today + timedelta(days=18),
    )
    transition_finding_action(act2, gov_a, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        act2,
        gov_a,
        FindingActionStatus.COMPLETED,
        completion_notes="Added",
        evidence={"title": "Extra", "upload": _txt_upload("vt2.txt")},
    )
    confirm_correction(finding, reviewer, result="PASS", notes="Verified")
    reconcile_verification_tasks()
    assert not vt_tasks.exists()


@pytest.mark.django_db
def test_t2_f8_orphan_vacant_position_and_ineligible_role_holder_boundaries(tmp_path, settings):
    """Vacant/orphan position holder becomes unassigned; ineligible role holders rejected."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("ORPH", "Orphan Position Unit")
    gov_a = _make_user(_uid("gova"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    env = _setup_active_unit_program(unit=unit, owner=gov_a, reviewer=reviewer, with_test=False)
    today = timezone.localdate()

    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code=_uid("JOB").upper(), name="Analyst")
    pos = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=gov_a))
    pos_holder = Holder.objects.create(position=pos)

    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="ORPH-AUD",
        title="Audit",
        audit_firm="Firm",
        scope="Scope",
        starts_on=today - timedelta(days=1),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="ORPH-RPT",
        title="Report",
        issuer="Firm",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file=_pdf_upload("orph.pdf"),
        original_name="orph.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="d" * 64,
        registered_by=reviewer,
    )

    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="ORPH-F1",
        title="Position-Held Finding",
        description="Desc",
        severity=FindingSeverity.LOW,
        owner=pos_holder,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=20),
    )
    assert finding.owner == gov_a
    assert unassigned(finding, "owner") is False

    # Vacate the position with no deputy/parent fallback -> resync_positions clears owner
    pos.occupant = None
    save_position(pos)
    finding.refresh_from_db()
    assert finding.owner is None
    assert unassigned(finding, "owner") is True
    assert finding_followup(finding)["owner"] == "pending"
    assert finding_next_action(finding)["step"] == 1
    sources = decision_sources(gov_a)
    assert any(
        str(finding.pk) == build(item)["source_object_id"] for qs, _field, build in sources for item in qs
    )

    # Ineligible role holders & wholly vacant position holder rejected on finding / action
    for bad_role in (Role.VIEWER, Role.COMPLIANCE_EXECUTOR):
        bad_holder = holder_for(role=AccessRole.objects.get(pk=bad_role), unit=unit)
        f_bad = ComplianceFinding(
            program=env["program"],
            external_report=report,
            reference=_uid("BF"),
            title="Bad Holder",
            description="Desc",
        )
        assign(f_bad, "owner", holder=bad_holder)
        with pytest.raises(ValidationError):
            f_bad.full_clean()

        act_bad = FindingAction(
            finding=finding,
            title="Bad Action",
            description="Desc",
            due_date=today + timedelta(days=5),
        )
        assign(act_bad, "owner", holder=bad_holder)
        with pytest.raises(ValidationError):
            act_bad.full_clean()

    # Wholly vacant position rejected when assigning new finding
    f_vacant = ComplianceFinding(
        program=env["program"],
        external_report=report,
        reference=_uid("VF"),
        title="Vacant Holder",
        description="Desc",
    )
    assign(f_vacant, "owner", holder=pos_holder)
    with pytest.raises(ValidationError):
        f_vacant.full_clean()


@pytest.mark.django_db
def test_t2_f8_finding_sod_immutability_and_deadline_freeze_boundaries(tmp_path, settings):
    """Finding SoD (including role-holder owners), immutability, and post-verification deadline freeze."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("FIMM", "Finding Immutability Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    dual = _make_user(_uid("dual"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=dual, role=Role.COMPLIANCE_MANAGER, unit=unit)
    reviewer = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    role_holder = holder_for(role=AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER), unit=unit)

    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=reviewer, with_test=False)
    risk = _make_risk(unit, owner)
    today = timezone.localdate()

    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="IMM-AUD",
        title="Audit",
        audit_firm="Firm",
        scope="Scope",
        starts_on=today - timedelta(days=2),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="IMM-RPT",
        title="Report",
        issuer="Firm",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file=_pdf_upload("imm.pdf"),
        original_name="imm.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="e" * 64,
        registered_by=reviewer,
    )
    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="IMM-F1",
        title="SoD & Freeze Finding",
        description="Desc",
        severity=FindingSeverity.HIGH,
        owner=role_holder,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=30),
        related_controls=[env["control"]],
    )
    finding.risks.add(risk)

    # Preparer cannot approve own FindingResponse
    fresp = submit_finding_response(finding, dual, response_text="Response")
    with pytest.raises(ValidationError):
        review_finding_response(fresp, dual, approve=True, notes="Self review")

    # Requester cannot decide own FindingDeadlineExtension
    ext = request_deadline_extension(
        finding,
        dual,
        kind=FindingDeadlineKind.REMEDIATION,
        requested_due_date=today + timedelta(days=45),
        justification="Need more time",
    )
    with pytest.raises(ValidationError):
        decide_deadline_extension(ext, dual, approve=True, notes="Self decide")
    decide_deadline_extension(ext, reviewer, approve=True, notes="Approved")

    # Finding owner via role holder (dual holds GOVERNANCE_MANAGER!) cannot confirm correction (SoD)
    decide_disposition(
        finding,
        owner,
        decision="CORRECT",
        rationale="Fix",
        severity=FindingSeverity.HIGH,
        title="Fix",
        description="Fix",
        owner=owner,
        due_date=today + timedelta(days=20),
    )
    act = finding.actions.get()
    transition_finding_action(act, owner, FindingActionStatus.IN_PROGRESS)
    transition_finding_action(
        act,
        owner,
        FindingActionStatus.COMPLETED,
        completion_notes="Done",
        evidence={"title": "Proof", "upload": _txt_upload("imm_proof.txt")},
    )
    assert can_confirm_correction(dual, finding) is False
    assert _web(dual).post(reverse("compliance:finding-confirm", args=[finding.pk])).status_code == 403

    # Independent reviewer confirms -> REMEDIATION deadline freeze & immutability
    conf = confirm_correction(finding, reviewer, result="PASS", notes="Confirmed")
    with pytest.raises(ValidationError):
        request_deadline_extension(
            finding,
            owner,
            kind=FindingDeadlineKind.REMEDIATION,
            requested_due_date=today + timedelta(days=60),
            justification="After verification",
        )

    # Immutability guards
    with pytest.raises(ValidationError):
        finding.reference = "TAMPERED"
        finding.save()
    with pytest.raises(ValidationError):
        act.title = "Tampered"
        act.save()
    with pytest.raises((ValidationError, ProtectedError)):
        act.delete()
    with pytest.raises(ValidationError):
        conf.delete()
    with pytest.raises(ValidationError):
        report.delete()

    ready_report = ComplianceReport.objects.create(
        program=env["program"], format=ReportFormat.CSV, requested_by=owner
    )
    generate_report(ready_report)
    ready_report.refresh_from_db()
    with pytest.raises(ValidationError):
        ready_report.delete()


@pytest.mark.django_db
def test_t2_f8_external_audit_closure_gates_pending_extension_lock_and_rbac(tmp_path, settings):
    """External audit closure gates, pending extension dispatch lock, and AUDITOR/VIEWER RBAC."""
    settings.MEDIA_ROOT = str(tmp_path)
    unit = _make_unit("EAC", "Ext Closure Unit")
    owner = _make_user(_uid("owner"), role=Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(_uid("rev"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    rev2 = _make_user(_uid("rev2"), role=Role.COMPLIANCE_MANAGER, unit=unit)
    auditor = _make_user(_uid("auditor"), role=Role.AUDITOR)
    viewer = _make_user(_uid("viewer"), role=Role.VIEWER)
    env = _setup_active_unit_program(unit=unit, owner=owner, reviewer=rev, with_test=False)
    today = timezone.localdate()

    engagement = ExternalAuditEngagement.objects.create(
        program=env["program"],
        reference="GATE-AUD",
        title="Closure Gate Audit",
        audit_firm="Firm",
        scope="Scope",
        starts_on=today - timedelta(days=5),
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        registered_by=rev,
    )
    # Closing IN_PROGRESS without justification fails
    with pytest.raises(ValidationError):
        close_external_audit_engagement(engagement, rev, justification="")

    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=rev,
        reference="DIL-1",
        title="Diligence 1",
        request_text="Provide docs",
        received_on=today,
        response_due_date=today + timedelta(days=10),
        owner=owner,
    )
    # Closing engagement with open diligence fails
    with pytest.raises(ValidationError):
        close_external_audit_engagement(engagement, rev, justification="Trying early")

    # Pending diligence extension blocks sending diligence response
    submit_diligence_response(diligence, owner, response_text="Drafted response")
    dresp = diligence.responses.get()
    review_diligence_response(dresp, rev2, approve=True, notes="Approved")
    request_diligence_extension(
        diligence,
        owner,
        requested_due_date=today + timedelta(days=20),
        justification="Need extension",
    )
    with pytest.raises(ValidationError):
        send_diligence_response(dresp, rev2, delivery_reference="BLOCKED-1")

    # Register report & finding -> closing engagement without SENT FindingResponse fails
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=env["program"],
        reference="GATE-RPT",
        title="Report",
        issuer="Firm",
        issued_on=today - timedelta(days=1),
        received_on=today,
        response_due_date=today + timedelta(days=10),
        file=_pdf_upload("gate_rpt.pdf"),
        original_name="gate_rpt.pdf",
        mime_type="application/pdf",
        size=100,
        sha256="f" * 64,
        registered_by=rev,
    )
    finding = create_external_finding(
        report=report,
        actor=rev,
        reference="GATE-F1",
        title="Gate Finding",
        description="Desc",
        severity=FindingSeverity.MEDIUM,
        owner=owner,
        response_due_date=today + timedelta(days=10),
        remediation_due_date=today + timedelta(days=20),
    )
    fresp = submit_finding_response(finding, owner, response_text="Answer")
    review_finding_response(fresp, rev, approve=True, notes="Approved")
    request_deadline_extension(
        finding,
        owner,
        kind=FindingDeadlineKind.RESPONSE,
        requested_due_date=today + timedelta(days=20),
        justification="Pending response extension",
    )
    with pytest.raises(ValidationError):
        send_finding_response(fresp, rev, delivery_reference="BLOCKED-2")
    with pytest.raises(ValidationError):
        close_external_audit_engagement(engagement, rev, justification="Still open")

    # RBAC: AUDITOR cannot mutate, can download READY report; VIEWER cannot request/download and API strips snapshot
    ready_rep = ComplianceReport.objects.create(
        program=env["program"], format=ReportFormat.CSV, requested_by=owner
    )
    generate_report(ready_rep)

    w_aud = _web(auditor)
    assert (
        w_aud.post(
            reverse("compliance:external-audit-engagement-create", args=[env["program"].pk])
        ).status_code
        == 403
    )
    assert w_aud.post(reverse("compliance:finding-edit", args=[finding.pk])).status_code == 403
    assert w_aud.post(reverse("compliance:finding-confirm", args=[finding.pk])).status_code == 403
    _assert_post_refused(w_aud.post(reverse("compliance:finding-disposition", args=[finding.pk])))
    assert w_aud.get(reverse("compliance:report-download", args=[ready_rep.pk])).status_code == 200

    w_view = _web(viewer)
    assert w_view.get(reverse("compliance:report-download", args=[ready_rep.pk])).status_code == 403
    assert w_view.post(reverse("compliance:report-request", args=[env["program"].pk])).status_code == 403
    api_view = _api(viewer)
    rep_api = api_view.get(f"/api/v1/management/compliance/reports/{ready_rep.pk}/")
    assert rep_api.status_code in {403, 404} or (
        rep_api.status_code == 200 and "snapshot" not in rep_api.data
    )
