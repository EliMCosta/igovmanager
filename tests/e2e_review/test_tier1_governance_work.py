"""Tier 1 opaque-box happy-path E2E tests for Features #9-#14 (Governance, Work & Hygiene)."""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import inspect
import itertools
import json
import re
from decimal import Decimal

import pytest
from django import forms
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import models
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from compliance.models import (
    AssessmentCampaign,
    BaselineRevision,
    ComplianceProgram,
    ControlAssessment,
    ControlException,
    ProgramControl,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from core.form_presentation import field_presentation, form_layout
from core.models import (
    AccessRole,
    GovernanceSettings,
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    PositionLeadership,
    Role,
    RoleAssignment,
    UserIdentity,
)
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogVersion,
    AcquisitionImportProfile,
)
from governance.bpms_models import ProcessDeployment, ProcessInstance
from governance.forms import (
    ContractForm,
    ContractInstrumentForm,
    FinancialEntryForm,
    ImportUploadForm,
    PlanningCycleForm,
    PositionForm,
    ServiceForm,
    StyledModelForm,
    SupplierForm,
)
from governance.models import (
    Application,
    ArchitectureElement,
    ArchitectureRelation,
    ArchitectureSnapshot,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractPerformanceReview,
    GovernanceBody,
    GovernanceRisk,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTPlan,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorMeasurement,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    ITProcess,
    PerformanceIndicator,
    PlanningAction,
    PlanningCycle,
    PlanningExecutionAuthorization,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningSolution,
    PlanningSolutionOption,
    PlanningTemplate,
    ProcessBaselineAdoption,
    ProcessCycle,
    Product,
    Publication,
    ReferenceValue,
    RiskContingencyPlan,
    Service,
    Supplier,
    TopologyEdge,
    TopologyReachability,
)
from governance.pdca_models import PlanningManagementCommitment
from governance.release_models import (
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
)
from governance.services import (
    acquisitions as acq_service,
)
from governance.services import (
    bpm as bpm_service,
)
from governance.services import (
    builtin_processes,
    service_management,
)
from governance.services import (
    exports as export_service,
)
from governance.services import (
    imports as import_service,
)
from governance.services import (
    objectives as objectives_service,
)
from governance.services import (
    pdca as pdca_service,
)
from governance.services import (
    planning as planning_service,
)
from governance.services import (
    risks as risk_service,
)
from integrations.models import ReleaseExecutor
from tests.support.paths import REPO_ROOT
from work.flows import StepDefinition, WorkCalendar, schedule_status
from work.flows import plan as plan_flow
from work.models import (
    PlanningActionProjectLink,
    PlanningActionTaskLink,
    Project,
    ProjectApproach,
    ProjectStatus,
    SchedulingMode,
    Task,
    TaskChecklistItem,
    TaskDependency,
    TaskStatus,
    TaskStructure,
    WorkPriority,
)
from work.ppm_models import ExecutiveReport, ManagementPortfolio, Program
from work.reconciliation import reconcile_all_tasks
from work.scrum_models import BacklogItem, Sprint

_SEQ = itertools.count(1)


def _uid(prefix: str = "U") -> str:
    return f"{prefix}{next(_SEQ):04d}"


def _make_unit(name: str = "Unit") -> OrganizationUnit:
    code = _uid("UNIT")
    return OrganizationUnit.objects.create(code=code, name=f"{name} {code}", active=True)


def _make_user(
    *roles: str | AccessRole,
    unit: OrganizationUnit | None = None,
    superuser: bool = False,
    username: str | None = None,
):
    uname = username or _uid("user").lower()
    User = get_user_model()
    user = User.objects.create_user(
        username=uname,
        email=f"{uname}@example.org",
        password="correct-horse-battery-staple",
        is_active=True,
        is_superuser=superuser,
    )
    for role in roles:
        RoleAssignment.objects.create(
            user=user, role_id=role if isinstance(role, str) else role.code, unit=unit
        )
    return user


def _http_client(user=None) -> Client:
    c = Client()
    if user is not None:
        c.force_login(user)
    return c


def _api_client(user=None) -> APIClient:
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


def _make_body(chair, *members, unit=None) -> GovernanceBody:
    code = _uid("BODY")
    body = GovernanceBody.objects.create(
        code=code,
        name=f"Committee {code}",
        unit=unit,
        chair=chair,
        active=True,
    )
    body.members.set([chair, *members])
    return body


def _ensure_brl():
    GovernanceSettings.load()
    GovernanceSettings.objects.update(currency="BRL")


def _ref(kind: str, code: str | None = None) -> ReferenceValue:
    qs = ReferenceValue.objects.filter(kind=kind, active=True)
    if code:
        return qs.get(code=code)
    return qs.order_by("code").first()


def _create_approved_strategic_cycle(manager, approver, unit, *, mode="CONSOLIDATED"):
    _ensure_brl()
    body = _make_body(approver, unit=None)
    template = PlanningTemplate.objects.get(code="STANDARD")
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Annual ICT Cycle",
        mode=mode,
        scope="SELECTED_UNITS",
        template=template,
        owner=manager,
        preparation_body=body,
        inventory_body=body,
        appraisal_body=body,
        final_body=body,
        created_by=manager,
    )
    cycle.covered_units.add(unit)
    planning_service.initialize_cycle(cycle, manager)
    return cycle, body


def _make_service(unit, owner, *, name="Core Service", criticality="HIGH"):
    return Service.objects.create(
        name=name,
        service_type="BUSINESS",
        description=f"{name} description",
        unit=unit,
        owner=owner,
        criticality=criticality,
        lifecycle="ACTIVE",
    )


def _make_process(unit, owner, *, name="Core Process", criticality="MEDIUM"):
    return ITProcess.objects.create(
        code=_uid("PROC"),
        name=name,
        description=f"{name} description",
        purpose=f"Run {name}",
        inputs="Requests",
        outputs="Outputs",
        next_review=timezone.localdate() + dt.timedelta(days=180),
        unit=unit,
        owner=owner,
        criticality=criticality,
        lifecycle="ACTIVE",
        category=_ref("PROCESS_CATEGORY"),
    )


def _make_foundation(cycle, actor):
    today = timezone.localdate()
    return PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        semver="1.0.0",
        ict_mission="Enable institutional delivery",
        ict_vision="Digital governance",
        value_chain="Core -> Platform -> Citizen",
        methodology="COBIT + ITIL",
        organizational_strategies="Modernize core systems",
        work_plan="Run workshops across units",
        preparation_visibility="INTERNAL",
        work_start=today - dt.timedelta(days=30),
        work_end=today + dt.timedelta(days=30),
        previous_plan_results="Baseline established",
        ict_organization="Central IT unit",
        execution_capacity="Sized for delivery",
        diagnosis_visibility="INTERNAL",
        created_by=actor,
    )


def _authorize_project(project, actor):
    from governance.services.planning_solutions import execution_scope_snapshot

    _ensure_brl()
    unit = project.unit
    today = timezone.localdate()
    chair = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    planner = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    body = _make_body(chair)
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Exec Gate Cycle",
        mode="CONSOLIDATED",
        scope="SELECTED_UNITS" if unit else "INSTITUTIONAL",
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=planner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=planner,
    )
    if unit:
        cycle.covered_units.add(unit)
    foundation = _make_foundation(cycle, planner)
    plan = ICTPlan.objects.create(cycle=cycle, kind="CONSOLIDATED", code=_uid("PLN"), title="Exec Plan")
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        semver="1.0.0",
        start_date=min(today, project.planned_start) - dt.timedelta(days=30),
        end_date=max(today, project.planned_end) + dt.timedelta(days=365),
        next_review=today + dt.timedelta(days=180),
        presentation="Scope",
        introduction="Intro",
        created_by=planner,
    )
    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Deliver Objective",
        description="Goal",
        target_description="Verified",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=planner,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code=_uid("G"),
        title="Deliver",
        description="Goal",
        target_description="Verified",
        target_date=rev.end_date,
        owner=planner,
    )
    sol = PlanningSolution.objects.create(
        plan_revision=rev,
        code=_uid("SOL"),
        title="Solution",
        description="Sol",
        owner=planner,
        unit=unit or _make_unit("Gate"),
        analysis_reason="Execution",
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Option",
        approach="REUSE",
        description="Desc",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="None",
        person_days=1,
    )
    sol.selected_option = opt
    sol.state = "SELECTED"
    sol.save()
    action = PlanningAction.objects.create(
        plan_revision=rev,
        code=_uid("ACT"),
        title="Execute Project",
        description="Action",
        owner=planner,
        solution=sol,
        execution_scope="Full scope",
        goal=goal,
        execution_unit=unit,
        planned_start=rev.start_date,
        planned_end=rev.end_date,
    )
    PlanningActionProjectLink.objects.create(
        action=action,
        project=project,
        created_by=planner,
        scope_snapshot=execution_scope_snapshot(action, project),
    )
    payload = {"management": pdca_service.management_payload(rev)}
    ICTPlanRevision.objects.filter(pk=rev.pk).update(
        state="APPROVED",
        snapshot={
            "restricted": payload,
            "internal": payload,
            "public": {"management": {"annexes": [], "commitments": []}},
        },
    )
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=rev)


def _authorize_action(unit, *, indicator=None, continuity_plan=None, task=None):
    from governance.services.planning_solutions import execution_scope_snapshot

    _ensure_brl()
    today = timezone.localdate()
    chair = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    planner = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    body = _make_body(chair)
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Action Gate Cycle",
        mode="CONSOLIDATED",
        scope="SELECTED_UNITS" if unit else "INSTITUTIONAL",
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=planner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=planner,
    )
    if unit:
        cycle.covered_units.add(unit)
    foundation = _make_foundation(cycle, planner)
    plan = ICTPlan.objects.create(cycle=cycle, kind="CONSOLIDATED", code=_uid("PLN"), title="Gate Plan")
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        semver="1.0.0",
        start_date=today - dt.timedelta(days=30),
        end_date=today + dt.timedelta(days=365),
        next_review=today + dt.timedelta(days=180),
        presentation="Scope",
        introduction="Intro",
        created_by=planner,
    )
    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Deliver Objective",
        description="Goal",
        target_description="Verified",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=planner,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code=_uid("G"),
        title="Deliver",
        description="Goal",
        target_description="Verified",
        target_date=rev.end_date,
        owner=planner,
    )
    sol = PlanningSolution.objects.create(
        plan_revision=rev,
        code=_uid("SOL"),
        title="Solution",
        description="Sol",
        owner=planner,
        unit=unit or _make_unit("Gate"),
        analysis_reason="Execution",
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Option",
        approach="REUSE",
        description="Desc",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="None",
        person_days=1,
    )
    sol.selected_option = opt
    sol.state = "SELECTED"
    sol.save()
    action = PlanningAction.objects.create(
        plan_revision=rev,
        code=_uid("ACT"),
        title="Execute Governance Action",
        description="Action",
        owner=planner,
        solution=sol,
        execution_scope="Full scope",
        goal=goal,
        execution_unit=unit,
        planned_start=rev.start_date,
        planned_end=rev.end_date,
    )
    if indicator is not None:
        action.linked_indicators.add(indicator)
    if continuity_plan is not None:
        PlanningManagementCommitment.objects.create(
            plan_revision=rev,
            action=action,
            continuity_plan=continuity_plan,
            scope="Continuity scope",
            expected_result="Verified continuity",
            verification_method="Exercise",
            resources="Team",
        )
    payload = {"management": pdca_service.management_payload(rev)}
    ICTPlanRevision.objects.filter(pk=rev.pk).update(
        state="APPROVED",
        snapshot={
            "restricted": payload,
            "internal": payload,
            "public": {"management": {"annexes": [], "commitments": []}},
        },
    )
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=rev)
    if task is not None:
        PlanningActionTaskLink.objects.create(
            action=action,
            task=task,
            kind="EXECUTION",
            created_by=planner,
            scope_snapshot=execution_scope_snapshot(action, task),
        )
    return rev, action


def _make_pdf_bytes() -> bytes:
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_executable_bpmn(process_code: str = "PROC", *, performer_id: int | str = "") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"
             xmlns:govtic="https://govtic.org/schema/bpmn/1.0"
             targetNamespace="http://bpmn.io/schema/bpmn">
  <process id="Process_{process_code}" isExecutable="true" govtic:executable="true">
    <startEvent id="StartEvent_1" name="Start">
      <outgoing>Flow_1</outgoing>
    </startEvent>
    <userTask id="UserTask_1" name="Review request" govtic:performer="user:{performer_id}">
      <incoming>Flow_1</incoming>
      <outgoing>Flow_2</outgoing>
    </userTask>
    <endEvent id="EndEvent_1" name="End">
      <incoming>Flow_2</incoming>
    </endEvent>
    <sequenceFlow id="Flow_1" sourceRef="StartEvent_1" targetRef="UserTask_1"/>
    <sequenceFlow id="Flow_2" sourceRef="UserTask_1" targetRef="EndEvent_1"/>
  </process>
</definitions>"""


def _make_non_exec_bpmn(process_code: str = "PROC") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"
             targetNamespace="http://bpmn.io/schema/bpmn">
  <process id="Process_{process_code}" isExecutable="false">
    <startEvent id="StartEvent_1" name="Start">
      <outgoing>Flow_1</outgoing>
    </startEvent>
    <task id="Task_1" name="Execute step">
      <incoming>Flow_1</incoming>
      <outgoing>Flow_2</outgoing>
    </task>
    <endEvent id="EndEvent_1" name="End">
      <incoming>Flow_2</incoming>
    </endEvent>
    <sequenceFlow id="Flow_1" sourceRef="StartEvent_1" targetRef="Task_1"/>
    <sequenceFlow id="Flow_2" sourceRef="Task_1" targetRef="EndEvent_1"/>
  </process>
</definitions>"""


# ==============================================================================
# Feature #9: Governance IT Planning, PDCA, Value & Architecture (6 Tier-1 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f9_t1_planning_cycle_create_foundation_and_plan_approval():
    unit = _make_unit("Planning")
    manager = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    _ensure_brl()
    body = _make_body(approver)
    template = PlanningTemplate.objects.get(code="STANDARD")

    c_mgr = _http_client(manager)
    resp = c_mgr.post(
        reverse("management:planning-cycle-create"),
        data={
            "code": _uid("CYC"),
            "title": "ICT Strategic Plan 2026",
            "scope": "SELECTED_UNITS",
            "template": str(template.pk),
            "covered_units": [str(unit.pk)],
            "owner": str(manager.pk),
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
    assert resp.status_code == 302
    cycle = PlanningCycle.objects.order_by("-created_at").first()
    assert cycle is not None
    assert cycle.plans.filter(kind="STRATEGIC").exists()
    assert cycle.plans.filter(kind="TACTICAL", unit=unit).exists()

    detail_resp = c_mgr.get(reverse("management:planning-cycle-detail", args=[cycle.pk]))
    assert detail_resp.status_code == 200

    today = timezone.localdate()
    f_resp = c_mgr.post(
        reverse("management:planning-foundation-create", args=[cycle.pk]),
        data={
            "semver": "1.0.0",
            "ict_mission": "Enable institutional delivery",
            "ict_vision": "Digital-first governance",
            "value_chain": "Core -> Platform -> Citizen",
            "methodology": "COBIT + ITIL",
            "organizational_strategies": "Modernize core systems",
            "work_plan": "Run workshops across units",
            "preparation_visibility": "INTERNAL",
            "work_start": today.isoformat(),
            "work_end": (today + dt.timedelta(days=30)).isoformat(),
            "diagnosis_visibility": "INTERNAL",
        },
    )
    assert f_resp.status_code == 302
    foundation = PlanningFoundationRevision.objects.get(cycle=cycle)
    gd = GuidingDocument.objects.create(code=_uid("GD"), kind="INSTITUTIONAL_PLAN", unit=None, owner=manager)
    gd_rev = GuidingDocumentRevision.objects.create(
        document=gd,
        revision=1,
        semver="1.0.0",
        state="DRAFT",
        title="Institutional Strategic Plan",
        summary="PDI",
        issuer="Board",
        reference="RES-01",
        approval_body=body,
        source_kind="URL",
        url="https://pdi.example.org",
        effective_from=today - dt.timedelta(days=30),
        effective_to=today + dt.timedelta(days=365),
        created_by=manager,
    )
    inst_obj = InstitutionalObjective.objects.create(document=gd, code=_uid("IO"))
    inst_obj_ver = InstitutionalObjectiveVersion.objects.create(
        objective=inst_obj,
        document_revision=gd_rev,
        title="Expand digital reliability",
        description="Institutional objective",
        expected_outcome="High reliability",
    )
    GuidingDocumentRevision.objects.filter(pk=gd_rev.pk).update(state="APPROVED")
    gd_rev.refresh_from_db()
    gd.current_revision = gd_rev
    gd.save(update_fields=["current_revision"])
    PlanningGuidingDocument.objects.create(foundation=foundation, document_revision=gd_rev)
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="P1",
        title="Transparency",
        description="Open ICT governance",
    )
    assert (
        c_mgr.post(
            reverse("management:planning-foundation-action", args=[foundation.pk, "submit-work"]),
            data={"recorder": str(approver.pk)},
        ).status_code
        == 302
    )
    assert (
        _http_client(approver)
        .post(
            reverse("management:planning-foundation-decide", args=[foundation.pk, "work"]),
            data={
                "outcome": "APPROVED",
                "reference": "ACT-001",
                "decided_on": today.isoformat(),
                "opinion": "Work plan approved",
                "evidence": SimpleUploadedFile(
                    "work-plan.pdf", _make_pdf_bytes(), content_type="application/pdf"
                ),
            },
        )
        .status_code
        == 302
    )
    foundation.refresh_from_db()
    assert foundation.state == "DIAGNOSIS_DRAFT"

    criterion = PlanningPriorityCriterion.objects.create(
        foundation=foundation,
        code="VAL",
        name="Public value",
        description="Value score",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Needs Campaign",
        instructions="Submit needs",
        starts_on=today,
        ends_on=today + dt.timedelta(days=30),
        created_by=manager,
    )
    planning_service.open_need_campaign(campaign, manager)
    need = PlanningNeed.objects.create(
        campaign=campaign,
        code=_uid("NEC"),
        unit=unit,
        requester=manager,
        category="SERVICE",
        title="Resilient service delivery",
        description="Avoid outages",
        justification="Critical unit workload",
        expected_outcome="99.9% uptime",
        alignment_rationale="Aligns with institutional reliability",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=inst_obj_ver,
        rationale="Direct contribution",
    )
    planning_service.submit_need(need, manager)
    planning_service.triage_need(need, manager, outcome="ACCEPTED")
    planning_service.close_need_campaign(campaign, manager)
    planning_service.score_need(need, manager, {criterion.code: (5, "Top priority")})
    planning_service.consolidate_need_campaign(campaign, manager)
    assert (
        c_mgr.post(
            reverse("management:planning-foundation-action", args=[foundation.pk, "submit-inventory"]),
            data={"recorder": str(approver.pk)},
        ).status_code
        == 302
    )
    assert (
        _http_client(approver)
        .post(
            reverse("management:planning-foundation-decide", args=[foundation.pk, "inventory"]),
            data={
                "outcome": "APPROVED",
                "reference": "ACT-002",
                "decided_on": today.isoformat(),
                "opinion": "Inventory approved",
                "evidence": SimpleUploadedFile(
                    "inventory.pdf", _make_pdf_bytes(), content_type="application/pdf"
                ),
            },
        )
        .status_code
        == 302
    )
    foundation.refresh_from_db()
    assert foundation.state == "READY"

    from governance.models.planning import planning_period_end

    plan = cycle.plans.get(kind="STRATEGIC")
    plan_start = today.replace(month=1, day=1)
    plan_end = planning_period_end(plan_start, template.minimum_strategic_months or 12)
    rev_resp = c_mgr.post(
        reverse("management:planning-plan-revision-create", args=[plan.pk]),
        data={
            "semver": "1.0.0",
            "start_date": plan_start.isoformat(),
            "end_date": plan_end.isoformat(),
            "next_review": (plan_start + dt.timedelta(days=180)).isoformat(),
            "presentation": "Executive presentation",
            "introduction": "Strategic context",
            "narrative_visibility": "INTERNAL",
        },
    )
    assert rev_resp.status_code == 302, getattr(rev_resp.context.get("form"), "errors", None)
    rev = ICTPlanRevision.objects.get(plan=plan, revision=1)
    assert rev.state == "DRAFT"

    from governance.models import (
        ICTObjectiveAlignment,
        PlanningBudgetItem,
        PlanningIndicatorCommitment,
        PlanningSolutionAssessment,
    )
    from governance.services import planning_assurance, planning_solutions, planning_value

    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=None)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Increase digital reliability",
        description="Reduce relevant outages",
        target_description="99.9% availability",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=manager,
    )
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=obj_ver,
        institutional_objective_version=inst_obj_ver,
        contribution="Turns institutional reliability into measurable service availability",
    )
    ind_unit = _ref("INDICATOR_UNIT")
    ind = PerformanceIndicator.objects.create(
        code=_uid("IND"),
        name="Availability",
        description="Availability of critical services",
        owner=manager,
        objective=obj,
        unit_of_measure=ind_unit,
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
        target_date=rev.start_date + dt.timedelta(days=90),
    )
    macro_goal = PlanningGoal.objects.create(
        plan_revision=rev,
        code="MACRO-G1",
        title="Strategic result",
        description="Institutional capability",
        target_description="99.9% availability",
        target_date=rev.end_date,
        owner=manager,
        strategic_objective=obj_ver,
    )
    macro_goal.indicator_commitments.add(commitment)
    macro_action = PlanningAction.objects.create(
        plan_revision=rev,
        goal=macro_goal,
        code="MACRO-A1",
        title="Increase institutional capability",
        description="Approved macro scope",
        owner=manager,
        planned_start=rev.start_date,
        planned_end=rev.end_date,
        estimated_cost=Decimal("100000.00"),
        preliminary_analysis="Catalog and alternatives assessed",
        monitoring_method="Quarterly indicator review",
    )
    for year in range(rev.start_date.year, rev.end_date.year + 1):
        PlanningBudgetItem.objects.create(
            plan_revision=rev,
            action=macro_action,
            fiscal_year=year,
            category="Strategic ceiling",
            funding_source="Institutional budget",
            planned_amount=Decimal("100000.00") if year == rev.start_date.year else Decimal("0.00"),
        )
    need.refresh_from_db()
    solution = planning_solutions.save_solution(
        manager,
        PlanningSolution(),
        {
            "plan_revision": rev,
            "code": macro_action.code,
            "title": macro_action.title,
            "description": macro_action.description,
            "owner": manager,
            "unit": need.unit,
            "needs": [need],
            "goals": [macro_goal],
            "analysis_reason": "Existing capacity remains adequate",
            "visibility": macro_action.visibility,
            "reconciliation": "Action budgets include transition beyond option estimate",
        },
    )
    macro_action.solution = solution
    macro_action.execution_scope = macro_action.description
    macro_action.save()
    macro_action.needs.add(need)
    choice = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Sustain current capability",
        approach="NO_CHANGE",
        description="Existing capability covers the horizon",
        expected_benefit="Availability",
        risks="Monitored adoption",
        person_days=2,
        assumptions="Documented comparison of alternatives",
    )
    assessment = planning_assurance.save_assessment(
        manager,
        PlanningSolutionAssessment(),
        {
            "plan_revision": rev,
            "solution": solution,
            "option": choice,
            "requirements": "Institutional availability",
            "catalog_analysis": "Catalog, existing initiatives and alternatives assessed",
            "conclusion": "GAP",
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": "Analysis completed",
                    "evidence": "Evidence from the team",
                }
                for key in planning_assurance.DIMENSIONS
            },
        },
    )
    planning_assurance.complete_assessment(manager, assessment)
    planning_value.select_option(
        manager,
        need.inventory_item,
        choice,
        "Alternatives assessed and current situation selected",
    )

    submit_resp = c_mgr.post(
        reverse("management:planning-plan-submit", args=[rev.pk]),
        data={"recorder": str(approver.pk)},
    )
    assert submit_resp.status_code == 302
    rev.refresh_from_db()
    assert rev.state == "APPRAISAL"

    c_app = _http_client(approver)
    appraisal_resp = c_app.post(
        reverse("management:planning-plan-decide", args=[rev.pk]),
        data={
            "outcome": "APPROVED",
            "reference": "PLAN-APP-01",
            "decided_on": today.isoformat(),
            "opinion": "Committee appraisal approved",
            "expected_state": "APPRAISAL",
            "evidence": SimpleUploadedFile(
                "plan-appraisal.pdf", _make_pdf_bytes(), content_type="application/pdf"
            ),
        },
    )
    assert appraisal_resp.status_code == 302, getattr(appraisal_resp.context.get("form"), "errors", None)
    rev.refresh_from_db()
    assert rev.state == "REVIEW"

    final_resp = c_app.post(
        reverse("management:planning-plan-decide", args=[rev.pk]),
        data={
            "outcome": "APPROVED",
            "reference": "PLAN-FIN-01",
            "decided_on": today.isoformat(),
            "opinion": "Final plan approval",
            "expected_state": "REVIEW",
            "evidence": SimpleUploadedFile(
                "plan-final.pdf", _make_pdf_bytes(), content_type="application/pdf"
            ),
        },
    )
    assert final_resp.status_code == 302, getattr(final_resp.context.get("form"), "errors", None)
    rev.refresh_from_db()
    assert rev.state == "APPROVED"
    assert rev.monitoring_periods.exists()


@pytest.mark.django_db
def test_f9_t1_pdca_urgent_authorization_approval_and_action_gate():
    unit = _make_unit("PDCA")
    manager = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    cycle, _ = _create_approved_strategic_cycle(manager, approver, unit)
    plan = cycle.plans.get(kind="CONSOLIDATED")
    today = timezone.localdate()
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=_make_foundation(cycle, manager),
        revision=1,
        semver="1.0.0",
        start_date=today - dt.timedelta(days=10),
        end_date=today + dt.timedelta(days=180),
        next_review=today + dt.timedelta(days=90),
        presentation="Draft",
        introduction="Intro",
        created_by=manager,
    )
    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Improve availability",
        description="High availability",
        target_description="High availability target",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=manager,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code="G-01",
        title="Improve availability",
        description="Redundant cluster",
        target_description="99.9%",
        target_date=today + dt.timedelta(days=90),
        owner=manager,
    )
    sol = PlanningSolution.objects.create(
        plan_revision=rev,
        code="SOL-01",
        title="Storage upgrade",
        description="NVMe storage",
        owner=manager,
        unit=unit,
        analysis_reason="Performance",
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Option A",
        approach="BUY",
        description="Vendor appliance",
        expected_benefit="Low latency",
        risks="Lead time",
        assumptions="Budget",
        person_days=10,
        initial_cost=Decimal("10000.00"),
    )
    sol.selected_option = opt
    sol.state = "SELECTED"
    sol.save()

    action = PlanningAction.objects.create(
        plan_revision=rev,
        code="ACT-01",
        title="Deploy storage",
        description="Install cluster",
        owner=manager,
        solution=sol,
        execution_scope="Datacenter cluster",
        goal=goal,
        execution_unit=unit,
        planned_start=today - dt.timedelta(days=1),
        planned_end=today + dt.timedelta(days=30),
        estimated_cost=Decimal("10000.00"),
    )
    assert pdca_service.action_executable_prerequisites_met(action) is True
    assert pdca_service.action_authorized(action, on_date=today) is False

    c_mgr = _http_client(manager)
    req_url = reverse("management:planning-authorization-request", args=[rev.pk])
    assert c_mgr.get(req_url).status_code == 200
    resp = c_mgr.post(
        req_url,
        data={
            "action": str(action.pk),
            "justification": "Urgent outage mitigation",
            "scope": "Datacenter cluster",
            "regularize_by": (today + dt.timedelta(days=15)).isoformat(),
        },
    )
    assert resp.status_code == 302

    auth = PlanningExecutionAuthorization.objects.get(action=action)
    c_app = _http_client(approver)
    dec_url = reverse("management:planning-authorization-decide", args=[rev.pk, auth.pk])
    assert c_app.get(dec_url).status_code == 200
    dec_resp = c_app.post(
        dec_url,
        data={
            "outcome": "yes",
            "reference": "AUTH-01",
            "decided_on": today.isoformat(),
            "opinion": "Approved urgently",
            "evidence": SimpleUploadedFile("auth.pdf", _make_pdf_bytes(), content_type="application/pdf"),
        },
    )
    assert dec_resp.status_code == 302

    auth.refresh_from_db()
    assert auth.decision == "APPROVED"
    assert pdca_service.action_authorized(action, on_date=today) is True


@pytest.mark.django_db
def test_f9_t1_architecture_elements_relation_verify_and_baseline_capture():
    unit = _make_unit("Arch")
    architect = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    reviewer = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    c_arch = _http_client(architect)
    c_rev = _http_client(reviewer)
    next_rev = (timezone.localdate() + dt.timedelta(days=180)).isoformat()

    for code, title, kind in [
        ("EA-01", "Portal Interface", "PUBLIC_SERVICE"),
        ("EA-02", "Core Workflow", "PROCESS"),
    ]:
        data = {
            "unit": str(unit.pk),
            "owner": str(architect.pk),
            "title": title,
            "visibility": "INTERNAL",
            "kind": kind,
            "code": code,
            "description": f"Description of {title}",
            "source_evidence": "Architecture charter",
            "next_review": next_rev,
        }
        if kind == "PUBLIC_SERVICE":
            data["authoritative_source"] = "https://portal.example.org/charter"
        resp = c_arch.post(
            reverse("management:architecture-create", args=["elements"]),
            data=data,
        )
        assert resp.status_code == 302

    e1 = ArchitectureElement.objects.get(unit=unit, code="EA-01")
    e2 = ArchitectureElement.objects.get(unit=unit, code="EA-02")

    rel_resp = c_arch.post(
        reverse("management:architecture-create", args=["relations"]),
        data={
            "unit": str(unit.pk),
            "owner": str(architect.pk),
            "source": str(e1.pk),
            "kind": "REALIZED_BY",
            "target": str(e2.pk),
            "visibility": "INTERNAL",
            "title": "Portal uses workflow",
            "rationale": "Public service realized by core process",
        },
    )
    assert rel_resp.status_code == 302
    rel = ArchitectureRelation.objects.get(source=e1, target=e2)

    for kind, obj in [("elements", e1), ("elements", e2), ("relations", rel)]:
        v_resp = c_rev.post(
            reverse("management:architecture-command", args=[kind, obj.pk, "verify"]),
            data={"evidence": "Verified in architecture review"},
        )
        assert v_resp.status_code == 302
        obj.refresh_from_db()
        assert obj.state == "VERIFIED"

    cap_resp = c_rev.post(
        reverse("management:architecture-capture"),
        data={"unit": str(unit.pk), "title": "Q1 Baseline"},
    )
    assert cap_resp.status_code == 302
    snap = ArchitectureSnapshot.objects.get(unit=unit, title="Q1 Baseline")
    assert snap.digest

    graph_resp = c_arch.get(reverse("management:architecture-graph"))
    assert graph_resp.status_code == 200
    graph_data = graph_resp.json()
    assert len(graph_data["nodes"]) >= 2
    assert len(graph_data["edges"]) >= 1

    assert c_arch.get(reverse("management:architecture-matrices")).status_code == 200
    csv_resp = c_arch.get(reverse("management:architecture-export") + "?format=csv")
    assert csv_resp.status_code == 200
    assert "EA-01" in csv_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_f9_t1_topology_edge_reachability_matrix_and_export():
    unit = _make_unit("Topo")
    architect = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    svc = _make_service(unit, architect, name="Citizen Portal", criticality="HIGH")
    app = Application.objects.create(
        name="Portal Backend",
        description="Django app",
        unit=unit,
        owner=architect,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    ci = ConfigurationItem.objects.create(
        name="Web Cluster 01",
        description="Container host",
        unit=unit,
        owner=architect,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    svc_node = svc.topology_node
    app_node = app.topology_node
    ci_node = ci.topology_node

    c = _http_client(architect)
    r1 = c.post(
        reverse("management:edge-create"),
        data={
            "source": str(svc_node.pk),
            "relation": "DEPENDS_ON",
            "target": str(app_node.pk),
            "notes": "HTTP",
        },
    )
    assert r1.status_code == 302
    r2 = c.post(
        reverse("management:edge-create"),
        data={"source": str(app_node.pk), "relation": "HOSTED_ON", "target": str(ci_node.pk), "notes": "K8s"},
    )
    assert r2.status_code == 302
    assert TopologyEdge.objects.filter(source=svc_node, target=app_node).exists()
    assert TopologyReachability.objects.filter(ancestor=svc_node, descendant=ci_node, depth=2).exists()

    assert c.get(reverse("management:topology"), follow=True).status_code == 200
    matrix_resp = c.get(reverse("management:topology-matrix"), follow=True)
    assert matrix_resp.status_code == 200
    assert "Citizen Portal" in matrix_resp.content.decode("utf-8")

    graph_resp = c.get(reverse("management:topology-graph", args=[svc_node.pk]))
    assert graph_resp.status_code == 200
    payload = graph_resp.json()
    assert payload["nodes"]
    assert payload["edges"]

    csv_resp = c.get(reverse("management:topology-matrix-export"))
    assert csv_resp.status_code == 200
    assert "Citizen Portal" in b"".join(csv_resp.streaming_content).decode("utf-8-sig")


@pytest.mark.django_db
def test_f9_t1_portfolio_product_crud_and_lifecycle_transitions():
    unit = _make_unit("Port")
    architect = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    c = _http_client(architect)

    create_resp = c.post(
        reverse("management:product-create"),
        data={
            "name": "IAM Platform",
            "description": "Central identity product",
            "purpose": "SSO and MFA",
            "audience": "All staff",
            "unit": str(unit.pk),
            "owner": str(architect.pk),
            "criticality": "HIGH",
            "lifecycle": "PLANNED",
            "expected_results": "Unified authentication",
            "rto_hours": 4,
            "rpo_hours": 1,
        },
    )
    assert create_resp.status_code == 302
    product = Product.objects.get(unit=unit, name="IAM Platform")
    assert product.lifecycle == "PLANNED"

    for target, reason in [("ACTIVE", ""), ("RETIRING", "Sunsetting legacy"), ("RETIRED", "Decommissioned")]:
        resp = c.post(
            reverse("management:product-lifecycle", args=[product.pk]),
            data={"target": target, "reason": reason},
        )
        assert resp.status_code == 302
        product.refresh_from_db()
        assert product.lifecycle == target

    detail_resp = c.get(reverse("management:product-detail", args=[product.pk]))
    assert detail_resp.status_code == 200
    assert "IAM Platform" in detail_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_f9_t1_planning_value_objective_catalog_and_workspace():
    unit = _make_unit("Obj")
    manager = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    cycle, _ = _create_approved_strategic_cycle(manager, approver, unit)
    plan = cycle.plans.get(kind="CONSOLIDATED")
    today = timezone.localdate()
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=_make_foundation(cycle, manager),
        revision=1,
        semver="1.0.0",
        start_date=today - dt.timedelta(days=30),
        end_date=today + dt.timedelta(days=300),
        next_review=today + dt.timedelta(days=180),
        presentation="Approved Plan",
        introduction="Context",
        created_by=manager,
    )
    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=unit)
    ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Zero Trust Adoption",
        description="Adopt zero trust across core services",
        target_description="Zero trust across services",
        start_date=today - dt.timedelta(days=10),
        target_date=today + dt.timedelta(days=180),
        owner=manager,
    )
    ICTPlanRevision.objects.filter(pk=rev.pk).update(state="APPROVED", approved_at=timezone.now())
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=rev)

    catalog = objectives_service.objective_catalog(manager)
    matching = [row for row in catalog if row.pk == obj.pk]
    assert len(matching) == 1
    assert matching[0].definition_state == "CURRENT"
    assert matching[0].resolved_definition.title == "Zero Trust Adoption"

    summary = objectives_service.objective_dashboard_summary(manager)
    assert summary["open"] >= 1

    c = _http_client(manager)
    assert c.get(reverse("management:planning-value-list", args=["needs"]), follow=True).status_code == 200
    assert (
        c.get(reverse("management:planning-value-list", args=["solutions"]), follow=True).status_code == 200
    )


# ==============================================================================
# Feature #10: Governance GRC, Risks, Oversight & Indicators (6 Tier-1 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f10_t1_risk_create_detail_and_reassessment_history():
    unit = _make_unit("Risk")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    category = _ref("RISK_CATEGORY", "SECURITY")
    today = timezone.localdate()
    c = _http_client(owner)

    code = _uid("RSK")
    create_resp = c.post(
        reverse("management:risk-create"),
        data={
            "visibility": "UNIT",
            "code": code,
            "title": "Credential stuffing exposure",
            "description": "Repeated login attempts on public portal",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 4,
            "impact": 4,
            "residual_probability": 3,
            "residual_impact": 3,
            "response": "MITIGATE",
            "treatment_plan": "Deploy rate limiting and MFA",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
            "status": "OPEN",
        },
    )
    assert create_resp.status_code == 302
    risk = GovernanceRisk.objects.get(unit=unit, code=code)
    assert risk.assessments.count() == 1

    detail_resp = c.get(reverse("management:risk-detail", args=[risk.pk]))
    assert detail_resp.status_code == 200
    body = detail_resp.content.decode("utf-8")
    assert "16" in body
    assert "9" in body

    edit_resp = c.post(
        reverse("management:risk-edit", args=[risk.pk]),
        data={
            "visibility": "UNIT",
            "code": code,
            "title": "Credential stuffing exposure",
            "description": "Repeated login attempts on public portal",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 4,
            "impact": 4,
            "residual_probability": 3,
            "residual_impact": 2,
            "response": "MITIGATE",
            "treatment_plan": "Deploy rate limiting and MFA",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
            "status": "OPEN",
            "rationale": "WAF rate limiting deployed",
        },
    )
    assert edit_resp.status_code == 302
    risk.refresh_from_db()
    assert risk.residual_impact == 2
    assert risk.assessments.count() == 2


@pytest.mark.django_db
def test_f10_t1_risk_acceptance_second_line_approval_and_monitoring():
    unit = _make_unit("Acc")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    second_line = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    category = _ref("RISK_CATEGORY", "OPERATIONAL")
    today = timezone.localdate()

    c_owner = _http_client(owner)
    code = _uid("RSK")
    resp = c_owner.post(
        reverse("management:risk-create"),
        data={
            "visibility": "UNIT",
            "code": code,
            "title": "Legacy batch latency",
            "description": "Overnight ETL takes 4 hours",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 4,
            "impact": 4,
            "residual_probability": 3,
            "residual_impact": 3,
            "response": "ACCEPT",
            "treatment_plan": "Monitor SLA nightly",
            "accepted_until": (today + dt.timedelta(days=90)).isoformat(),
            "rationale": "Compensating monitoring in place",
            "next_review": (today + dt.timedelta(days=60)).isoformat(),
            "status": "OPEN",
        },
    )
    assert resp.status_code == 302
    risk = GovernanceRisk.objects.get(unit=unit, code=code)

    c_second = _http_client(second_line)
    detail_resp = c_second.get(reverse("management:risk-detail", args=[risk.pk]))
    assert detail_resp.status_code == 200
    assert "risk-acceptance-decision" in detail_resp.content.decode("utf-8")

    app_resp = c_second.post(
        reverse("management:risk-acceptance-approve", args=[risk.pk]),
        data={"notes": "Accepted by second line"},
    )
    assert app_resp.status_code == 302
    risk.refresh_from_db()
    assert risk.acceptance_approved_by_id == second_line.pk

    mon_resp = c_owner.post(reverse("management:risk-start-monitoring", args=[risk.pk]))
    assert mon_resp.status_code == 302
    risk.refresh_from_db()
    assert risk.status == "MONITORING"


@pytest.mark.django_db
def test_f10_t1_risk_treatment_contingency_plan_lifecycle():
    unit = _make_unit("Treat")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    category = _ref("RISK_CATEGORY", "CONTINUITY")
    today = timezone.localdate()
    svc = _make_service(unit, owner, name="Core ERP", criticality="HIGH")
    cplan = ContinuityPlan.objects.create(
        code=_uid("BCP"),
        title="ERP Failover",
        unit=unit,
        service=svc,
        owner=owner,
        strategy=_ref("CONTINUITY_STRATEGY"),
        activation_criteria="Outage > 30m",
        recovery_procedure="Switch DNS to DR",
        next_review=today + dt.timedelta(days=90),
    )
    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Primary DC power outage",
        description="Single utility feed",
        category=category,
        unit=unit,
        owner=owner,
        probability=3,
        impact=4,
        residual_probability=3,
        residual_impact=3,
        response="MITIGATE",
        treatment_plan="Maintain generator failover",
        next_review=today + dt.timedelta(days=30),
        status="OPEN",
    )

    c = _http_client(owner)
    t_url = reverse("management:risk-treatment", args=[risk.pk])
    assert c.get(t_url).status_code == 200

    create_resp = c.post(
        t_url,
        data={
            "action": "contingency",
            "contingency-title": "Activate DR Generator",
            "contingency-trigger": "Utility grid down > 5 minutes",
            "contingency-actions": "Start diesel backup and fail over ERP",
            "contingency-owner": str(owner.pk),
            "contingency-reserved_amount": "5000.00",
            "contingency-continuity_plan": str(cplan.pk),
        },
    )
    assert create_resp.status_code == 302
    cp = RiskContingencyPlan.objects.get(risk=risk, title="Activate DR Generator")

    act_resp = c.post(
        t_url,
        data={"action": "contingency-activate", "plan": str(cp.pk), "notes": "Grid failed"},
    )
    assert act_resp.status_code == 302
    cp.refresh_from_db()
    assert cp.status == "ACTIVATED"

    close_resp = c.post(
        t_url,
        data={
            "action": "contingency-close",
            "plan": str(cp.pk),
            "used_amount": "1200.00",
            "notes": "Grid restored",
        },
    )
    assert close_resp.status_code == 302
    cp.refresh_from_db()
    assert cp.status == "CLOSED"
    assert cp.used_amount == Decimal("1200.00")


@pytest.mark.django_db
def test_f10_t1_risk_detail_control_posture_exception_and_conforms():
    unit = _make_unit("Posture")
    owner = _make_user(Role.GOVERNANCE_MANAGER, Role.COMPLIANCE_MANAGER, unit=unit)
    assessor = _make_user(Role.COMPLIANCE_MANAGER, unit=unit)
    today = timezone.localdate()

    release = SCFCatalogRelease.objects.create(
        version=_uid("2026"),
        source_hash=_uid("hash") * 4,
        source_name="scf.xlsx",
        summary={},
    )
    domain = SCFDomain.objects.create(release=release, code=_uid("IAC"), name="Identity")
    ctrl1 = SCFControl.objects.create(
        release=release,
        domain=domain,
        code=_uid("IAC-01"),
        title="MFA",
        weight=2,
        content_hash=_uid("h1") * 4,
    )
    ctrl2 = SCFControl.objects.create(
        release=release,
        domain=domain,
        code=_uid("IAC-02"),
        title="PAM",
        weight=3,
        content_hash=_uid("h2") * 4,
    )

    program = ComplianceProgram.objects.create(code=_uid("PRG"), name="Security Program", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        semver="1.0.0",
        state="DRAFT",
        created_by=owner,
    )
    pc1 = ProgramControl.objects.create(baseline=baseline, control=ctrl1, target_maturity=3)
    pc2 = ProgramControl.objects.create(
        baseline=baseline, control=ctrl2, classification="DSR", target_maturity=3
    )
    baseline.state = "ACTIVE"
    baseline.activated_by = owner
    baseline.activated_at = timezone.now()
    baseline.save()
    program.current_baseline = baseline
    program.save()
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Q1 Campaign",
        starts_on=today - dt.timedelta(days=5),
        due_date=today + dt.timedelta(days=30),
        created_by=owner,
    )

    ControlAssessment.objects.create(
        campaign=campaign,
        program_control=pc1,
        executor=assessor,
        reviewer=owner,
        due_date=today + dt.timedelta(days=10),
        result="CONFORMS",
        actual_maturity=3,
        state="APPROVED",
        approved_by=owner,
        approved_at=timezone.now(),
    )
    ControlException.objects.create(
        program_control=pc2,
        justification="Legacy mainframe",
        compensating_controls="Bastion jump host",
        requested_by=owner,
        decided_by=assessor,
        decided_at=timezone.now(),
        valid_until=today + dt.timedelta(days=60),
        status="APPROVED",
    )

    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Privileged access abuse",
        description="Unmonitored root sessions",
        category=_ref("RISK_CATEGORY", "SECURITY"),
        unit=unit,
        owner=owner,
        probability=4,
        impact=4,
        residual_probability=3,
        residual_impact=3,
        response="MITIGATE",
        treatment_plan="Enforce PAM",
        next_review=today + dt.timedelta(days=30),
        status="OPEN",
    )
    risk.program_controls.set([pc1, pc2], through_defaults={"linked_by": owner})

    posture = risk_service.risk_control_posture(risk, owner)
    assert posture["exception_count"] == 1
    results_by_id = {row["id"]: row["result"] for row in posture["controls"]}
    assert results_by_id[str(pc1.pk)] == "CONFORMS"
    assert results_by_id[str(pc2.pk)] == "EXCEPTION"

    resp = _http_client(owner).get(reverse("management:risk-detail", args=[risk.pk]))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert '<span class="ui-badge ui-tone-warning">Exception</span>' in html
    assert '<span class="ui-badge ui-tone-success">Compliant</span>' in html


@pytest.mark.django_db
def test_f10_t1_indicator_and_measurement_approval_workflow():
    unit = _make_unit("Ind")
    preparer = _make_user(Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT, unit=unit)
    reviewer = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    ind_unit = _ref("INDICATOR_UNIT", "PERCENT")
    svc = _make_service(unit, preparer, name="Portal Service")

    c_prep = _http_client(preparer)
    code = _uid("IND")
    create_resp = c_prep.post(
        reverse("management:indicator-create"),
        data={
            "code": code,
            "name": "Portal Uptime",
            "description": "Monthly availability",
            "management_level": "OPERATIONAL",
            "nature": "OUTCOME",
            "unit": str(unit.pk),
            "owner": str(preparer.pk),
            "target_kind": "service",
            "service": str(svc.pk),
            "calculation_method": "Successful checks / total checks * 100",
            "unit_of_measure": str(ind_unit.pk),
            "direction": "AT_LEAST",
            "target_value": "95.00",
            "warning_value": "92.00",
            "periodicity": "MONTHLY",
            "deduction_rule": "NONE",
            "weight": "1.00",
            "active": "on",
        },
    )
    assert create_resp.status_code == 302
    indicator = PerformanceIndicator.objects.get(unit=unit, code=code)
    _authorize_action(unit, indicator=indicator)

    today = timezone.localdate()
    first_of_this_month = today.replace(day=1)
    prev_end = first_of_this_month - dt.timedelta(days=1)
    prev_start = prev_end.replace(day=1)

    m_resp = c_prep.post(
        reverse("management:measurement-create", args=[indicator.pk]),
        data={
            "period_start": prev_start.isoformat(),
            "period_end": prev_end.isoformat(),
            "actual_value": "97.50",
            "deduction_amount": "0.00",
            "source_reference": "Prometheus SLA report",
        },
    )
    assert m_resp.status_code == 302
    measurement = IndicatorMeasurement.objects.get(indicator=indicator)

    sub_resp = c_prep.post(
        reverse("management:measurement-submit", args=[measurement.pk]),
        data={"reviewer": str(reviewer.pk)},
        follow=True,
    )
    assert sub_resp.status_code == 200
    measurement.refresh_from_db()
    assert measurement.state == "REVIEW", [str(m) for m in sub_resp.context["messages"]]

    app_resp = _http_client(reviewer).post(
        reverse("management:measurement-approve", args=[measurement.pk]),
        data={"notes": "Verified"},
    )
    assert app_resp.status_code == 302
    measurement.refresh_from_db()
    assert measurement.state == "APPROVED"

    detail_resp = c_prep.get(reverse("management:indicator-detail", args=[indicator.pk]))
    assert detail_resp.status_code == 200


@pytest.mark.django_db
def test_f10_t1_continuity_plan_approval_and_exercise_completion():
    unit = _make_unit("BCP")
    owner = _make_user(Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT, unit=unit)
    reviewer = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    svc = _make_service(unit, owner, name="Authentication Service", criticality="HIGH")
    strategy = _ref("CONTINUITY_STRATEGY")
    ex_type = _ref("EXERCISE_TYPE")
    today = timezone.localdate()

    c_owner = _http_client(owner)
    code = _uid("BCP")
    create_resp = c_owner.post(
        reverse("management:continuity-create"),
        data={
            "code": code,
            "title": "IdP Continuity Plan",
            "service": str(svc.pk),
            "owner": str(owner.pk),
            "strategy": str(strategy.pk),
            "activation_criteria": "Outage > 15m",
            "recovery_procedure": "Promote standby node",
            "communication_plan": "Notify incident response channel",
            "next_review": (today + dt.timedelta(days=120)).isoformat(),
        },
    )
    assert create_resp.status_code == 302, getattr(create_resp.context.get("form"), "errors", None)
    plan = ContinuityPlan.objects.get(code=code)

    sub_resp = c_owner.post(
        reverse("management:continuity-submit", args=[plan.pk]),
        data={"reviewer": str(reviewer.pk)},
    )
    assert sub_resp.status_code == 302

    app_resp = _http_client(reviewer).post(
        reverse("management:continuity-approve", args=[plan.pk]),
        data={"notes": "Approved continuity plan"},
    )
    assert app_resp.status_code == 302
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    _authorize_action(unit, continuity_plan=plan)

    ex_resp = c_owner.post(
        reverse("management:continuity-exercise-create", args=[plan.pk]),
        data={
            "exercise_type": str(ex_type.pk),
            "scheduled_for": today.isoformat(),
            "led_by": str(owner.pk),
        },
    )
    assert ex_resp.status_code == 302
    exercise = ContinuityExercise.objects.get(plan=plan)

    comp_resp = c_owner.post(
        reverse("management:continuity-exercise-complete", args=[exercise.pk]),
        data={
            "occurred_on": today.isoformat(),
            "outcome": "SUCCESS",
            "achieved_rto_hours": 1,
            "achieved_rpo_hours": 0,
            "findings": "Recovered in 20m",
        },
    )
    assert comp_resp.status_code == 302
    exercise.refresh_from_db()
    assert exercise.outcome == "SUCCESS"


# ==============================================================================
# Feature #11: Governance BPM / BPMS Engine & Releases (6 Tier-1 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f11_t1_bpm_full_improvement_cycle_adopt_and_verify():
    unit = _make_unit("BPM")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    process = _make_process(unit, arch1, name="Incident Handling", criticality="MEDIUM")
    c1 = _http_client(arch1)
    c2 = _http_client(arch2)
    due = (timezone.localdate() + dt.timedelta(days=30)).isoformat()

    start_resp = c1.post(
        reverse("management:bpm-start", args=[process.pk]),
        data={
            "title": "Streamline triage",
            "problem": "Slow handoff",
            "expected_outcome": "Faster MTTR",
            "due_date": due,
        },
    )
    assert start_resp.status_code == 302
    cycle = ProcessCycle.objects.get(process=process)

    edit_resp = c1.post(
        reverse("management:bpm-edit", args=[cycle.pk]),
        data={
            "title": cycle.title,
            "problem": cycle.problem,
            "expected_outcome": cycle.expected_outcome,
            "due_date": due,
            "analysis": "Root cause: manual routing",
            "baseline_evidence": "MTTR 4h",
            "version": cycle.version,
        },
    )
    assert edit_resp.status_code == 302

    as_is = cycle.revisions.get(purpose="AS_IS")
    assert (
        c1.post(
            reverse("management:bpm-model", args=[as_is.pk]),
            data={"operation": "submit", "evidence": "Current process mapped", "version": as_is.version},
        ).status_code
        == 302
    )
    as_is.refresh_from_db()
    assert (
        c2.post(
            reverse("management:bpm-model", args=[as_is.pk]),
            data={"operation": "approve", "evidence": "AS IS verified", "version": as_is.version},
        ).status_code
        == 302
    )

    cycle.refresh_from_db()
    assert cycle.state == "DESIGN"
    assert ProcessBaselineAdoption.objects.filter(revision=as_is).exists()

    # Add required task implementation referral + non-blocking improvement
    task_ref_resp = c1.post(
        reverse("management:bpm-referral", args=[cycle.pk, "task"]),
        data={"mode": "create", "reason": "Update triage routing", "required": "on"},
    )
    assert task_ref_resp.status_code == 302
    ref_resp = c1.post(
        reverse("management:bpm-referral", args=[cycle.pk, "improvement"]),
        data={"mode": "create", "reason": "Automate assignment", "required": ""},
    )
    assert ref_resp.status_code == 302
    to_be = cycle.revisions.get(purpose="TO_BE")
    assert (
        c1.post(
            reverse("management:bpm-model", args=[to_be.pk]),
            data={"operation": "submit", "evidence": "Target process ready", "version": to_be.version},
        ).status_code
        == 302
    )
    to_be.refresh_from_db()
    assert (
        c2.post(
            reverse("management:bpm-model", args=[to_be.pk]),
            data={"operation": "approve", "evidence": "TO BE approved", "version": to_be.version},
        ).status_code
        == 302
    )

    for delivery in cycle.deliveries.filter(kind="task").select_related("task"):
        if delivery.task:
            delivery.task.status = TaskStatus.DONE
            delivery.task.save()

    cycle.refresh_from_db()
    assert cycle.state == "IMPLEMENT"
    assert (
        c1.post(
            reverse("management:bpm-cycle", args=[cycle.pk]),
            data={"operation": "adopt", "evidence": "Team trained", "version": cycle.version},
        ).status_code
        == 302
    )

    cycle.refresh_from_db()
    assert cycle.state == "MEASURE"
    for delivery in cycle.deliveries.filter(kind="improvement").exclude(improvement=None):
        service_management.record_improvement_action(
            actor=arch1, record=delivery.improvement, notes="Automated assignment"
        )
    ver_resp = c2.post(
        reverse("management:bpm-cycle", args=[cycle.pk]),
        data={
            "operation": "verify",
            "outcome": "EFFECTIVE",
            "evidence": "MTTR dropped",
            "version": cycle.version,
        },
        follow=True,
    )
    assert ver_resp.status_code == 200

    cycle.refresh_from_db()
    assert cycle.state == "CLOSED", (
        ver_resp.redirect_chain,
        getattr(ver_resp.context.get("form"), "errors", None) if ver_resp.context else None,
        [str(m) for m in ver_resp.context["messages"]]
        if ver_resp.context and "messages" in ver_resp.context
        else None,
    )


@pytest.mark.django_db
def test_f11_t1_bpms_executable_model_deploy_and_instance_start():
    unit = _make_unit("BPMS")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch1, name="Access Request", criticality="LOW")
    cycle = bpm_service.start(
        arch1,
        process,
        title="Automate access",
        problem="Email requests",
        expected_outcome="Automated tasking",
        due_date=timezone.localdate() + dt.timedelta(days=20),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch1,
        cycle,
        version=cycle.version,
        values={"analysis": "Manual handoffs", "baseline_evidence": "Current metrics"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    bpm_service.model_decision(arch1, as_is, "submit", "Mapped", as_is.version)
    as_is.refresh_from_db()
    bpm_service.model_decision(arch2, as_is, "approve", "Approved", as_is.version)

    bpm_service.refer(arch1, cycle, kind="task", reason="Automate access", create=True, required=True)
    to_be = cycle.revisions.get(purpose="TO_BE")
    c1 = _http_client(arch1)
    save_resp = c1.post(
        reverse("management:bpm-model-data", args=[to_be.pk]),
        data=json.dumps(
            {"xml": _make_executable_bpmn(process.code, performer_id=arch1.pk), "version": to_be.version}
        ),
        content_type="application/json",
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["problems"] == []

    to_be.refresh_from_db()
    bpm_service.model_decision(arch1, to_be, "submit", "Executable ready", to_be.version)
    to_be.refresh_from_db()
    bpm_service.model_decision(arch2, to_be, "approve", "Approved", to_be.version)
    for delivery in cycle.deliveries.filter(kind="task").select_related("task"):
        if delivery.task:
            delivery.task.status = TaskStatus.DONE
            delivery.task.save()
    cycle.refresh_from_db()
    bpm_service.transition(arch1, cycle, "adopt", evidence="Adopted live", version=cycle.version)

    deployment = ProcessDeployment.objects.get(revision=to_be)
    assert deployment.is_live is True

    start_url = reverse("management:process-instance-start", args=[process.pk])
    assert c1.get(start_url).status_code == 200
    run_resp = c1.post(start_url, data={"business_key": "CASE-001"})
    assert run_resp.status_code == 302
    from core.jobs import handlers, load_handlers
    from core.models import BackgroundJob

    load_handlers()
    for job in BackgroundJob.objects.filter(job_type="bpms.signal"):
        handlers[job.job_type](job.payload)

    inst = ProcessInstance.objects.get(process=process, business_key="CASE-001")
    assert inst.state == "RUNNING"
    assert inst.tokens.filter(state__in=["ACTIVE", "WAITING"]).exists()
    assert Task.objects.filter(source_type="governance.processtoken", source_object_id__isnull=False).exists()


@pytest.mark.django_db
def test_f11_t1_bpms_instance_suspend_resume_and_cancel():
    unit = _make_unit("Inst")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch1, name="Onboarding Flow", criticality="LOW")
    cycle = bpm_service.start(
        arch1,
        process,
        title="Exec flow",
        problem="Manual",
        expected_outcome="Automated",
        due_date=timezone.localdate() + dt.timedelta(days=15),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch1,
        cycle,
        version=cycle.version,
        values={"analysis": "Manual onboarding", "baseline_evidence": "Current SLA"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    bpm_service.model_decision(arch1, as_is, "submit", "OK", as_is.version)
    as_is.refresh_from_db()
    bpm_service.model_decision(arch2, as_is, "approve", "OK", as_is.version)
    bpm_service.refer(arch1, cycle, kind="task", reason="Automated onboarding", create=True, required=True)
    to_be = cycle.revisions.get(purpose="TO_BE")
    to_be = bpm_service.save_revision(
        arch1, to_be, xml=_make_executable_bpmn(process.code, performer_id=arch1.pk), version=to_be.version
    )
    bpm_service.model_decision(arch1, to_be, "submit", "Ready", to_be.version)
    to_be.refresh_from_db()
    bpm_service.model_decision(arch2, to_be, "approve", "Go", to_be.version)
    for delivery in cycle.deliveries.filter(kind="task").select_related("task"):
        if delivery.task:
            delivery.task.status = TaskStatus.DONE
            delivery.task.save()
    cycle.refresh_from_db()
    bpm_service.transition(arch1, cycle, "adopt", evidence="Adopted live", version=cycle.version)

    c1 = _http_client(arch1)
    c1.post(
        reverse("management:process-instance-start", args=[process.pk]), data={"business_key": "CASE-002"}
    )
    inst = ProcessInstance.objects.get(process=process, business_key="CASE-002")

    assert (
        c1.post(
            reverse("management:process-instance-suspend", args=[inst.pk]),
            data={"reason": "Waiting external info"},
        ).status_code
        == 302
    )
    inst.refresh_from_db()
    assert inst.state == "SUSPENDED"

    assert (
        c1.post(
            reverse("management:process-instance-resume", args=[inst.pk]),
            data={"reason": "Info received"},
        ).status_code
        == 302
    )
    inst.refresh_from_db()
    assert inst.state == "RUNNING"

    assert (
        c1.post(
            reverse("management:process-instance-cancel", args=[inst.pk]),
            data={"reason": "Withdrawn by requester"},
        ).status_code
        == 302
    )
    inst.refresh_from_db()
    assert inst.state == "TERMINATED"


@pytest.mark.django_db
def test_f11_t1_builtin_processes_ensure_and_process_steps_view():
    unit = OrganizationUnit.objects.create(code="000" + _uid("ROOT"), name="Root Unit", active=True)
    head = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    jp = JobPosition.objects.create(
        kind=JobPositionKind.CAREER,
        code=_uid("JP"),
        name="ICT Analyst",
        active=True,
    )
    Position.objects.create(
        unit=unit,
        career_position=jp,
        leadership=PositionLeadership.HEAD,
        occupant=head,
    )

    builtin_processes.ensure()
    proc = ITProcess.objects.get(flow_type="procurement")
    assert ITProcess.objects.filter(flow_type="contract-renewal").exists()
    assert any(d.is_live for d in proc.deployments.all())

    resp = _http_client(head).get(reverse("management:process-steps", args=[proc.pk]), follow=True)
    assert resp.status_code == 200


@pytest.mark.django_db
def test_f11_t1_release_version_approve_execute_accept_and_close():
    unit = _make_unit("Rel")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    svc = _make_service(unit, arch1, name="Payments API", criticality="LOW")
    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="General")
    executor = ReleaseExecutor.objects.create(unit=unit, name="Manual Ops", manual=True, enabled=True)

    c1 = _http_client(arch1)
    c2 = _http_client(arch2)
    v_resp = c1.post(
        reverse("management:release-version-create") + f"?target=service:{svc.pk}",
        data={
            "target": f"service:{svc.pk}",
            "label": "1.0.0",
            "notes": "Initial release",
            "content_name": "Payments API",
            "content_description": "Core payments",
            "content_audience": "Internal units",
            "content_request_instructions": "Submit ticket",
            "content_request_url": "https://portal.example.org/payments",
            "content_service_hours": "24x7",
            "content_availability_target": "99.9",
            "content_rto_hours": 4,
            "content_rpo_hours": 1,
            "content_support_contact": "payments@example.org",
        },
    )
    assert v_resp.status_code == 302
    version = ItemVersion.objects.get(service=svc, label="1.0.0")

    assert (
        c2.post(
            reverse("management:release-action", args=["versions", version.pk, "approve-version"]),
            data={},
        ).status_code
        == 302
    )
    version.refresh_from_db()
    assert version.state == "READY"

    r_resp = c1.post(
        reverse("management:release-create", args=["releases"]),
        data={
            "code": _uid("REL"),
            "title": "Release 1.0.0",
            "unit": str(unit.pk),
            "owner": str(arch1.pk),
            "justification": "Scheduled deployment",
            "acceptance_criteria": "Health check 200",
            "communication": "Email notice",
            "deployment_plan": "Deploy container",
            "rollback_plan": "Restore previous image",
        },
    )
    assert r_resp.status_code == 302
    release = Release.objects.order_by("-created_at").first()
    ritem = ReleaseItem.objects.create(release=release, version=version)

    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Prod Deploy",
        target=target,
        executor=executor,
        planned_start=now - dt.timedelta(hours=1),
        planned_end=now + dt.timedelta(hours=2),
        required=True,
    )
    StageItem.objects.create(stage=stage, item=ritem)

    app_rel = c1.post(
        reverse("management:release-action", args=["releases", release.pk, "approve-release"]),
        data={},
        follow=True,
    )
    assert app_rel.status_code == 200
    release.refresh_from_db()
    assert release.state == "APPROVED", [str(m) for m in app_rel.context["messages"]]
    release_task = Task.objects.filter(source_type="release", source_object_id=str(release.pk)).first()
    if release_task is not None:
        _authorize_action(unit, task=release_task)

    exec_rel = c1.post(
        reverse("management:release-action", args=["stages", stage.pk, "execute"]),
        data={},
        follow=True,
    )
    assert exec_rel.status_code == 200

    from integrations.release_models import ReleaseExecution

    stage.refresh_from_db()
    assert stage.executions.filter(state="VERIFYING").exists(), [str(m) for m in exec_rel.context["messages"]]
    ReleaseExecution.objects.filter(stage=stage, state="VERIFYING").update(
        dispatched_at=now - dt.timedelta(minutes=5)
    )
    conf_rel = c1.post(
        reverse("management:release-action", args=["stages", stage.pk, "confirm-result"]),
        data={
            "result": "SUCCEEDED",
            "performed_by": arch1.get_full_name() or arch1.username,
            "performed_at": timezone.localtime(now - dt.timedelta(minutes=1)).isoformat(timespec="minutes")[
                :16
            ],
            "notes": "Deployed manually",
        },
        follow=True,
    )
    assert conf_rel.status_code == 200
    stage.refresh_from_db()
    assert stage.state == "DEPLOYED", [str(m) for m in conf_rel.context["messages"]]

    acc_rel = c1.post(
        reverse("management:release-action", args=["stages", stage.pk, "accept-stage"]),
        data={"notes": "Verified healthy"},
        follow=True,
    )
    assert acc_rel.status_code == 200
    stage.refresh_from_db()
    assert stage.state == "ACCEPTED", [str(m) for m in acc_rel.context["messages"]]

    close_rel = c1.post(
        reverse("management:release-action", args=["releases", release.pk, "close"]),
        data={"notes": "All stages accepted"},
        follow=True,
    )
    assert close_rel.status_code == 200

    release.refresh_from_db()
    assert release.state == "COMPLETED", [str(m) for m in close_rel.context["messages"]]
    assert DeploymentState.objects.get(target_environment=target, service=svc).installed_id == version.pk


@pytest.mark.django_db
def test_f11_t1_release_workspace_and_detail_rendering():
    unit = _make_unit("RelView")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    svc = _make_service(unit, arch, name="Directory", criticality="LOW")
    ver = ItemVersion.objects.create(
        service=svc,
        label="0.1.0",
        unit=unit,
        owner=arch,
        created_by=arch,
        content={
            "name": "Directory",
            "description": "LDAP",
            "audience": "All users",
            "request_instructions": "Open ticket",
            "request_url": "https://portal.example.org/dir",
            "service_hours": "24x7",
            "availability_target": "99.9",
            "rto_hours": 4,
            "rpo_hours": 1,
            "support_contact": "iam@example.org",
        },
    )
    rel = Release.objects.create(
        code=_uid("REL"),
        title="Dir Release",
        unit=unit,
        owner=arch,
        justification="Routine",
        acceptance_criteria="OK",
        communication="None",
        deployment_plan="Deploy",
        rollback_plan="Rollback",
    )
    c = _http_client(arch)
    assert c.get(reverse("management:release-list"), follow=True).status_code == 200
    for kind in ("versions", "targets", "executors"):
        assert c.get(reverse("management:release-workspace", args=[kind]), follow=True).status_code == 200
    assert c.get(reverse("management:release-record", args=["releases", rel.pk])).status_code == 200
    assert c.get(reverse("management:release-record", args=["versions", ver.pk])).status_code == 200


# ==============================================================================
# Feature #12: Governance Contracts, Finance, Acquisitions & Publications (6 Tier-1)
# ==============================================================================


@pytest.mark.django_db
def test_f12_t1_contract_instrument_close_and_reopen_lifecycle():
    unit = _make_unit("Ctr")
    mgr = _make_user(Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="CloudVendor Ltda", category=_ref("SUPPLIER_CATEGORY"))
    today = timezone.localdate()

    c = _http_client(mgr)
    num = _uid("CT")
    resp = c.post(
        reverse("management:contract-create"),
        data={
            "number": num,
            "year": today.year,
            "object": "Cloud hosting services",
            "supplier": str(supplier.pk),
            "unit": str(unit.pk),
            "status": "NORMAL",
            "renewal_decision": "UNDECIDED",
            "phase": "EXECUTION",
        },
    )
    assert resp.status_code == 302
    contract = Contract.objects.get(number=num)

    inst_resp = c.post(
        reverse("management:instrument-create", args=[contract.pk]),
        data={
            "instrument_type": "ORIGINAL",
            "sequence": 0,
            "identifier": f"{num}-ORIG",
            "start_date": today.isoformat(),
            "end_date": (today + dt.timedelta(days=365)).isoformat(),
            "value": "10000.00",
        },
    )
    assert inst_resp.status_code == 302
    contract.refresh_from_db()
    assert contract.current_value == Decimal("10000.00")
    assert contract.current_end_date == today + dt.timedelta(days=365)

    assert (
        c.post(
            reverse("management:contract-close", args=[contract.pk]),
            data={
                "reason": "Term ended",
                "final_objectives": "Delivered cloud hosting SLAs",
                "final_lessons_learned": "Monitor bandwidth quotas earlier",
            },
        ).status_code
        == 302
    )
    contract.refresh_from_db()
    assert contract.status == "CLOSED"

    assert (
        c.post(
            reverse("management:contract-reopen", args=[contract.pk]), data={"reason": "Audit adjustment"}
        ).status_code
        == 302
    )
    contract.refresh_from_db()
    assert contract.status == "NORMAL"


@pytest.mark.django_db
def test_f12_t1_budget_appropriation_supplement_ledger_import_and_projection():
    unit = _make_unit("Fin")
    budget_mgr = _make_user(Role.BUDGET_MANAGER, unit=unit)
    fin_exec = _make_user(Role.FINANCIAL_EXECUTOR, unit=unit)
    supplier = Supplier.objects.create(legal_name="Network Co", category=_ref("SUPPLIER_CATEGORY"))
    contract = Contract.objects.create(
        number=_uid("CT"),
        year=timezone.localdate().year,
        object="WAN Links",
        supplier=supplier,
        unit=unit,
        status="NORMAL",
        phase="EXECUTION",
    )

    c_bm = _http_client(budget_mgr)
    app_code = _uid("LOA")
    year = timezone.localdate().year
    assert (
        c_bm.post(
            reverse("management:finance-appropriation-create"),
            data={
                "fiscal_year": year,
                "unit": str(unit.pk),
                "code": app_code,
                "name": "IT Ops Budget",
                "initial_amount": "10000.00",
                "expense_nature": "339040",
            },
        ).status_code
        == 302
    )
    from governance.finance_models import BudgetAppropriation

    approp = BudgetAppropriation.objects.get(fiscal_year=year, code=app_code)
    assert (
        c_bm.post(
            reverse("management:finance-movement-create", args=[approp.pk]),
            data={
                "kind": "SUPPLEMENT",
                "amount": "2000.00",
                "occurred_on": timezone.localdate().isoformat(),
                "reference": "SUP-01",
                "reason": "Mid-year supplement",
            },
        ).status_code
        == 302
    )
    assert approp.authorized() == Decimal("12000.00")

    csv_body = (
        "entry_type;reference;occurred_on;amount;fiscal_year;contract;appropriation;supplier\n"
        f"COMMITMENT;NE-001;{timezone.localdate().isoformat()};3000.00;{year};{contract.number}/{contract.year};{approp.code};\n"
    ).encode()
    c_fe = _http_client(fin_exec)
    imp_resp = c_fe.post(
        reverse("management:finance-import"),
        data={
            "file": SimpleUploadedFile("ledger.csv", csv_body, content_type="text/csv"),
            "confirm": "1",
        },
    )
    assert imp_resp.status_code in (200, 302)
    assert approp.available() == Decimal("9000.00")

    assert c_bm.get(reverse("management:finance-accrual")).status_code == 200
    assert c_bm.get(reverse("management:finance-export-appropriations")).status_code == 200


@pytest.mark.django_db
def test_f12_t1_contract_csv_import_staging_confirm_and_export():
    unit = _make_unit("Imp")
    mgr = _make_user(Role.CONTRACT_MANAGER, unit=None)
    c = _http_client(mgr)

    tpl = c.get(reverse("management:import-template"))
    assert tpl.status_code == 200

    ct_num = _uid("IMP-CT")
    csv_bytes = (
        f"number;supplier_name;object;unit_code\n{ct_num};Imported Supplier;Imported SLA;{unit.code}\n"
    ).encode()
    up_resp = c.post(
        reverse("management:import-upload"),
        data={"file": SimpleUploadedFile("contracts.csv", csv_bytes, content_type="text/csv")},
    )
    assert up_resp.status_code == 302
    from governance.models import ImportBatch

    batch = ImportBatch.objects.order_by("-created_at").first()
    import_service.stage_import_batch(batch)
    batch.refresh_from_db()
    assert batch.status == "VALIDATED"
    assert batch.summary["INVALID"] == 0

    conf_resp = c.post(reverse("management:import-confirm", args=[batch.pk]))
    assert conf_resp.status_code == 302
    import_service.confirm_import(batch)
    assert Contract.objects.filter(number=ct_num).exists()

    exp_resp = c.post(reverse("management:export-create", args=["CSV"]), data={"resource": "CONTRACTS"})
    assert exp_resp.status_code == 302
    from governance.models import ExportRequest

    exp = ExportRequest.objects.order_by("-created_at").first()
    export_service.generate_export(exp)
    dl = c.get(reverse("management:export-download", args=[exp.pk]))
    assert dl.status_code == 200
    assert ct_num in dl.content.decode("utf-8-sig")


@pytest.mark.django_db
def test_f12_t1_acquisition_catalog_upload_import_and_publish():
    mgr = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    assert profile is not None

    c = _http_client(mgr)
    cat_name = _uid("Catalog")
    resp = c.post(
        reverse("management:acquisition-catalog-create"),
        data={
            "identifier": _uid("ACQ"),
            "name": cat_name,
            "nature": "SERVICES",
            "history_years": 5,
            "description": "Standard catalog",
        },
    )
    assert resp.status_code == 302
    catalog = AcquisitionCatalog.objects.get(name=cat_name)

    csv_data = (
        b"code;description;nature;active;level_1_code;level_1_name\n"
        b"001001;Cloud Compute VM;SERVICES;true;10;Cloud Services\n"
    )
    up = c.post(
        reverse("management:acquisition-upload", args=[catalog.pk]),
        data={
            "profile": str(profile.pk),
            "file": SimpleUploadedFile("acq.csv", csv_data, content_type="text/csv"),
        },
    )
    assert up.status_code == 302
    version = AcquisitionCatalogVersion.objects.get(catalog=catalog)
    acq_service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "READY"

    pub = c.post(reverse("management:acquisition-version", args=[version.pk]))
    assert pub.status_code == 302
    version.refresh_from_db()
    catalog.refresh_from_db()
    assert version.state == "PUBLISHED"
    assert catalog.current_version_id == version.pk


@pytest.mark.django_db
def test_f12_t1_publication_workflow_public_portal_open_data_and_withdraw():
    unit = _make_unit("Pub")
    editor = _make_user(Role.EDITOR, unit=unit)
    publisher = _make_user(Role.PUBLISHER, unit=unit)
    svc = _make_service(unit, editor, name="Public Wi-Fi", criticality="MEDIUM")

    c_ed = _http_client(editor)
    c_pub = _http_client(publisher)
    prep = c_ed.post(
        reverse("management:publication-prepare", args=["SERVICE", svc.pk]),
        data={"title": "Public Wi-Fi", "summary": "Campus Wi-Fi service"},
    )
    assert prep.status_code == 302
    pub = Publication.objects.get(resource_type="SERVICE", resource_id=svc.pk)

    assert (
        c_ed.post(
            reverse("management:publication-submit", args=[pub.pk]), data={"reviewer": str(publisher.pk)}
        ).status_code
        == 302
    )
    assert (
        c_pub.post(
            reverse("management:publication-return", args=[pub.pk]), data={"reason": "Add SLA details"}
        ).status_code
        == 302
    )
    assert (
        c_ed.post(
            reverse("management:publication-submit", args=[pub.pk]), data={"reviewer": str(publisher.pk)}
        ).status_code
        == 302
    )
    assert (
        c_pub.post(
            reverse("management:publication-approve", args=[pub.pk]), data={"notes": "Approved"}
        ).status_code
        == 302
    )

    pub.refresh_from_db()
    assert pub.state == "PUBLISHED"

    anon = _http_client()
    assert anon.get(reverse("public:services")).status_code == 200
    detail = anon.get(reverse("public:service-detail", args=[svc.slug]))
    assert detail.status_code == 200
    assert "Public Wi-Fi" in detail.content.decode("utf-8")

    od_json = anon.get(reverse("public:open-data", args=["services", "json"]))
    assert od_json.status_code == 200
    assert "Public Wi-Fi" in od_json.content.decode("utf-8")

    od_csv = anon.get(reverse("public:open-data", args=["services", "csv"]))
    assert od_csv.status_code == 200

    assert (
        c_pub.post(
            reverse("management:publication-withdraw", args=[pub.pk]), data={"reason": "Retired service"}
        ).status_code
        == 302
    )
    assert anon.get(reverse("public:service-detail", args=[svc.slug])).status_code == 404


@pytest.mark.django_db
def test_f12_t1_contract_performance_review_inspector_workflow():
    unit = _make_unit("Insp")
    inspector = _make_user(Role.CONTRACT_INSPECTOR, unit=unit)
    reviewer = _make_user(Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Support SA", category=_ref("SUPPLIER_CATEGORY"))
    contract = Contract.objects.create(
        number=_uid("CT"),
        year=timezone.localdate().year,
        object="Helpdesk L2",
        supplier=supplier,
        unit=unit,
        status="NORMAL",
        phase="EXECUTION",
    )
    today = timezone.localdate()
    c = _http_client(inspector)
    r = c.post(
        reverse("management:contract-review-create", args=[contract.pk]),
        data={
            "kind": "PERIODIC",
            "period_start": (today - dt.timedelta(days=30)).isoformat(),
            "period_end": today.isoformat(),
            "gross_amount": "1000.00",
            "recommendation": "ACCEPT",
            "summary": "All SLAs met",
        },
    )
    assert r.status_code == 302
    review = ContractPerformanceReview.objects.get(contract=contract)

    assert (
        c.post(
            reverse("management:contract-review-submit", args=[review.pk]),
            data={"reviewer": str(reviewer.pk)},
        ).status_code
        == 302
    )
    assert (
        _http_client(reviewer)
        .post(
            reverse("management:contract-review-approve", args=[review.pk]),
            data={"notes": "Approved"},
        )
        .status_code
        == 302
    )
    review.refresh_from_db()
    assert review.state == "APPROVED"


# ==============================================================================
# Feature #13: Work Management (6 Tier-1 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f13_t1_project_traditional_lifecycle_and_msproject_roundtrip():
    unit = _make_unit("Proj")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    api = _api_client(pm)
    today = timezone.localdate()

    create_resp = api.post(
        "/api/v1/portfolio/projects/",
        data={
            "code": _uid("PRJ"),
            "title": "ERP Migration",
            "description": "Migrate core ERP",
            "unit": str(unit.pk),
            "manager": str(pm.pk),
            "approach": ProjectApproach.TRADITIONAL,
            "planned_start": today.isoformat(),
            "planned_end": (today + dt.timedelta(days=60)).isoformat(),
        },
        format="json",
    )
    assert create_resp.status_code == 201
    project = Project.objects.get(pk=create_resp.json()["id"])
    project.services.add(_make_service(unit, pm, name="ERP Service"))
    _authorize_project(project, pm)

    act_resp = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/activate/",
        data={"justification": "Kickoff"},
        format="json",
    )
    assert act_resp.status_code == 200
    project.refresh_from_db()
    assert project.status == ProjectStatus.ACTIVE

    root_pkg = project.tasks.get(structure_type=TaskStructure.PACKAGE)
    t1 = Task.objects.create(
        project=project,
        unit=unit,
        parent=root_pkg,
        title="Prepare schema",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm,
        start_date=today,
        due_date=today + dt.timedelta(days=3),
        working_duration=3,
        created_by=pm,
    )
    t2 = Task.objects.create(
        project=project,
        unit=unit,
        parent=root_pkg,
        title="Migrate data",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm,
        start_date=today + dt.timedelta(days=5),
        due_date=today + dt.timedelta(days=7),
        working_duration=2,
        created_by=pm,
    )
    Task.objects.create(
        project=project,
        unit=unit,
        parent=root_pkg,
        title="Go-live signoff",
        structure_type=TaskStructure.MILESTONE,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm,
        start_date=today + dt.timedelta(days=8),
        due_date=today + dt.timedelta(days=8),
        working_duration=0,
        created_by=pm,
    )
    TaskDependency.objects.create(predecessor=t1, successor=t2, dependency_type="FS", lag=1, created_by=pm)

    c = _http_client(pm)
    exp = c.get(reverse("management:project-msproject-export", args=[project.pk]))
    assert exp.status_code == 200
    assert "application/xml" in exp["Content-Type"]
    assert b"<PredecessorLink>" in exp.content

    imp = c.post(
        reverse("management:project-msproject-import", args=[project.pk]),
        data={"file": SimpleUploadedFile("schedule.xml", exp.content, content_type="application/xml")},
    )
    assert imp.status_code == 302
    assert "recalculate=1" in imp["Location"]
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True


@pytest.mark.django_db
def test_f13_t1_gantt_simulate_and_apply_propagates_schedule_and_float():
    unit = _make_unit("Gantt")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    base_day = today + dt.timedelta(days=(7 - today.weekday()) % 7)
    project = Project.objects.create(
        code=_uid("PRJ"),
        title="Gantt Flow",
        description="Gantt scheduling",
        unit=unit,
        manager=pm,
        approach=ProjectApproach.TRADITIONAL,
        status=ProjectStatus.PLANNED,
        planned_start=base_day,
        planned_end=base_day + dt.timedelta(days=30),
        gantt_enabled=True,
        created_by=pm,
    )
    _authorize_project(project, pm)
    project.status = ProjectStatus.ACTIVE
    project.save()
    root_pkg = Task.objects.create(
        project=project,
        unit=unit,
        title="Delivery",
        structure_type=TaskStructure.PACKAGE,
        scheduling_mode=SchedulingMode.MANUAL,
        assignee=pm,
        created_by=pm,
    )
    a = Task.objects.create(
        project=project,
        unit=unit,
        parent=root_pkg,
        title="Task A",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm,
        start_date=base_day,
        due_date=base_day + dt.timedelta(days=1),
        working_duration=2,
        created_by=pm,
    )
    b = Task.objects.create(
        project=project,
        unit=unit,
        parent=root_pkg,
        title="Task B",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm,
        start_date=base_day + dt.timedelta(days=2),
        due_date=base_day + dt.timedelta(days=3),
        working_duration=2,
        created_by=pm,
    )
    TaskDependency.objects.create(predecessor=a, successor=b, dependency_type="FS", lag=0, created_by=pm)

    api = _api_client(pm)
    data_resp = api.get(f"/api/v1/portfolio/projects/{project.pk}/gantt/data/")
    assert data_resp.status_code == 200
    gantt_data = data_resp.json()
    version = gantt_data["version"]
    assert any("total_float" in row and "critical" in row for row in gantt_data["tasks"])

    new_start = base_day + dt.timedelta(days=7)
    sim = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/gantt/simulate/",
        data={
            "version": version,
            "operations": [
                {
                    "type": "dates",
                    "ref": str(a.pk),
                    "start": new_start.isoformat(),
                    "end": (new_start + dt.timedelta(days=1)).isoformat(),
                }
            ],
        },
        format="json",
    )
    assert sim.status_code == 200
    sim_data = sim.json()
    assert sim_data["token"]
    assert sim_data["changes"]

    app = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/gantt/apply/",
        data={"version": version, "token": sim_data["token"]},
        format="json",
    )
    assert app.status_code == 200
    b.refresh_from_db()
    assert b.start_date > new_start
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is False


@pytest.mark.django_db
def test_f13_t1_ppm_portfolio_program_hierarchy_and_executive_report():
    unit = _make_unit("PPM")
    pm = _make_user(Role.PROJECT_MANAGER, unit=None)
    today = timezone.localdate()
    p1 = Project.objects.create(
        code=_uid("PRJ"),
        title="Alpha",
        description="Alpha project",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=30),
        created_by=pm,
    )
    _authorize_project(p1, pm)
    p1.status = ProjectStatus.ACTIVE
    p1.save()
    p2 = Project.objects.create(
        code=_uid("PRJ"),
        title="Beta",
        description="Beta project",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=45),
        created_by=pm,
    )
    _authorize_project(p2, pm)
    p2.status = ProjectStatus.ACTIVE
    p2.save()

    api = _api_client(pm)
    port_resp = api.post(
        "/api/v1/portfolio/portfolio-management/portfolio/",
        data={
            "title": "Digital Transformation",
            "description": "Institutional digital portfolio",
            "objective": "Modernize services",
            "unit": str(unit.pk),
            "manager": str(pm.pk),
            "planned_start": today.isoformat(),
            "planned_end": (today + dt.timedelta(days=180)).isoformat(),
        },
        format="json",
    )
    assert port_resp.status_code == 201, port_resp.content
    portfolio = ManagementPortfolio.objects.get(pk=port_resp.json()["id"])

    prog_resp = api.post(
        "/api/v1/portfolio/portfolio-management/program/",
        data={
            "title": "Cloud Modernization",
            "description": "Cloud migration program",
            "objective": "Migrate workloads",
            "unit": str(unit.pk),
            "manager": str(pm.pk),
            "planned_start": today.isoformat(),
            "planned_end": (today + dt.timedelta(days=120)).isoformat(),
        },
        format="json",
    )
    assert prog_resp.status_code == 201, prog_resp.content
    program = Program.objects.get(pk=prog_resp.json()["id"])

    assert api.post(
        f"/api/v1/portfolio/portfolio-management/portfolio/{portfolio.pk}/associations/",
        data={"child_kind": "program", "child_id": str(program.pk)},
        format="json",
    ).status_code in (200, 201)
    assert api.post(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/associations/",
        data={"child_kind": "project", "child_id": str(p1.pk)},
        format="json",
    ).status_code in (200, 201)
    assert api.post(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/management-relationships/",
        data={
            "target_kind": "project",
            "target_id": str(p2.pk),
            "kind": "RELATED",
            "justification": "Shared network upgrade",
        },
        format="json",
    ).status_code in (200, 201)

    rep = api.post(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/status-reports/",
        data={"comment": "On track", "health": "ON_TRACK", "next_steps": "Continue migration"},
        format="json",
    )
    assert rep.status_code == 201
    assert ExecutiveReport.objects.filter(program=program).exists()

    summary = api.get(f"/api/v1/portfolio/portfolio-management/program/{program.pk}/executive-summary/")
    assert summary.status_code == 200


@pytest.mark.django_db
def test_f13_t1_scrum_backlog_sprint_lifecycle_and_velocity():
    unit = _make_unit("Scrum")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    project = Project.objects.create(
        code=_uid("SCR"),
        title="Agile Portal",
        description="Scrum portal",
        unit=unit,
        manager=pm,
        manager_role="SCRUM_MASTER",
        approach=ProjectApproach.SCRUM,
        scrum_enabled=True,
        status=ProjectStatus.PLANNED,
        planned_start=today - dt.timedelta(days=5),
        planned_end=today + dt.timedelta(days=60),
        created_by=pm,
    )
    _authorize_project(project, pm)
    project.status = ProjectStatus.ACTIVE
    project.save()

    api = _api_client(pm)
    b1 = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/scrum/backlog/",
        data={"title": "Auth story", "story_points": 5},
        format="json",
    )
    assert b1.status_code == 201
    item1 = BacklogItem.objects.get(pk=b1.json()["id"])

    b2 = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/scrum/backlog/",
        data={"title": "Dashboard story", "story_points": 3},
        format="json",
    )
    assert b2.status_code == 201

    sp = api.post(
        f"/api/v1/portfolio/projects/{project.pk}/scrum/sprints/",
        data={
            "title": "Sprint 1",
            "goal": "Deliver login",
            "start_date": today.isoformat(),
            "end_date": (today + dt.timedelta(days=14)).isoformat(),
            "capacity_points": 10,
        },
        format="json",
    )
    assert sp.status_code == 201
    sprint = Sprint.objects.get(pk=sp.json()["id"])

    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "allocate", "item": str(item1.pk), "sprint": str(sprint.pk)},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "start", "sprint": str(sprint.pk)},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "complete", "item": str(item1.pk)},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "close", "sprint": str(sprint.pk)},
            format="json",
        ).status_code
        == 200
    )

    scrum_view = api.get(f"/api/v1/portfolio/projects/{project.pk}/scrum/")
    assert scrum_view.status_code == 200
    data = scrum_view.json()
    assert data["sprints"][0]["state"] == "CLOSED"
    assert data["sprints"][0]["completed_points"] == 5
    assert data["average_velocity"] is not None


@pytest.mark.django_db
def test_f13_t1_task_workflow_checklist_and_jql_query_filter():
    unit = _make_unit("Task")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    project = Project.objects.create(
        code=_uid("TSK"),
        title="Ops Enhancements",
        description="Operations",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=30),
        created_by=pm,
    )
    _authorize_project(project, pm)
    project.status = ProjectStatus.ACTIVE
    project.save()
    task = Task.objects.create(
        project=project,
        unit=unit,
        title="Harden TLS ciphers",
        priority=WorkPriority.HIGH,
        assignee=pm,
        due_date=today + dt.timedelta(days=5),
        created_by=pm,
    )
    chk = TaskChecklistItem.objects.create(task=task, title="Update nginx config")

    api = _api_client(pm)
    q_resp = api.get("/api/v1/tasks/", {"query": "priority = HIGH AND assignee = me ORDER BY due"})
    assert q_resp.status_code == 200
    results = q_resp.json().get("results", q_resp.json())
    assert any(row["id"] == str(task.pk) for row in results)

    assert api.post(f"/api/v1/tasks/{task.pk}/checklist/{chk.pk}/toggle/").status_code == 200
    assert (
        api.post(
            f"/api/v1/tasks/{task.pk}/transition/",
            data={"action": "start"},
            format="json",
        ).status_code
        == 200
    )
    assert (
        api.post(
            f"/api/v1/tasks/{task.pk}/transition/",
            data={"action": "done"},
            format="json",
        ).status_code
        == 200
    )

    task.refresh_from_db()
    assert task.status == TaskStatus.DONE
    assert task.percent_complete == 100


@pytest.mark.django_db
def test_f13_t1_flow_planning_calendar_and_reconciliation_run():
    start = dt.date(2026, 5, 4)  # Monday
    holiday = dt.date(2026, 5, 5)  # Tuesday
    calendar = WorkCalendar(exceptions={holiday: False})
    steps = [
        StepDefinition(code="S1", duration_days=2, predecessors=()),
        StepDefinition(code="S2", duration_days=1, predecessors=("S1",)),
    ]
    planned = plan_flow(steps, start=start, today=start, calendar=calendar)
    # S1: Mon May 4 + Wed May 6 (Tue May 5 skipped); S2: Thu May 7
    assert planned["S1"][1] == dt.date(2026, 5, 6)
    assert planned["S2"][0] == dt.date(2026, 5, 7)
    assert schedule_status(planned["S2"][1], dt.date(2026, 5, 10), 1, calendar) == "ON_TRACK"

    res = reconcile_all_tasks()
    assert isinstance(res, dict) and "closed" in res
    call_command("reconcile_work")


# ==============================================================================
# Feature #14: Test Suite Hygiene & Migration Gate Placement (6 Tier-1 tests)
# ==============================================================================


def test_f14_t1_structure_boundary_and_test_isolation_contracts():
    from importlib.util import resolve_name

    production = ("config", "core", "work", "governance", "compliance", "integrations", "deploy")
    apps_list = ("core", "work", "governance", "compliance", "integrations")
    core_shell = {"core/context_processors.py", "core/navigation.py", "core/scheduler.py"}
    domain_edges = {
        ("governance", "work"),
        ("governance", "compliance"),
        ("governance", "integrations"),
        ("work", "governance"),
        ("work", "compliance"),
        ("work", "integrations"),
        ("compliance", "governance"),
        ("compliance", "work"),
        ("integrations", "governance"),
    }

    def _imports(path):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                yield from (alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                pkg = ".".join(path.relative_to(REPO_ROOT).parts[:-1])
                mod = resolve_name("." * node.level + (node.module or ""), pkg) if node.level else node.module
                yield mod
                yield from (f"{mod}.{alias.name}" for alias in node.names)

    for folder in production:
        assert not list((REPO_ROOT / folder).rglob("test_*.py"))
        for py in (REPO_ROOT / folder).rglob("*.py"):
            for mod in _imports(py):
                assert mod != "tests" and not mod.startswith("tests."), f"{py}: {mod}"

    for py in (REPO_ROOT / "tests").rglob("*.py"):
        for mod in _imports(py):
            if mod.startswith("tests."):
                assert not any(p.startswith("test_") for p in mod.split(".")[1:]), f"{py}: {mod}"

    for src in apps_list:
        for py in (REPO_ROOT / src).rglob("*.py"):
            rel = py.relative_to(REPO_ROOT)
            if "migrations" in rel.parts:
                continue
            for mod in _imports(py):
                tgt = mod.split(".")[0]
                if tgt in apps_list and tgt not in {src, "core"}:
                    allowed = str(rel) in core_shell if src == "core" else (src, tgt) in domain_edges
                    assert allowed, f"{rel}: {mod}"


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
def test_f14_t1_portuguese_management_form_labels_and_widget_classes():
    assert ServiceForm().fields["service_type"].label == "Tipo de serviço"
    assert ContractForm().fields["number"].label == "Número"
    assert FinancialEntryForm().fields["entry_type"].label == "Tipo de lançamento"
    assert SupplierForm().fields["legal_name"].label == "Razão social"

    widget = PlanningCycleForm().fields["covered_units"].widget
    assert isinstance(widget, forms.CheckboxSelectMultiple)
    assert "ui-choice" not in widget.attrs.get("class", "")


@pytest.mark.django_db
def test_f14_t1_choice_literals_in_templates_and_app_code_are_valid():
    apps_list = ("core", "work", "governance", "compliance", "integrations")
    enumish = re.compile(r"^[A-Z][A-Z0-9_]*$")
    tpl_cmp = re.compile(r"""\.(\w+)\s*(?:==|!=)\s*['"]([^'"]+)['"]""")
    # Documented non-choice computed vocabularies (parsed from architecture contract)
    choice_literals_src = (REPO_ROOT / "tests" / "architecture" / "test_choice_literals.py").read_text()
    tree = ast.parse(choice_literals_src)
    known_computed: set[tuple[str, str]] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "NOT_CHOICES" for t in node.targets
        ):
            known_computed = ast.literal_eval(node.value)
            break
    assert known_computed

    field_choices: dict[str, set[str]] = {}
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(field, models.CharField) and field.choices:
                field_choices.setdefault(field.name, set()).update(str(v) for v, _ in field.flatchoices)

    enum_values = set()
    for app in apps_list:
        for path in (REPO_ROOT / app).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            mod = importlib.import_module(".".join(path.relative_to(REPO_ROOT).with_suffix("").parts))
            for obj in vars(mod).values():
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, models.Choices)
                    and obj.__module__.startswith(app)
                ):
                    enum_values |= {str(m.value) for m in obj}

    stale = []
    for root in (REPO_ROOT / "templates", REPO_ROOT / "core" / "templates"):
        for path in root.rglob("*.html"):
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                for tag in re.findall(r"\{%-?\s*(?:if|elif)\b.*?%\}", line):
                    for fld, val in tpl_cmp.findall(tag):
                        if (
                            fld in field_choices
                            and enumish.match(val)
                            and val not in field_choices[fld]
                            and val not in enum_values
                            and (fld, val) not in known_computed
                        ):
                            stale.append(f"{path.relative_to(REPO_ROOT)}:{lineno} {fld} == {val!r}")

    assert not stale, stale


@pytest.mark.django_db
def test_f14_t1_styled_model_form_subclasses_instantiate_and_build_presentation():
    import compliance.forms  # noqa: F401
    import governance.grc_forms  # noqa: F401

    form_classes = [*StyledModelForm.__subclasses__(), ImportUploadForm]
    for form_class in form_classes:
        if issubclass(form_class, forms.ModelForm) and form_class._meta.model is None:
            continue
        form = form_class(unit=OrganizationUnit()) if form_class is PositionForm else form_class()
        layout = form_layout(form)
        layout_names = [f.name for s in layout["sections"] for f in s["fields"]]
        assert sorted(layout_names) == sorted(f.name for f in form.visible_fields())
        for field in form:
            field_presentation(field)


def test_f14_t1_migration_replay_tests_placed_under_migrations_and_marked_slow():
    misplaced = []
    for path in (REPO_ROOT / "tests").rglob("test_*.py"):
        rel = path.relative_to(REPO_ROOT)
        if rel.parts[:2] == ("tests", "e2e_review"):
            continue
        source = path.read_text()
        tree = ast.parse(source)
        uses_executor = any(
            isinstance(node, ast.Name) and node.id == "MigrationExecutor" for node in ast.walk(tree)
        )
        if not uses_executor:
            continue
        if rel.parts[:2] == ("tests", "migrations") and path.name != "test_initial_migrations.py":
            continue
        has_postgres = "pytest.mark.postgres" in source
        has_slow = "pytest.mark.slow" in source
        has_migration = "pytest.mark.migration" in source
        if not has_postgres and not (has_slow and has_migration):
            misplaced.append(str(rel))
    assert not misplaced, misplaced


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
def test_f14_t1_shared_form_textareas_and_field_description_rendering():
    from compliance.forms import ProgramForm

    assert ContractInstrumentForm().fields["notes"].widget.attrs["rows"] == 4
    assert ProgramForm().fields["description"].widget.attrs["rows"] == 4

    unit = _make_unit("Desc")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    UserIdentity.objects.filter(user=arch).update(preferred_language="pt-br")
    resp = _http_client(arch).get(reverse("management:service-create"), HTTP_ACCEPT_LANGUAGE="pt-br")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert 'aria-describedby="id_service_type_description"' in body
    assert ">Selecione a classificação do serviço no catálogo.</div>" in body
