"""Tier 2 opaque-box boundary, corner & negative E2E tests for Features #9-#14."""

from __future__ import annotations

import ast
import datetime as dt
import itertools
import json
import tomllib
from decimal import Decimal

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import models
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.form_presentation import form_layout
from core.models import (
    AccessRole,
    GovernanceSettings,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogVersion,
    AcquisitionImportProfile,
)
from governance.finance_models import BudgetAppropriation, BudgetMovement
from governance.forms import PositionForm, StyledModelForm
from governance.grc_forms import ContingencyPlanForm
from governance.models import (
    Application,
    ArchitectureElement,
    ConfigurationItem,
    ContinuityPlan,
    Contract,
    ContractInstrument,
    ExportRequest,
    FinancialEntry,
    GovernanceBody,
    GovernanceRisk,
    ICTPlan,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ImportBatch,
    IndicatorMeasurement,
    ITProcess,
    PerformanceIndicator,
    PlanningAction,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningSolution,
    PlanningSolutionOption,
    PlanningTemplate,
    Product,
    Publication,
    ReferenceValue,
    RiskContingencyPlan,
    RiskPolicy,
    Service,
    Supplier,
    TopologyEdge,
)
from governance.release_models import (
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    VersionDependency,
)
from governance.services import (
    acquisitions as acq_service,
)
from governance.services import (
    bpm as bpm_service,
)
from governance.services import (
    bpms_engine,
    finance_imports,
)
from governance.services import (
    imports as import_service,
)
from governance.services import (
    pdca as pdca_service,
)
from governance.services import (
    planning as planning_service,
)
from governance.services import (
    releases as release_service,
)
from integrations.models import ReleaseExecutor
from tests.support.paths import REPO_ROOT
from work.models import (
    PlanningActionProjectLink,
    Project,
    ProjectApproach,
    ProjectStatus,
    SchedulingMode,
    Task,
    TaskChecklistItem,
    TaskStatus,
    TaskStructure,
    WorkPriority,
)
from work.msproject import import_project
from work.ppm_models import ExecutiveReport, Program
from work.ppm_services import add_relation, transition_group
from work.scrum_models import BacklogItem, Sprint

_SEQ = itertools.count(1)


def _uid(prefix: str = "T2") -> str:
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
    uname = username or _uid("t2user").lower()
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
        code=code, name=f"Committee {code}", unit=unit, chair=chair, active=True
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
        work_plan="Run workshops",
        preparation_visibility="INTERNAL",
        work_start=today - dt.timedelta(days=30),
        work_end=today + dt.timedelta(days=30),
        previous_plan_results="Baseline established",
        ict_organization="Central IT unit",
        execution_capacity="Sized for delivery",
        diagnosis_visibility="INTERNAL",
        created_by=actor,
    )


def _create_cycle_with_action(manager, approver, unit):
    _ensure_brl()
    body = _make_body(approver)
    template = PlanningTemplate.objects.get(code="STANDARD")
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Cycle T2",
        mode="CONSOLIDATED",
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
    plan = cycle.plans.get(kind="CONSOLIDATED")
    today = timezone.localdate()
    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=_make_foundation(cycle, manager),
        revision=1,
        semver="1.0.0",
        start_date=today - dt.timedelta(days=5),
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
        title="Objective 1",
        description="Objective desc",
        target_description="100% achieved",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=manager,
    )
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code="G-1",
        title="Goal 1",
        description="Goal desc",
        target_description="100%",
        target_date=today + dt.timedelta(days=90),
        owner=manager,
    )
    sol = PlanningSolution.objects.create(
        plan_revision=rev,
        code="S-1",
        title="Sol 1",
        description="Sol desc",
        owner=manager,
        unit=unit,
        analysis_reason="Perf",
    )
    opt = PlanningSolutionOption.objects.create(
        solution=sol,
        title="Opt 1",
        approach="REUSE",
        description="Desc",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="None",
        person_days=5,
        initial_cost=Decimal("1000.00"),
    )
    sol.selected_option = opt
    sol.state = "SELECTED"
    sol.save()
    action = PlanningAction.objects.create(
        plan_revision=rev,
        code="A-1",
        title="Execute Upgrade",
        description="Action desc",
        owner=manager,
        solution=sol,
        execution_scope="Core network",
        goal=goal,
        execution_unit=unit,
        planned_start=today - dt.timedelta(days=1),
        planned_end=today + dt.timedelta(days=30),
        estimated_cost=Decimal("1000.00"),
    )
    return cycle, rev, action


def _make_service(unit, owner, *, name="Core Service", criticality="LOW"):
    return Service.objects.create(
        name=name,
        service_type="BUSINESS",
        description=f"{name} description",
        unit=unit,
        owner=owner,
        criticality=criticality,
        lifecycle="ACTIVE",
    )


def _make_process(unit, owner, *, name="Core Process", criticality="LOW"):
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


def _authorize_project(project):
    from governance.services.planning_solutions import execution_scope_snapshot

    _ensure_brl()
    unit = project.unit
    today = timezone.localdate()
    chair = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    planner = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    body = _make_body(chair)
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Exec Gate T2",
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


def _authorize_indicator(indicator):
    _ensure_brl()
    unit = indicator.unit
    today = timezone.localdate()
    chair = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    planner = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    body = _make_body(chair)
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Ind Gate T2",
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
    plan = ICTPlan.objects.create(cycle=cycle, kind="CONSOLIDATED", code=_uid("PLN"), title="Ind Plan")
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
        title="Monitor Objective",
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
        title="Monitor",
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
        title="Monitor Indicator",
        description="Action",
        owner=planner,
        solution=sol,
        execution_scope="Full scope",
        goal=goal,
        execution_unit=unit,
        planned_start=rev.start_date,
        planned_end=rev.end_date,
    )
    action.linked_indicators.add(indicator)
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


def _authorize_action(unit, *, task=None):
    from governance.services.planning_solutions import execution_scope_snapshot
    from work.models import PlanningActionTaskLink

    _ensure_brl()
    today = timezone.localdate()
    chair = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    planner = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    body = _make_body(chair)
    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="Action Gate T2",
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
    <startEvent id="StartEvent_1" name="Start"><outgoing>Flow_1</outgoing></startEvent>
    <userTask id="UserTask_1" name="Task" govtic:performer="user:{performer_id}">
      <incoming>Flow_1</incoming><outgoing>Flow_2</outgoing>
    </userTask>
    <endEvent id="EndEvent_1" name="End"><incoming>Flow_2</incoming></endEvent>
    <sequenceFlow id="Flow_1" sourceRef="StartEvent_1" targetRef="UserTask_1"/>
    <sequenceFlow id="Flow_2" sourceRef="UserTask_1" targetRef="EndEvent_1"/>
  </process>
</definitions>"""


# ==============================================================================
# Feature #9: Governance IT Planning, PDCA, Value & Architecture (6 Tier-2 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f9_t2_planning_sod_self_approval_and_self_authorization_rejected():
    from governance.models import (
        GuidingDocument,
        GuidingDocumentRevision,
        ICTObjectiveAlignment,
        InstitutionalObjective,
        InstitutionalObjectiveVersion,
        PlanningCriticalSuccessFactor,
        PlanningGuidingDocument,
        PlanningIndicatorCommitment,
        PlanningNeed,
        PlanningNeedAlignment,
        PlanningNeedCampaign,
        PlanningPrinciple,
        PlanningPriorityCriterion,
        PlanningRisk,
        PlanningSolutionAssessment,
    )
    from governance.services import planning_assurance, planning_solutions, planning_value

    unit = _make_unit("SoDPlan")
    manager = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    _ensure_brl()
    body = _make_body(approver)
    template = PlanningTemplate.objects.get(code="STANDARD")
    today = timezone.localdate()

    cycle = PlanningCycle.objects.create(
        code=_uid("CYC"),
        title="SoD Plan Cycle",
        mode="CONSOLIDATED",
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
    plan = cycle.plans.get(kind="CONSOLIDATED")

    foundation = _make_foundation(cycle, manager)
    gd = GuidingDocument.objects.create(code=_uid("GD"), kind="INSTITUTIONAL_PLAN", unit=None, owner=manager)
    gd_rev = GuidingDocumentRevision.objects.create(
        document=gd,
        revision=1,
        semver="1.0.0",
        state="DRAFT",
        title="Institutional Plan",
        summary="PDI",
        issuer="Board",
        reference="RES-SOD-01",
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
        title="Expand service reliability",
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
    c_mgr = _http_client(manager)
    c_app = _http_client(approver)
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
                "reference": "ACT-SOD-W1",
                "decided_on": today.isoformat(),
                "opinion": "Work plan approved",
                "evidence": SimpleUploadedFile(
                    "work-plan.pdf", _make_pdf_bytes(), content_type="application/pdf"
                ),
            },
        ).status_code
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
        title="SoD Needs Campaign",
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
        c_app.post(
            reverse("management:planning-foundation-decide", args=[foundation.pk, "inventory"]),
            data={
                "outcome": "APPROVED",
                "reference": "ACT-SOD-I1",
                "decided_on": today.isoformat(),
                "opinion": "Inventory approved",
                "evidence": SimpleUploadedFile(
                    "inventory.pdf", _make_pdf_bytes(), content_type="application/pdf"
                ),
            },
        ).status_code
        == 302
    )
    foundation.refresh_from_db()
    assert foundation.state == "READY"

    rev = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        semver="1.0.0",
        start_date=today - dt.timedelta(days=5),
        end_date=today + dt.timedelta(days=180),
        next_review=today + dt.timedelta(days=90),
        presentation="Draft",
        introduction="Intro",
        no_personnel_reason="Covered by existing team",
        no_budget_reason="Covered by existing operational ceiling",
        created_by=manager,
    )
    obj = ICTStrategicObjective.objects.create(code=_uid("OBJ"), unit=unit)
    obj_ver = ICTStrategicObjectiveVersion.objects.create(
        objective=obj,
        plan_revision=rev,
        title="Increase digital reliability",
        description="Objective desc",
        target_description="99.9% availability",
        start_date=rev.start_date,
        target_date=rev.end_date,
        owner=manager,
    )
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=obj_ver,
        institutional_objective_version=inst_obj_ver,
        contribution="Turns institutional reliability into measurable availability",
    )
    ind = PerformanceIndicator.objects.create(
        code=_uid("IND"),
        name="Availability",
        description="Availability of critical services",
        unit=unit,
        owner=manager,
        objective=obj,
        unit_of_measure=_ref("INDICATOR_UNIT"),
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
    goal = PlanningGoal.objects.create(
        plan_revision=rev,
        strategic_objective=obj_ver,
        code="G-1",
        title="Goal 1",
        description="Goal desc",
        target_description="99.9%",
        target_date=today + dt.timedelta(days=90),
        owner=manager,
    )
    goal.indicator_commitments.add(commitment)
    action = PlanningAction.objects.create(
        plan_revision=rev,
        code="A-1",
        title="Execute Upgrade",
        description="Action desc",
        owner=manager,
        execution_scope="Core network",
        goal=goal,
        execution_unit=unit,
        planned_start=today - dt.timedelta(days=1),
        planned_end=today + dt.timedelta(days=30),
        estimated_cost=Decimal("0.00"),
        preliminary_analysis="Catalog and alternatives assessed",
        monitoring_method="Monthly review",
        handover_requirements="Operational runbook and team handover",
    )
    need.refresh_from_db()
    solution = planning_solutions.save_solution(
        manager,
        PlanningSolution(),
        {
            "plan_revision": rev,
            "code": action.code,
            "title": action.title,
            "description": action.description,
            "owner": manager,
            "unit": unit,
            "needs": [need],
            "goals": [goal],
            "analysis_reason": "Perf",
            "visibility": action.visibility,
            "reconciliation": "No extra budget required",
        },
    )
    action.solution = solution
    action.save(update_fields=["solution", "updated_at"])
    action.needs.add(need)
    opt = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Opt 1",
        approach="REUSE",
        description="Desc",
        expected_benefit="Benefit",
        risks="Low",
        assumptions="None",
        person_days=5,
        initial_cost=Decimal("0.00"),
    )
    assessment = planning_assurance.save_assessment(
        manager,
        PlanningSolutionAssessment(),
        {
            "plan_revision": rev,
            "solution": solution,
            "option": opt,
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
        opt,
        "Alternatives assessed and option selected",
    )
    PlanningCriticalSuccessFactor.objects.create(
        plan_revision=rev,
        title="Executive sponsorship",
        description="Active governance oversight",
    )
    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Schedule risk",
        description="Delivery schedule delay",
        category=_ref("RISK_CATEGORY"),
        unit=unit,
        owner=manager,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response="MITIGATE",
        treatment_plan="Weekly milestone tracking",
        next_review=today + dt.timedelta(days=30),
        status="OPEN",
    )
    PlanningRisk.objects.create(
        plan_revision=rev,
        action=action,
        code="R-1",
        title="Schedule risk",
        description="Delivery schedule delay",
        probability=3,
        impact=3,
        response="MITIGATE",
        treatment="Weekly milestone tracking",
        owner=manager,
        due_date=rev.end_date,
        linked_risk=risk,
    )

    with pytest.raises(ValidationError) as sod_exc:
        planning_service.submit_plan_revision(rev, manager, manager)
    assert "decision recorder must differ" in str(sod_exc.value).lower()
    rev.refresh_from_db()
    assert rev.state == "DRAFT"

    auth = pdca_service.request_authorization(
        actor=manager,
        action=action,
        justification="Emergency rollout",
        scope="Core network",
        regularize_by=today + dt.timedelta(days=10),
    )
    resp = c_mgr.post(
        reverse("management:planning-authorization-decide", args=[rev.pk, auth.pk]),
        data={
            "outcome": "yes",
            "reference": "AUTH-SOD-01",
            "decided_on": today.isoformat(),
            "opinion": "Self approve attempt",
            "evidence": SimpleUploadedFile("auth-sod.pdf", _make_pdf_bytes(), content_type="application/pdf"),
        },
    )
    assert resp.status_code == 200
    assert "The decision recorder must differ from the submitter." in resp.content.decode("utf-8")
    auth.refresh_from_db()
    assert auth.decision == "PENDING"

    resp_ok = c_app.post(
        reverse("management:planning-authorization-decide", args=[rev.pk, auth.pk]),
        data={
            "outcome": "yes",
            "reference": "AUTH-OK-01",
            "decided_on": today.isoformat(),
            "opinion": "Independent committee approval",
            "evidence": SimpleUploadedFile("auth-ok.pdf", _make_pdf_bytes(), content_type="application/pdf"),
        },
    )
    assert resp_ok.status_code == 302
    auth.refresh_from_db()
    assert auth.decision == "APPROVED"

    planning_service.submit_plan_revision(rev, manager, approver)
    rev.refresh_from_db()
    assert rev.state == "APPRAISAL"


@pytest.mark.django_db
def test_f9_t2_pdca_action_edit_invalidates_urgent_authorization():
    unit = _make_unit("AuthInv")
    manager = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    _, _, action = _create_cycle_with_action(manager, approver, unit)
    today = timezone.localdate()

    auth = pdca_service.request_authorization(
        actor=manager,
        action=action,
        justification="Urgent cutover",
        scope="Core network",
        regularize_by=today + dt.timedelta(days=10),
    )
    pdca_service.decide_authorization(
        actor=approver,
        authorization=auth,
        approve=True,
        reference="AUTH-01",
        evidence=SimpleUploadedFile("auth.pdf", _make_pdf_bytes(), content_type="application/pdf"),
        decided_on=today,
        opinion="Approved",
    )
    assert pdca_service.action_authorized(action, on_date=today) is True

    action.title = "Modified scope after authorization"
    action.estimated_cost = Decimal("99999.00")
    action.save()

    assert pdca_service.action_authorized(action, on_date=today) is False
    with pytest.raises(ValidationError) as exc_info:
        pdca_service.require_actions(PlanningAction.objects.filter(pk=action.pk), on_date=today)
    assert any(err.code == "planning_coverage" for err in exc_info.value.error_list)


@pytest.mark.django_db
def test_f9_t2_architecture_capture_fails_with_stale_or_unverified_and_cross_unit_denied():
    unit = _make_unit("ArchU1")
    other_unit = _make_unit("ArchU2")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=other_unit)
    today = timezone.localdate()

    elem = ArchitectureElement.objects.create(
        unit=unit,
        owner=arch1,
        code="EA-STALE",
        title="Core DB",
        kind="INTERFACE",
        visibility="INTERNAL",
        description="Primary database",
        source_evidence="CMDB",
        next_review=today + dt.timedelta(days=60),
    )
    c1 = _http_client(arch1)
    assert (
        c1.post(
            reverse("management:architecture-command", args=["elements", elem.pk, "verify"]),
            data={"evidence": "Reviewed"},
        ).status_code
        == 302
    )
    elem.refresh_from_db()
    assert elem.state == "VERIFIED"

    # Editing verified element resets it to DRAFT (not current)
    assert (
        c1.post(
            reverse("management:architecture-edit", args=["elements", elem.pk]),
            data={
                "unit": str(unit.pk),
                "owner": str(arch1.pk),
                "title": "Core DB Updated",
                "visibility": "INTERNAL",
                "kind": "INTERFACE",
                "code": "EA-STALE",
                "description": "Updated description",
                "source_evidence": "CMDB",
                "next_review": (today + dt.timedelta(days=60)).isoformat(),
            },
        ).status_code
        == 302
    )
    elem.refresh_from_db()
    assert elem.state == "DRAFT"

    cap_resp = c1.post(
        reverse("management:architecture-capture"),
        data={"unit": str(unit.pk), "title": "Should Fail"},
    )
    assert cap_resp.status_code == 200
    assert "Verify" in cap_resp.content.decode("utf-8")

    c2 = _http_client(arch2)
    assert c2.get(reverse("management:architecture-detail", args=["elements", elem.pk])).status_code in (
        403,
        404,
    )


@pytest.mark.django_db
def test_f9_t2_topology_edge_self_loop_invalid_pair_and_cycle_rejected():
    unit = _make_unit("TopoErr")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    s1 = _make_service(unit, arch, name="Svc 1")
    a1 = Application.objects.create(
        name="App 1", description="A1", unit=unit, owner=arch, criticality="LOW", lifecycle="ACTIVE"
    )
    ci1 = ConfigurationItem.objects.create(
        name="CI 1", description="C1", unit=unit, owner=arch, criticality="LOW", lifecycle="ACTIVE"
    )
    sup = Supplier.objects.create(legal_name="Sup 1", category=_ref("SUPPLIER_CATEGORY"))
    c = _http_client(arch)

    # Self-loop
    r_self = c.post(
        reverse("management:edge-create"),
        data={
            "source": str(s1.topology_node.pk),
            "relation": "DEPENDS_ON",
            "target": str(s1.topology_node.pk),
        },
    )
    assert r_self.status_code == 200
    assert not TopologyEdge.objects.filter(source=s1.topology_node, target=s1.topology_node).exists()

    # Invalid pair (SUPPLIER -> BUSINESS_SERVICE)
    r_pair = c.post(
        reverse("management:edge-create"),
        data={
            "source": str(sup.topology_node.pk),
            "relation": "DEPENDS_ON",
            "target": str(s1.topology_node.pk),
        },
    )
    assert r_pair.status_code == 200
    assert not TopologyEdge.objects.filter(source=sup.topology_node, target=s1.topology_node).exists()

    # 3-node cycle: Service -> App -> CI -> Service
    assert (
        c.post(
            reverse("management:edge-create"),
            data={
                "source": str(s1.topology_node.pk),
                "relation": "DEPENDS_ON",
                "target": str(a1.topology_node.pk),
            },
        ).status_code
        == 302
    )
    assert (
        c.post(
            reverse("management:edge-create"),
            data={
                "source": str(a1.topology_node.pk),
                "relation": "HOSTED_ON",
                "target": str(ci1.topology_node.pk),
            },
        ).status_code
        == 302
    )
    r_cycle = c.post(
        reverse("management:edge-create"),
        data={
            "source": str(ci1.topology_node.pk),
            "relation": "DEPENDS_ON",
            "target": str(s1.topology_node.pk),
        },
    )
    assert r_cycle.status_code == 200
    assert not TopologyEdge.objects.filter(source=ci1.topology_node, target=s1.topology_node).exists()


@pytest.mark.django_db
def test_f9_t2_portfolio_retirement_blocked_by_topology_dependent_or_blank_reason():
    unit = _make_unit("Retire")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    product = Product.objects.create(
        name="Shared Auth",
        description="SSO",
        unit=unit,
        owner=arch,
        criticality="HIGH",
        lifecycle="ACTIVE",
    )
    svc = _make_service(unit, arch, name="HR Portal", criticality="HIGH")
    TopologyEdge.objects.create(source=svc.topology_node, relation="DEPENDS_ON", target=product.topology_node)

    c = _http_client(arch)
    r_no_reason = c.post(
        reverse("management:product-lifecycle", args=[product.pk]),
        data={"target": "RETIRED", "reason": ""},
    )
    assert r_no_reason.status_code == 302
    product.refresh_from_db()
    assert product.lifecycle == "ACTIVE"

    r_blocked = c.post(
        reverse("management:product-lifecycle", args=[product.pk]),
        data={"target": "RETIRED", "reason": "Decommission"},
        follow=True,
    )
    assert "depend" in r_blocked.content.decode("utf-8").lower()
    product.refresh_from_db()
    assert product.lifecycle == "ACTIVE"


@pytest.mark.django_db
def test_f9_t2_architecture_verify_past_review_date_and_blank_evidence_rejected():
    unit = _make_unit("ArchVal")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    today = timezone.localdate()
    elem = ArchitectureElement.objects.create(
        unit=unit,
        owner=arch,
        code="EA-PAST",
        title="Old Element",
        kind="INTERFACE",
        visibility="INTERNAL",
        description="Legacy server",
        source_evidence="Inventory",
        next_review=today - dt.timedelta(days=5),
    )
    c = _http_client(arch)

    r_blank = c.post(
        reverse("management:architecture-command", args=["elements", elem.pk, "verify"]),
        data={"evidence": ""},
    )
    assert r_blank.status_code == 200
    elem.refresh_from_db()
    assert elem.state == "DRAFT"

    r_past = c.post(
        reverse("management:architecture-command", args=["elements", elem.pk, "verify"]),
        data={"evidence": "Reviewed today"},
    )
    assert r_past.status_code == 200
    elem.refresh_from_db()
    assert elem.state == "DRAFT"


# ==============================================================================
# Feature #10: Governance GRC, Risks, Oversight & Indicators (6 Tier-2 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f10_t2_contingency_plan_form_instantiation_and_unit_boundary():
    # Contract: StyledModelForm subclasses must support zero-arg introspection without TypeError.
    zero_arg_form = ContingencyPlanForm()
    assert "title" in zero_arg_form.fields

    u1 = _make_unit("GRC1")
    u2 = _make_unit("GRC2")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=u1)
    owner2 = _make_user(Role.GOVERNANCE_MANAGER, unit=u2)
    today = timezone.localdate()
    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Service outage",
        description="DB crash",
        category=_ref("RISK_CATEGORY", "CONTINUITY"),
        unit=u1,
        owner=owner,
        probability=3,
        impact=4,
        residual_probability=3,
        residual_impact=3,
        response="MITIGATE",
        treatment_plan="Failover",
        next_review=today + dt.timedelta(days=30),
        status="OPEN",
    )
    svc2 = _make_service(u2, owner2, name="Other Svc")
    cp_other = ContinuityPlan.objects.create(
        code=_uid("BCP"),
        title="Other Unit Plan",
        unit=u2,
        service=svc2,
        owner=owner2,
        strategy=_ref("CONTINUITY_STRATEGY"),
        activation_criteria="Down",
        recovery_procedure="Restore",
        next_review=today + dt.timedelta(days=60),
    )

    form = ContingencyPlanForm(
        data={
            "title": "Cross-unit attempt",
            "trigger": "Outage",
            "actions": "Recover",
            "owner": str(owner.pk),
            "continuity_plan": str(cp_other.pk),
        },
        risk=risk,
    )
    assert not form.is_valid()
    assert "continuity_plan" in form.errors

    resp = _http_client(owner).post(
        reverse("management:risk-treatment", args=[risk.pk]),
        data={
            "action": "contingency",
            "contingency-title": "Missing fields",
            "contingency-trigger": "",
            "contingency-actions": "",
            "contingency-owner": str(owner.pk),
        },
    )
    assert resp.status_code == 200
    assert RiskContingencyPlan.objects.filter(risk=risk).count() == 0


@pytest.mark.django_db
def test_f10_t2_risk_acceptance_sod_above_capacity_and_missing_terms_rejected():
    unit = _make_unit("RiskCap")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    category = _ref("RISK_CATEGORY", "SECURITY")
    today = timezone.localdate()
    c = _http_client(owner)

    # CRITICAL (5x5=25) cannot be accepted under default policy
    r_crit = c.post(
        reverse("management:risk-create"),
        data={
            "visibility": "UNIT",
            "code": _uid("RSK"),
            "title": "Critical exposure",
            "description": "Unpatched RCE",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 5,
            "impact": 5,
            "residual_probability": 5,
            "residual_impact": 5,
            "response": "ACCEPT",
            "treatment_plan": "Accept",
            "accepted_until": (today + dt.timedelta(days=30)).isoformat(),
            "rationale": "Cannot fix",
            "next_review": (today + dt.timedelta(days=15)).isoformat(),
            "status": "OPEN",
        },
    )
    assert r_crit.status_code == 200
    assert "cannot be accepted" in r_crit.content.decode("utf-8").lower()

    # HIGH acceptance missing accepted_until & rationale
    r_missing = c.post(
        reverse("management:risk-create"),
        data={
            "visibility": "UNIT",
            "code": _uid("RSK"),
            "title": "Missing terms",
            "description": "Test",
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 4,
            "impact": 4,
            "residual_probability": 3,
            "residual_impact": 4,
            "response": "ACCEPT",
            "treatment_plan": "Accept",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
            "status": "OPEN",
        },
    )
    assert r_missing.status_code == 200

    # Owner cannot self-approve own accepted HIGH risk
    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Self approve test",
        description="High risk",
        category=category,
        unit=unit,
        owner=owner,
        probability=4,
        impact=4,
        residual_probability=3,
        residual_impact=4,
        response="ACCEPT",
        treatment_plan="Accept with monitoring",
        next_review=today + dt.timedelta(days=60),
        status="OPEN",
    )
    r_sod = c.post(reverse("management:risk-acceptance-approve", args=[risk.pk]), follow=True)
    assert "other than the owner" in r_sod.content.decode("utf-8").lower()
    risk.refresh_from_db()
    assert risk.acceptance_approved_at is None


@pytest.mark.django_db
def test_f10_t2_risk_non_owner_treatment_edit_and_closure_without_rationale_rejected():
    unit = _make_unit("RiskOwn")
    owner = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    other_mgr = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    category = _ref("RISK_CATEGORY", "OPERATIONAL")
    today = timezone.localdate()
    risk = GovernanceRisk.objects.create(
        code=_uid("RSK"),
        title="Capacity saturation",
        description="Storage at 85%",
        category=category,
        unit=unit,
        owner=owner,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=3,
        response="MITIGATE",
        treatment_plan="Add disks",
        next_review=today + dt.timedelta(days=30),
        status="OPEN",
    )

    r_other = _http_client(other_mgr).post(
        reverse("management:risk-edit", args=[risk.pk]),
        data={
            "visibility": "UNIT",
            "code": risk.code,
            "title": risk.title,
            "description": risk.description,
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 3,
            "impact": 3,
            "residual_probability": 2,
            "residual_impact": 3,
            "response": "MITIGATE",
            "treatment_plan": "Hijacked plan",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
            "status": "OPEN",
        },
    )
    assert r_other.status_code == 200
    risk.refresh_from_db()
    assert risk.treatment_plan == "Add disks"

    r_close = _http_client(owner).post(
        reverse("management:risk-edit", args=[risk.pk]),
        data={
            "visibility": "UNIT",
            "code": risk.code,
            "title": risk.title,
            "description": risk.description,
            "category": str(category.pk),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "probability": 3,
            "impact": 3,
            "residual_probability": 2,
            "residual_impact": 3,
            "response": "MITIGATE",
            "treatment_plan": "Add disks",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
            "status": "CLOSED",
            "rationale": "",
        },
    )
    assert r_close.status_code == 200
    risk.refresh_from_db()
    assert risk.status == "OPEN"


@pytest.mark.django_db
def test_f10_t2_risk_policy_immutable_after_approval_and_author_cannot_self_approve():
    author = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    approver = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    today = timezone.localdate()
    c_auth = _http_client(author)

    default_pol = RiskPolicy.objects.filter(state="APPROVED").first()
    matrix_data = {
        f"level_matrix_{p}_{i}": default_pol.level_matrix[f"{p},{i}"]
        for p in range(1, 6)
        for i in range(1, 6)
    }
    r_create = c_auth.post(
        reverse("management:risk-policy-create"),
        data={
            "semver": "2.0.0",
            "version": 2,
            **matrix_data,
            "appetite_level": "MEDIUM",
            "capacity_level": "HIGH",
            "escalation_level": "CRITICAL",
            "review_interval_months": 12,
            "effective_from": today.isoformat(),
            "next_review": (today + dt.timedelta(days=365)).isoformat(),
            "notes": "Updated policy",
            "tolerances-TOTAL_FORMS": "0",
            "tolerances-INITIAL_FORMS": "0",
            "tolerances-MIN_NUM_FORMS": "0",
            "tolerances-MAX_NUM_FORMS": "1000",
        },
    )
    assert r_create.status_code == 302
    policy = RiskPolicy.objects.get(version=2)

    r_self = c_auth.post(reverse("management:risk-policy-approve", args=[policy.pk]), follow=True)
    assert "other than its authors" in r_self.content.decode("utf-8").lower()
    policy.refresh_from_db()
    assert policy.state == "DRAFT"

    assert (
        _http_client(approver).post(reverse("management:risk-policy-approve", args=[policy.pk])).status_code
        == 302
    )
    policy.refresh_from_db()
    assert policy.state == "APPROVED"

    assert c_auth.get(reverse("management:risk-policy-edit", args=[policy.pk])).status_code == 403


@pytest.mark.django_db
def test_f10_t2_indicator_measurement_rejects_future_period_overlap_and_self_review():
    unit = _make_unit("IndErr")
    prep = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    rev = _make_user(Role.GOVERNANCE_MANAGER, unit=unit)
    svc = _make_service(unit, prep, name="SLA Service")
    indicator = PerformanceIndicator.objects.create(
        code=_uid("IND"),
        name="Latency SLA",
        description="Latency measurement",
        management_level="OPERATIONAL",
        nature="OUTCOME",
        calculation_method="Avg p95 latency",
        unit=unit,
        owner=prep,
        service=svc,
        unit_of_measure=_ref("INDICATOR_UNIT", "PERCENT"),
        direction="AT_LEAST",
        target_value=Decimal("99.00"),
        periodicity="MONTHLY",
        active=True,
    )
    _authorize_indicator(indicator)
    c_prep = _http_client(prep)
    today = timezone.localdate()

    # Future period rejected
    r_fut = c_prep.post(
        reverse("management:measurement-create", args=[indicator.pk]),
        data={
            "period_start": today.isoformat(),
            "period_end": (today + dt.timedelta(days=20)).isoformat(),
            "actual_value": "99.5",
        },
    )
    assert r_fut.status_code == 200
    assert IndicatorMeasurement.objects.filter(indicator=indicator).count() == 0

    prev_end = today.replace(day=1) - dt.timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    assert (
        c_prep.post(
            reverse("management:measurement-create", args=[indicator.pk]),
            data={
                "period_start": prev_start.isoformat(),
                "period_end": prev_end.isoformat(),
                "actual_value": "99.5",
            },
        ).status_code
        == 302
    )
    m = IndicatorMeasurement.objects.get(indicator=indicator)
    c_prep.post(reverse("management:measurement-submit", args=[m.pk]), data={"reviewer": str(rev.pk)})

    # Self-approval rejected
    r_self = c_prep.post(reverse("management:measurement-approve", args=[m.pk]), data={"notes": "Self"})
    assert r_self.status_code in (302, 403)
    m.refresh_from_db()
    assert m.state == "REVIEW"

    # Overlapping measurement rejected
    r_ov = c_prep.post(
        reverse("management:measurement-create", args=[indicator.pk]),
        data={
            "period_start": prev_start.isoformat(),
            "period_end": prev_end.isoformat(),
            "actual_value": "98.0",
        },
    )
    assert r_ov.status_code == 200
    assert IndicatorMeasurement.objects.filter(indicator=indicator).count() == 1


@pytest.mark.django_db
def test_f10_t2_continuity_plan_rejects_zero_or_multiple_targets_and_cross_unit_access():
    u1 = _make_unit("BCP1")
    u2 = _make_unit("BCP2")
    owner1 = _make_user(Role.GOVERNANCE_MANAGER, unit=u1)
    owner2 = _make_user(Role.GOVERNANCE_MANAGER, unit=u2)
    svc = _make_service(u1, owner1, name="Svc")
    prod = Product.objects.create(
        name="Prod", description="P", unit=u1, owner=owner1, criticality="LOW", lifecycle="ACTIVE"
    )
    today = timezone.localdate()
    c1 = _http_client(owner1)

    # Zero targets
    r0 = c1.post(
        reverse("management:continuity-create"),
        data={
            "code": _uid("BCP"),
            "title": "No Target",
            "owner": str(owner1.pk),
            "strategy": str(_ref("CONTINUITY_STRATEGY").pk),
            "activation_criteria": "Down",
            "recovery_procedure": "Recover",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
        },
    )
    assert r0.status_code == 200

    # Two targets
    r2 = c1.post(
        reverse("management:continuity-create"),
        data={
            "code": _uid("BCP"),
            "title": "Two Targets",
            "service": str(svc.pk),
            "product": str(prod.pk),
            "owner": str(owner1.pk),
            "strategy": str(_ref("CONTINUITY_STRATEGY").pk),
            "activation_criteria": "Down",
            "recovery_procedure": "Recover",
            "next_review": (today + dt.timedelta(days=30)).isoformat(),
        },
    )
    assert r2.status_code == 200

    plan = ContinuityPlan.objects.create(
        code=_uid("BCP"),
        title="Scoped Plan",
        unit=u1,
        service=svc,
        owner=owner1,
        strategy=_ref("CONTINUITY_STRATEGY"),
        activation_criteria="Down",
        recovery_procedure="Recover",
        next_review=today + dt.timedelta(days=30),
    )
    assert (
        _http_client(owner2).get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 404
    )


# ==============================================================================
# Feature #11: Governance BPM / BPMS Engine & Releases (6 Tier-2 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f11_t2_bpm_xml_rejects_xxe_malformed_and_incomplete_flow():
    unit = _make_unit("BpmXml")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch, name="Change Flow")
    cycle = bpm_service.start(
        arch,
        process,
        title="XML Security",
        problem="Need diagram",
        expected_outcome="Clean model",
        due_date=timezone.localdate() + dt.timedelta(days=15),
    )
    rev = cycle.revisions.get(purpose="AS_IS")
    c = _http_client(arch)

    xxe_xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><definitions/>'
    r_xxe = c.post(
        reverse("management:bpm-model-data", args=[rev.pk]),
        data=json.dumps({"xml": xxe_xml, "version": rev.version}),
        content_type="application/json",
    )
    assert r_xxe.status_code in (400, 409)

    r_bad = c.post(
        reverse("management:bpm-model-data", args=[rev.pk]),
        data=json.dumps({"xml": "<definitions><unclosed>", "version": rev.version}),
        content_type="application/json",
    )
    assert r_bad.status_code in (400, 409)

    incomplete = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <process id="P1"><startEvent id="Start_1"/></process>
</definitions>"""
    rev.refresh_from_db()
    assert (
        c.post(
            reverse("management:bpm-model-data", args=[rev.pk]),
            data=json.dumps({"xml": incomplete, "version": rev.version}),
            content_type="application/json",
        ).status_code
        == 200
    )
    rev.refresh_from_db()
    r_sub = c.post(
        reverse("management:bpm-model", args=[rev.pk]),
        data={"operation": "submit", "evidence": "Incomplete", "version": rev.version},
    )
    assert r_sub.status_code == 200
    rev.refresh_from_db()
    assert rev.state == "DRAFT"


@pytest.mark.django_db
def test_f11_t2_bpm_model_author_cannot_self_approve():
    unit = _make_unit("BpmSoD")
    arch = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch, name="Backup Flow")
    cycle = bpm_service.start(
        arch,
        process,
        title="SoD check",
        problem="Gap",
        expected_outcome="Fixed",
        due_date=timezone.localdate() + dt.timedelta(days=15),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch,
        cycle,
        version=cycle.version,
        values={"analysis": "Gap details", "baseline_evidence": "Current baseline"},
    )
    rev = cycle.revisions.get(purpose="AS_IS")
    c = _http_client(arch)
    c.post(
        reverse("management:bpm-model", args=[rev.pk]),
        data={"operation": "submit", "evidence": "Ready", "version": rev.version},
    )
    rev.refresh_from_db()
    assert rev.state == "REVIEW"

    r_app = c.post(
        reverse("management:bpm-model", args=[rev.pk]),
        data={"operation": "approve", "evidence": "Self", "version": rev.version},
    )
    assert r_app.status_code == 200
    rev.refresh_from_db()
    assert rev.state == "REVIEW"
    assert rev.approved_by_id is None


@pytest.mark.django_db
def test_f11_t2_bpms_rejects_unsupported_elements_like_inclusive_gateway_and_script_task():
    unit = _make_unit("BpmsBad")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch1, name="Unsupported BPMN")
    cycle = bpm_service.start(
        arch1,
        process,
        title="Exec check",
        problem="Gap",
        expected_outcome="Clean",
        due_date=timezone.localdate() + dt.timedelta(days=15),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch1,
        cycle,
        version=cycle.version,
        values={"analysis": "Gateway gap", "baseline_evidence": "Current metrics"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    bpm_service.model_decision(arch1, as_is, "submit", "OK", as_is.version)
    as_is.refresh_from_db()
    bpm_service.model_decision(arch2, as_is, "approve", "OK", as_is.version)
    bpm_service.refer(
        arch1, cycle, kind="improvement", reason="Target validation", create=True, required=False
    )

    to_be = cycle.revisions.get(purpose="TO_BE")
    bad_xml = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"
             xmlns:govtic="https://govtic.org/schema/bpmn/1.0">
  <process id="Process_BAD" isExecutable="true" govtic:executable="true">
    <startEvent id="Start_1"><outgoing>F1</outgoing></startEvent>
    <inclusiveGateway id="Inc_1" name="Fork"><incoming>F1</incoming><outgoing>F2</outgoing></inclusiveGateway>
    <endEvent id="End_1"><incoming>F2</incoming></endEvent>
    <sequenceFlow id="F1" sourceRef="Start_1" targetRef="Inc_1"/>
    <sequenceFlow id="F2" sourceRef="Inc_1" targetRef="End_1"/>
  </process>
</definitions>"""
    c1 = _http_client(arch1)
    save_resp = c1.post(
        reverse("management:bpm-model-data", args=[to_be.pk]),
        data=json.dumps({"xml": bad_xml, "version": to_be.version}),
        content_type="application/json",
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["problems"]

    to_be.refresh_from_db()
    sub_resp = c1.post(
        reverse("management:bpm-model", args=[to_be.pk]),
        data={"operation": "submit", "evidence": "Try submit", "version": to_be.version},
    )
    assert sub_resp.status_code == 200
    to_be.refresh_from_db()
    assert to_be.state == "DRAFT"
    assert not process.deployments.exists()

    script_xml = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"
             xmlns:govtic="https://govtic.org/schema/bpmn/1.0">
  <process id="Process_SCRIPT" isExecutable="true" govtic:executable="true">
    <startEvent id="Start_1"><outgoing>F1</outgoing></startEvent>
    <scriptTask id="Scr_1" name="Run script"><incoming>F1</incoming><outgoing>F2</outgoing></scriptTask>
    <endEvent id="End_1"><incoming>F2</incoming></endEvent>
    <sequenceFlow id="F1" sourceRef="Start_1" targetRef="Scr_1"/>
    <sequenceFlow id="F2" sourceRef="Scr_1" targetRef="End_1"/>
  </process>
</definitions>"""
    script_resp = c1.post(
        reverse("management:bpm-model-data", args=[to_be.pk]),
        data=json.dumps({"xml": script_xml, "version": to_be.version}),
        content_type="application/json",
    )
    assert script_resp.status_code == 200
    script_problems = script_resp.json()["problems"]
    assert script_problems
    assert any("script" in str(p).lower() for p in script_problems)

    to_be.refresh_from_db()
    sub_script_resp = c1.post(
        reverse("management:bpm-model", args=[to_be.pk]),
        data={"operation": "submit", "evidence": "Try submit scriptTask", "version": to_be.version},
    )
    assert sub_script_resp.status_code == 200
    to_be.refresh_from_db()
    assert to_be.state == "DRAFT"
    assert not process.deployments.exists()


@pytest.mark.django_db
def test_f11_t2_critical_process_cannot_be_adopted_directly_without_release():
    unit = _make_unit("CritProc")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch1, name="Critical Billing Process", criticality="CRITICAL")
    cycle = bpm_service.start(
        arch1,
        process,
        title="Critical update",
        problem="Audit finding",
        expected_outcome="Compliant billing",
        due_date=timezone.localdate() + dt.timedelta(days=20),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch1,
        cycle,
        version=cycle.version,
        values={"analysis": "Billing gap", "baseline_evidence": "Audit report"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    bpm_service.model_decision(arch1, as_is, "submit", "AS IS", as_is.version)
    as_is.refresh_from_db()
    bpm_service.model_decision(arch2, as_is, "approve", "Approved", as_is.version)
    bpm_service.refer(
        arch1, cycle, kind="improvement", reason="Compliant billing", create=True, required=False
    )

    to_be = cycle.revisions.get(purpose="TO_BE")
    bpm_service.model_decision(arch1, to_be, "submit", "TO BE", to_be.version)
    to_be.refresh_from_db()
    bpm_service.model_decision(arch2, to_be, "approve", "Approved", to_be.version)

    cycle.refresh_from_db()
    assert cycle.state == "IMPLEMENT"
    assert ItemVersion.objects.filter(process=process, process_revision=to_be).exists()

    resp = _http_client(arch1).post(
        reverse("management:bpm-cycle", args=[cycle.pk]),
        data={"operation": "adopt", "evidence": "Direct adopt attempt", "version": cycle.version},
    )
    assert resp.status_code == 200
    cycle.refresh_from_db()
    assert cycle.state == "IMPLEMENT"


@pytest.mark.django_db
def test_f11_t2_release_duplicate_semver_dependency_cycle_out_of_window_and_self_approve():
    unit = _make_unit("RelErr")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    svc = _make_service(unit, arch1, name="Core API")
    svc2 = _make_service(unit, arch1, name="Auth API")
    v1 = release_service.create_version(actor=arch1, target=svc, label="1.0.0")
    v2 = release_service.create_version(actor=arch1, target=svc2, label="1.0.0")

    # Duplicate SemVer
    with pytest.raises(ValidationError):
        release_service.create_version(actor=arch1, target=svc, label="1.0.0")

    # Author self-approve refused
    resp_self = _http_client(arch1).post(
        reverse("management:release-action", args=["versions", v1.pk, "approve-version"]),
        follow=True,
    )
    v1.refresh_from_db()
    assert v1.state == "DRAFT"
    assert resp_self.status_code == 200

    # Dependency cycle v1 -> v2 -> v1
    VersionDependency.objects.create(source=v1, accepted_version=v2, relation="COMPOSED_OF")
    with pytest.raises(ValidationError) as exc:
        VersionDependency.objects.create(source=v2, accepted_version=v1, relation="COMPOSED_OF")
    assert "cycle" in str(exc.value).lower()

    # Out-of-window stage execution refused
    arch2 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    release_service.approve_version(actor=arch2, version=v2)
    release_service.approve_version(actor=arch2, version=v1)
    svc3 = _make_service(unit, arch1, name="Standalone API")
    v3 = release_service.create_version(actor=arch1, target=svc3, label="1.0.0")
    release_service.approve_version(actor=arch2, version=v3)
    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="General")
    executor = ReleaseExecutor.objects.create(unit=unit, name="Manual", manual=True, enabled=True)
    rel = Release.objects.create(
        code=_uid("REL"),
        title="Expired Window Release",
        unit=unit,
        owner=arch1,
        justification="Fix",
        acceptance_criteria="OK",
        communication="Notice",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    ritem = ReleaseItem.objects.create(release=rel, version=v3)
    past = timezone.now() - dt.timedelta(hours=5)
    stage = ReleaseStage.objects.create(
        release=rel,
        position=1,
        title="Stage 1",
        target=target,
        executor=executor,
        planned_start=past - dt.timedelta(hours=2),
        planned_end=past,
    )
    StageItem.objects.create(stage=stage, item=ritem)
    release_service.approve_release(actor=arch1, release=rel)
    release_task = Task.objects.filter(source_type="release", source_object_id=str(rel.pk)).first()
    assert release_task is not None
    _authorize_action(unit, task=release_task)

    with pytest.raises(ValidationError) as win_exc:
        release_service.start_execution(actor=arch1, stage=stage)
    assert "outside the authorized window" in str(win_exc.value).lower()

    # Control check: moving the stage inside an active window and re-approving allows start_execution
    now = timezone.now()
    release_service.replan_release(actor=arch1, release=rel, notes="Move to active window")
    stage.refresh_from_db()
    stage.planned_start = now - dt.timedelta(hours=1)
    stage.planned_end = now + dt.timedelta(hours=2)
    stage.save()
    rel.refresh_from_db()
    release_service.approve_release(actor=arch1, release=rel)
    execution = release_service.start_execution(actor=arch1, stage=stage)
    assert execution.state == "VERIFYING"


@pytest.mark.django_db
def test_f11_t2_bpms_instance_invalid_transitions_and_blank_reason_rejected():
    unit = _make_unit("BpmsErr")
    arch1 = _make_user(Role.SERVICE_ARCHITECT, Role.GOVERNANCE_MANAGER, unit=unit)
    arch2 = _make_user(Role.SERVICE_ARCHITECT, unit=unit)
    process = _make_process(unit, arch1, name="Leave Request")
    cycle = bpm_service.start(
        arch1,
        process,
        title="Exec",
        problem="P",
        expected_outcome="E",
        due_date=timezone.localdate() + dt.timedelta(days=10),
    )
    cycle.refresh_from_db()
    bpm_service.update_analysis(
        arch1,
        cycle,
        version=cycle.version,
        values={"analysis": "Leave request analysis", "baseline_evidence": "Current baseline"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    bpm_service.model_decision(arch1, as_is, "submit", "OK", as_is.version)
    as_is.refresh_from_db()
    bpm_service.model_decision(arch2, as_is, "approve", "OK", as_is.version)
    bpm_service.refer(arch1, cycle, kind="task", reason="Leave flow automation", create=True, required=True)
    to_be = cycle.revisions.get(purpose="TO_BE")
    to_be = bpm_service.save_revision(
        arch1, to_be, xml=_make_executable_bpmn(process.code, performer_id=arch1.pk), version=to_be.version
    )
    bpm_service.model_decision(arch1, to_be, "submit", "OK", to_be.version)
    to_be.refresh_from_db()
    bpm_service.model_decision(arch2, to_be, "approve", "OK", to_be.version)
    for delivery in cycle.deliveries.filter(kind="task").select_related("task"):
        if delivery.task:
            delivery.task.status = TaskStatus.DONE
            delivery.task.save()
    cycle.refresh_from_db()
    bpm_service.transition(arch1, cycle, "adopt", evidence="Adopted live", version=cycle.version)

    inst = bpms_engine.start(arch1, process, business_key="ERR-1")
    with pytest.raises(ValidationError):
        bpms_engine.resume(arch1, inst, reason="Not suspended")

    c1 = _http_client(arch1)
    c1.post(reverse("management:process-instance-suspend", args=[inst.pk]), data={"reason": ""})
    inst.refresh_from_db()
    assert inst.state == "RUNNING"

    bpms_engine.cancel(arch1, inst, reason="Done")
    with pytest.raises(ValidationError):
        bpms_engine.cancel(arch1, inst, reason="Twice")


# ==============================================================================
# Feature #12: Governance Contracts, Finance, Acquisitions & Publications (6 Tier-2)
# ==============================================================================


@pytest.mark.django_db
def test_f12_t2_blocked_supplier_closed_contract_immutability_and_date_chronology():
    unit = _make_unit("CtrErr")
    mgr = _make_user(Role.CONTRACT_MANAGER, unit=unit)
    blocked = Supplier.objects.create(
        legal_name="Sanctioned Corp",
        category=_ref("SUPPLIER_CATEGORY"),
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Fraud",
        sanction_reference="PROC-99",
    )
    active = Supplier.objects.create(legal_name="Good Corp", category=_ref("SUPPLIER_CATEGORY"))
    today = timezone.localdate()
    c = _http_client(mgr)

    r_blk = c.post(
        reverse("management:contract-create"),
        data={
            "number": _uid("CT"),
            "year": today.year,
            "object": "Blocked award",
            "supplier": str(blocked.pk),
            "unit": str(unit.pk),
            "status": "NORMAL",
            "renewal_decision": "UNDECIDED",
            "phase": "EXECUTION",
        },
    )
    assert r_blk.status_code == 200
    assert Contract.objects.filter(supplier=blocked).count() == 0

    contract = Contract.objects.create(
        number=_uid("CT"),
        year=today.year,
        object="Valid Contract",
        supplier=active,
        unit=unit,
        status="NORMAL",
        phase="EXECUTION",
    )
    # Inverted instrument dates rejected
    r_inv = c.post(
        reverse("management:instrument-create", args=[contract.pk]),
        data={
            "instrument_type": "ORIGINAL",
            "sequence": 1,
            "identifier": "ORIG-1",
            "start_date": today.isoformat(),
            "end_date": (today - dt.timedelta(days=5)).isoformat(),
            "value": "1000.00",
        },
    )
    assert r_inv.status_code == 200
    assert not ContractInstrument.objects.filter(contract=contract).exists()

    c.post(
        reverse("management:contract-close", args=[contract.pk]),
        data={
            "reason": "Closed",
            "final_objectives": "Objectives met",
            "final_lessons_learned": "Good delivery",
        },
    )
    r_edit_closed = c.get(reverse("management:contract-edit", args=[contract.pk]))
    assert r_edit_closed.status_code == 302


@pytest.mark.django_db
def test_f12_t2_contract_csv_import_rejects_non_utf8_duplicate_and_invalid_rows():
    unit = _make_unit("ImpErr")
    mgr = _make_user(Role.CONTRACT_MANAGER, unit=None)
    blocked = Supplier.objects.create(
        legal_name="Blocked Imp",
        category=_ref("SUPPLIER_CATEGORY"),
        status="BLOCKED",
        sanction="SUSPENDED",
        sanction_reason="Debarred",
        sanction_reference="PROC-2",
    )
    c = _http_client(mgr)

    # Non-UTF8 rejected
    r_utf = c.post(
        reverse("management:import-upload"),
        data={"file": SimpleUploadedFile("bad.csv", b"\xff\xfe\x00\x00", content_type="text/csv")},
    )
    assert r_utf.status_code == 200

    # Duplicate CSV rejected
    valid_csv = f"number;supplier_name;object;unit_code\n{_uid('DUP')};Good Vendor;SLA;{unit.code}\n".encode()
    assert (
        c.post(
            reverse("management:import-upload"),
            data={"file": SimpleUploadedFile("ok.csv", valid_csv, content_type="text/csv")},
        ).status_code
        == 302
    )
    r_dup = c.post(
        reverse("management:import-upload"),
        data={"file": SimpleUploadedFile("ok2.csv", valid_csv, content_type="text/csv")},
    )
    assert r_dup.status_code == 200
    assert "already been sent before" in r_dup.content.decode("utf-8").lower()

    # Invalid row (blocked supplier) blocks confirm
    bad_csv = (
        f"number;supplier_name;object;unit_code\n{_uid('BLK')};{blocked.legal_name};SLA;{unit.code}\n"
    ).encode()
    assert (
        c.post(
            reverse("management:import-upload"),
            data={"file": SimpleUploadedFile("blocked.csv", bad_csv, content_type="text/csv")},
        ).status_code
        == 302
    )
    batch = ImportBatch.objects.order_by("-created_at").first()
    import_service.stage_import_batch(batch)
    batch.refresh_from_db()
    assert batch.summary["INVALID"] >= 1
    c.post(reverse("management:import-confirm", args=[batch.pk]))
    batch.refresh_from_db()
    assert batch.status == "VALIDATED"


@pytest.mark.django_db
def test_f12_t2_finance_import_validation_atomic_rollback_and_sod_segregation():
    unit = _make_unit("FinErr")
    fin_exec = _make_user(Role.FINANCIAL_EXECUTOR, unit=unit)
    today = timezone.localdate()

    # SegregationRule forbids FINANCIAL_EXECUTOR + PAYMENT_OFFICER on same user
    with pytest.raises(ValidationError):
        RoleAssignment.objects.create(user=fin_exec, role_id=Role.PAYMENT_OFFICER, unit=unit)

    approp = BudgetAppropriation.objects.create(
        fiscal_year=today.year, unit=unit, code=_uid("LOA"), name="Test", initial_amount=Decimal("5000.00")
    )
    supplier = Supplier.objects.create(legal_name="Net Corp", category=_ref("SUPPLIER_CATEGORY"))
    contract = Contract.objects.create(
        number=_uid("CT"),
        year=today.year,
        object="Links",
        supplier=supplier,
        unit=unit,
        status="NORMAL",
        phase="EXECUTION",
    )

    # Cannot reduce below committed amount
    FinancialEntry.objects.create(
        contract=contract,
        appropriation=approp,
        entry_type="COMMITMENT",
        reference="NE-1",
        occurred_on=today,
        amount=Decimal("4000.00"),
        fiscal_year=today.year,
    )
    with pytest.raises(ValidationError):
        BudgetMovement.objects.create(
            appropriation=approp,
            kind="REDUCTION",
            amount=Decimal("2000.00"),
            occurred_on=today,
            reference="RED-1",
            reason="Cut",
        )

    # PAYMENT row uploaded by FINANCIAL_EXECUTOR (unauthorized for PAYMENT) or bad date rolls back atomically
    bad_csv = (
        "entry_type;reference;occurred_on;amount;fiscal_year;contract;appropriation\n"
        f"COMMITMENT;NE-2;{today.isoformat()};500.00;{today.year};{contract.number}/{contract.year};{approp.code}\n"
        f"COMMITMENT;NE-BAD;2026-99-99;100.00;{today.year};{contract.number}/{contract.year};{approp.code}\n"
    ).encode()
    result = finance_imports.import_entries(fin_exec, bad_csv, commit=True)
    assert any(row["error"] for row in result)
    assert not FinancialEntry.objects.filter(reference="NE-2").exists()


@pytest.mark.django_db
def test_f12_t2_publication_private_draft_404_editor_cannot_approve_and_retired_service_refused():
    unit = _make_unit("PubErr")
    editor = _make_user(Role.EDITOR, unit=unit)
    publisher = _make_user(Role.PUBLISHER, unit=unit)

    # EDITOR <-> PUBLISHER SoD
    with pytest.raises(ValidationError):
        RoleAssignment.objects.create(user=editor, role_id=Role.PUBLISHER, unit=unit)

    supplier = Supplier.objects.create(legal_name="Private Co", category=_ref("SUPPLIER_CATEGORY"))
    contract = Contract.objects.create(
        number=_uid("CT"),
        year=timezone.localdate().year,
        object="Unpublished contract",
        supplier=supplier,
        unit=unit,
        status="NORMAL",
        phase="EXECUTION",
    )
    c_ed = _http_client(editor)
    c_ed.post(
        reverse("management:publication-prepare", args=["CONTRACT", contract.pk]),
        data={"title": "Unpublished contract", "summary": "Draft summary"},
    )
    contract_pub = Publication.objects.get(resource_type="CONTRACT", resource_id=contract.pk)
    assert _http_client().get(reverse("public:contract-detail", args=[contract_pub.slug])).status_code == 404

    svc = _make_service(unit, editor, name="ActiveSvc")
    c_ed.post(
        reverse("management:publication-prepare", args=["SERVICE", svc.pk]),
        data={"title": "ActiveSvc", "summary": "Summary"},
    )
    pub = Publication.objects.get(resource_type="SERVICE", resource_id=svc.pk)
    c_ed.post(reverse("management:publication-submit", args=[pub.pk]), data={"reviewer": str(publisher.pk)})

    # Editor cannot approve
    assert c_ed.post(reverse("management:publication-approve", args=[pub.pk])).status_code == 403

    # Retired service cannot be submitted
    svc2 = _make_service(unit, editor, name="RetiredSvc")
    svc2.lifecycle = "RETIRED"
    svc2.save()
    pub2 = Publication.objects.create(
        resource_type="SERVICE",
        resource_id=svc2.pk,
        state="DRAFT",
        draft_payload={"title": "Retired"},
        created_by=editor,
        updated_by=editor,
    )
    r_ret = c_ed.post(
        reverse("management:publication-submit", args=[pub2.pk]),
        data={"reviewer": str(publisher.pk)},
        follow=True,
    )
    pub2.refresh_from_db()
    assert pub2.state == "DRAFT"
    assert r_ret.status_code == 200


@pytest.mark.django_db
def test_f12_t2_public_portal_open_data_and_expired_export_boundaries():
    anon = _http_client()
    assert anon.get(reverse("public:services"), {"q": "x" * 101}).status_code == 400
    assert anon.get(reverse("public:open-data", args=["services", "json"]), {"q": "foo"}).status_code == 400
    assert anon.get(reverse("public:open-data", args=["users", "json"])).status_code == 404
    assert anon.get(reverse("public:open-data", args=["services", "xml"])).status_code == 404
    assert anon.get(reverse("public:contracts-csv"), {"foo": "1"}).status_code == 400

    mgr = _make_user(Role.CONTRACT_MANAGER, unit=None)
    exp = ExportRequest.objects.create(
        resource="CONTRACTS",
        format="CSV",
        status="READY",
        requested_by=mgr,
        expires_at=timezone.now() - dt.timedelta(minutes=5),
    )
    assert _http_client(mgr).get(reverse("management:export-download", args=[exp.pk])).status_code == 410


@pytest.mark.django_db
def test_f12_t2_acquisition_upload_rejects_empty_and_missing_mapped_columns():
    mgr = _make_user(Role.GOVERNANCE_MANAGER, unit=None)
    profile = AcquisitionImportProfile.objects.order_by("name").first()
    catalog = AcquisitionCatalog.objects.create(name=_uid("CatErr"), nature="GOODS")
    c = _http_client(mgr)

    # Empty CSV
    r_empty = c.post(
        reverse("management:acquisition-upload", args=[catalog.pk]),
        data={
            "profile": str(profile.pk),
            "file": SimpleUploadedFile("empty.csv", b"", content_type="text/csv"),
        },
    )
    assert r_empty.status_code == 200

    # Missing required mapped columns
    bad_cols = b"foo;bar\n1;2\n"
    r_bad = c.post(
        reverse("management:acquisition-upload", args=[catalog.pk]),
        data={
            "profile": str(profile.pk),
            "file": SimpleUploadedFile("bad.csv", bad_cols, content_type="text/csv"),
        },
    )
    assert r_bad.status_code in (200, 302)
    if r_bad.status_code == 302:
        version = AcquisitionCatalogVersion.objects.filter(catalog=catalog).order_by("-created_at").first()
        acq_service.import_version(version.pk)
        version.refresh_from_db()
        assert version.state == "INVALID"
    catalog.refresh_from_db()
    assert catalog.current_version is None


# ==============================================================================
# Feature #13: Work Management (6 Tier-2 tests)
# ==============================================================================


@pytest.mark.django_db
def test_f13_t2_msproject_import_agile_leading_dateless_manual_task_marks_schedule_dirty():
    unit = _make_unit("MspAgile")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    while today.weekday() >= 5:
        today += dt.timedelta(days=1)
    project = Project.objects.create(
        code=_uid("SCR"),
        title="Agile MSPDI",
        description="Agile MSPDI project",
        unit=unit,
        manager=pm,
        manager_role="SCRUM_MASTER",
        approach=ProjectApproach.SCRUM,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=60),
        schedule_needs_recalculation=False,
        created_by=pm,
    )
    _authorize_project(project)
    project.status = ProjectStatus.ACTIVE
    project.save()
    # Task 1: MANUAL dateless; Task 2: AUTO dated with SNET constraint & duration
    start_iso = f"{today.isoformat()}T08:00:00"
    end_iso = f"{(today + dt.timedelta(days=2)).isoformat()}T17:00:00"
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Project xmlns="http://schemas.microsoft.com/project">
  <Tasks>
    <Task>
      <UID>1</UID><ID>1</ID><Name>Backlog Placeholder</Name>
      <OutlineLevel>1</OutlineLevel><Summary>0</Summary><Manual>1</Manual>
    </Task>
    <Task>
      <UID>2</UID><ID>2</ID><Name>Scheduled Auto Activity</Name>
      <OutlineLevel>1</OutlineLevel><Summary>0</Summary><Manual>0</Manual>
      <Start>{start_iso}</Start><Finish>{end_iso}</Finish>
      <Duration>PT16H0M0S</Duration><ConstraintType>4</ConstraintType><ConstraintDate>{start_iso}</ConstraintDate>
    </Task>
  </Tasks>
</Project>""".encode()

    summary = import_project(actor=pm, project=project, content=xml)
    assert summary["tasks"] == 2
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True


@pytest.mark.django_db
def test_f13_t2_msproject_import_rejects_xxe_duplicate_uid_nan_and_non_member_atomically():
    unit = _make_unit("MspSec")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    outsider = _make_user(Role.VIEWER, unit=unit)
    today = timezone.localdate()
    project = Project.objects.create(
        code=_uid("MSP"),
        title="MSP Validation",
        description="MSP validation project",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=30),
        created_by=pm,
    )
    _authorize_project(project)
    project.status = ProjectStatus.ACTIVE
    project.save()
    initial_count = project.tasks.count()

    xxe = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x SYSTEM "file:///etc/passwd">]><Project xmlns="http://schemas.microsoft.com/project"><Tasks/></Project>'
    dup_uid = b"""<?xml version="1.0"?><Project xmlns="http://schemas.microsoft.com/project"><Tasks>
      <Task><UID>1</UID><Name>A</Name><OutlineLevel>1</OutlineLevel></Task>
      <Task><UID>1</UID><Name>B</Name><OutlineLevel>1</OutlineLevel></Task>
    </Tasks></Project>"""
    nan_pct = b"""<?xml version="1.0"?><Project xmlns="http://schemas.microsoft.com/project"><Tasks>
      <Task><UID>1</UID><Name>A</Name><OutlineLevel>1</OutlineLevel><PercentComplete>NaN</PercentComplete></Task>
    </Tasks></Project>"""
    non_member = f"""<?xml version="1.0"?><Project xmlns="http://schemas.microsoft.com/project">
      <Tasks><Task><UID>1</UID><Name>A</Name><OutlineLevel>1</OutlineLevel></Task></Tasks>
      <Resources><Resource><UID>1</UID><Name>Outsider</Name><Code>govtic:{outsider.username}</Code></Resource></Resources>
      <Assignments><Assignment><TaskUID>1</TaskUID><ResourceUID>1</ResourceUID></Assignment></Assignments>
    </Project>""".encode()

    for payload in (xxe, dup_uid, nan_pct, non_member):
        with pytest.raises(ValidationError):
            import_project(actor=pm, project=project, content=payload)
        assert project.tasks.count() == initial_count


@pytest.mark.django_db
def test_f13_t2_gantt_apply_rejects_wrong_actor_stale_version_and_dependency_cycle():
    unit = _make_unit("GanttErr")
    pm1 = _make_user(Role.PROJECT_MANAGER, unit=unit)
    pm2 = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    base_day = today + dt.timedelta(days=(7 - today.weekday()) % 7)
    project = Project.objects.create(
        code=_uid("GNT"),
        title="Gantt Security",
        description="Gantt security project",
        unit=unit,
        manager=pm1,
        status=ProjectStatus.PLANNED,
        planned_start=base_day,
        planned_end=base_day + dt.timedelta(days=30),
        gantt_enabled=True,
        created_by=pm1,
    )
    _authorize_project(project)
    project.status = ProjectStatus.ACTIVE
    project.save()
    a = Task.objects.create(
        project=project,
        unit=unit,
        title="A",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm1,
        start_date=base_day,
        due_date=base_day + dt.timedelta(days=1),
        working_duration=2,
        created_by=pm1,
    )
    b = Task.objects.create(
        project=project,
        unit=unit,
        title="B",
        structure_type=TaskStructure.ACTIVITY,
        scheduling_mode=SchedulingMode.AUTO,
        assignee=pm1,
        start_date=base_day + dt.timedelta(days=2),
        due_date=base_day + dt.timedelta(days=3),
        working_duration=2,
        created_by=pm1,
    )

    api1 = _api_client(pm1)
    api2 = _api_client(pm2)
    assert api1.post(
        f"/api/v1/portfolio/projects/{project.pk}/dependencies/",
        data={"predecessor": str(a.pk), "successor": str(b.pk), "dependency_type": "FS"},
        format="json",
    ).status_code in (200, 201)

    # Dependency cycle B -> A rejected
    assert (
        api1.post(
            f"/api/v1/portfolio/projects/{project.pk}/dependencies/",
            data={"predecessor": str(b.pk), "successor": str(a.pk), "dependency_type": "FS"},
            format="json",
        ).status_code
        == 400
    )

    gdata = api1.get(f"/api/v1/portfolio/projects/{project.pk}/gantt/data/").json()
    version = gdata["version"]
    new_start = base_day + dt.timedelta(days=7)
    sim = api1.post(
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
    ).json()

    # Wrong actor token -> 403
    assert (
        api2.post(
            f"/api/v1/portfolio/projects/{project.pk}/gantt/apply/",
            data={"version": version, "token": sim["token"]},
            format="json",
        ).status_code
        == 403
    )

    # Concurrent modification bumps snapshot version -> 409
    a.title = "A edited concurrently"
    a.save()
    assert (
        api1.post(
            f"/api/v1/portfolio/projects/{project.pk}/gantt/apply/",
            data={"version": version, "token": sim["token"]},
            format="json",
        ).status_code
        == 409
    )


@pytest.mark.django_db
def test_f13_t2_ppm_rejects_program_own_project_depends_cycle_and_report_immutability():
    unit = _make_unit("PpmErr")
    pm = _make_user(Role.PROJECT_MANAGER, unit=None)
    today = timezone.localdate()
    prj = Project.objects.create(
        code=_uid("PRJ"),
        title="Member Prj",
        description="Member project",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=30),
        created_by=pm,
    )
    _authorize_project(prj)
    prj.status = ProjectStatus.ACTIVE
    prj.save()
    prog1 = Program.objects.create(
        code=_uid("PG"),
        title="Prog 1",
        description="Program 1",
        objective="Deliver 1",
        unit=unit,
        manager=pm,
        planned_start=today,
        planned_end=today + dt.timedelta(days=60),
        status="ACTIVE",
        created_by=pm,
    )
    prog2 = Program.objects.create(
        code=_uid("PG"),
        title="Prog 2",
        description="Program 2",
        objective="Deliver 2",
        unit=unit,
        manager=pm,
        planned_start=today,
        planned_end=today + dt.timedelta(days=60),
        status="ACTIVE",
        created_by=pm,
    )
    from work.ppm_services import associate

    associate(actor=pm, parent=prog1, child=prj)

    # Program depending on own member project -> ValidationError
    with pytest.raises(ValidationError):
        add_relation(actor=pm, source=prog1, target=prj, kind="DEPENDS", justification="Invalid")

    # DEPENDS cycle prog1 -> prog2 -> prog1
    add_relation(actor=pm, source=prog1, target=prog2, kind="DEPENDS", justification="Phase 1")
    with pytest.raises(ValidationError):
        add_relation(actor=pm, source=prog2, target=prog1, kind="DEPENDS", justification="Cycle")

    # Cannot complete program while child project is ACTIVE
    with pytest.raises(ValidationError):
        transition_group(actor=pm, group=prog1, target_status="COMPLETED")

    # ExecutiveReport & Project delete immutable
    rep = ExecutiveReport.objects.create(program=prog1, comment="Snapshot", health="GREEN", created_by=pm)
    with pytest.raises(ValidationError):
        rep.comment = "Tampered"
        rep.save()
    with pytest.raises(ValidationError):
        rep.delete()
    with pytest.raises(ValidationError):
        prj.delete()


@pytest.mark.django_db
def test_f13_t2_scrum_rejects_second_active_sprint_incomplete_backlog_close_and_stale_move():
    unit = _make_unit("ScrErr")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    project = Project.objects.create(
        code=_uid("SCR"),
        title="Scrum Errors",
        description="Scrum errors project",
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
    _authorize_project(project)
    project.status = ProjectStatus.ACTIVE
    project.save()
    api = _api_client(pm)

    b1 = BacklogItem.objects.create(
        project=project,
        delivery=Task.objects.create(
            project=project, unit=unit, title="Story 1", structure_type=TaskStructure.PACKAGE, created_by=pm
        ),
        story_points=5,
    )
    Task.objects.create(
        project=project,
        unit=unit,
        parent=b1.delivery,
        title="Open subtask",
        structure_type=TaskStructure.ACTIVITY,
        status="TODO",
        created_by=pm,
    )
    sp1 = Sprint.objects.create(
        project=project,
        title="Sprint 1",
        goal="Goal 1",
        start_date=today,
        end_date=today + dt.timedelta(days=14),
    )
    sp2 = Sprint.objects.create(
        project=project,
        title="Sprint 2",
        goal="",
        start_date=today + dt.timedelta(days=15),
        end_date=today + dt.timedelta(days=28),
    )

    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "start", "sprint": str(sp1.pk)},
            format="json",
        ).status_code
        == 200
    )

    # Second active sprint / empty goal fails
    assert api.post(
        f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
        data={"operation": "start", "sprint": str(sp2.pk)},
        format="json",
    ).status_code in (400, 409)

    # Completing backlog item with open child task fails
    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={"operation": "complete", "item": str(b1.pk)},
            format="json",
        ).status_code
        == 400
    )

    # Stale version on move fails with 409
    assert (
        api.post(
            f"/api/v1/portfolio/projects/{project.pk}/scrum/actions/",
            data={
                "operation": "move",
                "item": str(b1.pk),
                "source": None,
                "destination": str(sp1.pk),
                "version": "stale-version-0",
            },
            format="json",
        ).status_code
        == 409
    )


@pytest.mark.django_db
def test_f13_t2_task_done_blocked_by_incomplete_checklist_and_bad_jql_query():
    unit = _make_unit("TskErr")
    pm = _make_user(Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    project = Project.objects.create(
        code=_uid("TSK"),
        title="Task Guards",
        description="Task guards project",
        unit=unit,
        manager=pm,
        status=ProjectStatus.PLANNED,
        planned_start=today,
        planned_end=today + dt.timedelta(days=30),
        created_by=pm,
    )
    _authorize_project(project)
    project.status = ProjectStatus.ACTIVE
    project.save()
    task = Task.objects.create(
        project=project,
        unit=unit,
        title="Deploy patch",
        priority=WorkPriority.NORMAL,
        assignee=pm,
        status="IN_PROGRESS",
        created_by=pm,
    )
    TaskChecklistItem.objects.create(task=task, title="Run smoke test")
    api = _api_client(pm)

    # Incomplete checklist blocks done
    assert (
        api.post(
            f"/api/v1/tasks/{task.pk}/transition/",
            data={"action": "done"},
            format="json",
        ).status_code
        == 400
    )

    # Invalid JQL queries return 400
    for bad_q in ("unknown_field = 1", "status:TODO", "title = " + ("a" * 1001)):
        assert api.get("/api/v1/tasks/", {"query": bad_q}).status_code == 400


# ==============================================================================
# Feature #14: Test Suite Hygiene & Migration Gate Placement (6 Tier-2 tests)
# ==============================================================================


def test_f14_t2_financial_migration_test_excluded_from_fast_default_sqlite_run():
    misplaced = []
    for path in (REPO_ROOT / "tests").rglob("test_*.py"):
        rel = path.relative_to(REPO_ROOT)
        if rel.parts[:2] == ("tests", "e2e_review"):
            continue
        source = path.read_text()
        if "MigrationExecutor" not in source:
            continue
        tree = ast.parse(source)
        calls_migrate = any(
            isinstance(node, ast.Attribute) and node.attr == "migrate" for node in ast.walk(tree)
        )
        if not calls_migrate:
            continue
        in_migrations_dir = (
            rel.parts[:2] == ("tests", "migrations") and path.name != "test_initial_migrations.py"
        )
        has_slow_or_pg = "pytest.mark.slow" in source or "pytest.mark.postgres" in source
        if not in_migrations_dir and not has_slow_or_pg:
            misplaced.append(str(rel))
    assert not misplaced, f"Migration replay tests without slow/postgres marker run in fast CI: {misplaced}"


def test_f14_t2_test_initial_migrations_not_marked_slow_while_historical_migrations_are():
    from types import SimpleNamespace

    from tests.conftest import pytest_itemcollected

    class FakeItem:
        def __init__(self, path):
            self.path = path
            self.config = SimpleNamespace(rootpath=REPO_ROOT)
            self.markers = []

        def add_marker(self, marker):
            self.markers.append(marker.name)

    initial = FakeItem(REPO_ROOT / "tests" / "migrations" / "test_initial_migrations.py")
    pytest_itemcollected(initial)
    assert "migration" in initial.markers
    assert "slow" not in initial.markers

    for hist_path in (REPO_ROOT / "tests" / "migrations").glob("test_*.py"):
        if hist_path.name == "test_initial_migrations.py":
            continue
        item = FakeItem(hist_path)
        pytest_itemcollected(item)
        assert "migration" in item.markers
        assert "slow" in item.markers


def test_f14_t2_pyproject_strict_markers_and_sqlite_test_settings_contracts():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    pytest_cfg = pyproject["tool"]["pytest"]["ini_options"]
    assert "--strict-markers" in pytest_cfg["addopts"]
    assert pytest_cfg["faulthandler_timeout"] >= 300
    declared_markers = {m.split(":")[0].strip() for m in pytest_cfg["markers"]}
    for required in ("postgres", "migration", "browser", "external", "slow", "locale", "no_lock_order_guard"):
        assert required in declared_markers

    from tests.settings import sqlite as sqlite_settings

    assert sqlite_settings.LANGUAGE_CODE == "en"
    assert sqlite_settings.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3"


@pytest.mark.django_db
def test_f14_t2_risk_detail_derived_result_literals_not_untracked_stale_choices():
    import re

    from compliance.models import ConformityResult
    from governance.models import Lifecycle

    choice_literals_src = (REPO_ROOT / "tests" / "architecture" / "test_choice_literals.py").read_text()
    tree = ast.parse(choice_literals_src)
    not_choices: set[tuple[str, str]] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "NOT_CHOICES" for t in node.targets
        ):
            not_choices = ast.literal_eval(node.value)
            break

    risk_detail = (REPO_ROOT / "templates" / "management" / "risk_detail.html").read_text()
    compared = set(re.findall(r"""item\.result\s*==\s*['"]([A-Z0-9_]+)['"]""", risk_detail))
    assert "EXCEPTION" in compared
    assert "RETIRED" in compared

    # Every derived item.result literal not in ConformityResult or another Choices enum must be tracked in NOT_CHOICES
    valid_enums = set(ConformityResult.values) | set(Lifecycle.values)
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(field, models.CharField) and field.name == "result" and field.choices:
                valid_enums.update(str(v) for v, _ in field.flatchoices)
    untracked = {lit for lit in compared if lit not in valid_enums and ("result", lit) not in not_choices}
    assert not untracked, f"Untracked derived result literals on risk_detail.html: {sorted(untracked)}"


@pytest.mark.django_db
def test_f14_t2_form_presentation_skips_abstract_bases_and_handles_context_forms():
    checked = 0
    for cls in StyledModelForm.__subclasses__():
        if cls._meta.model is None:
            continue
        if cls is PositionForm:
            form = cls(unit=OrganizationUnit())
        elif cls is ContingencyPlanForm:
            # Must instantiate cleanly without raising TypeError
            form = cls()
        else:
            form = cls()
        layout = form_layout(form)
        names = [f.name for s in layout["sections"] for f in s["fields"]]
        assert sorted(names) == sorted(f.name for f in form.visible_fields())
        checked += 1
    assert checked >= 10


def test_f14_t2_ruff_config_and_e2e_review_test_isolation():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    ruff_cfg = pyproject["tool"]["ruff"]
    assert ruff_cfg["target-version"] == "py313"
    assert ruff_cfg["line-length"] == 110
    assert set(ruff_cfg["lint"]["select"]) >= {"E", "F", "I", "UP", "B", "DJ"}

    for py in (REPO_ROOT / "tests" / "e2e_review").glob("*.py"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not (
                        alias.name.startswith("tests.")
                        and any(p.startswith("test_") for p in alias.name.split(".")[1:])
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not (
                    node.module.startswith("tests.")
                    and any(p.startswith("test_") for p in node.module.split(".")[1:])
                )
