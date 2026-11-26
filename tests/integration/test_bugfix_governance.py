from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from compliance.models import SCFCatalogRelease
from core.models import AuditEvent, Role
from governance.bpm_api import ProcessCycleSerializer, ProcessCycleUpdateSerializer
from governance.forms import GuidingDocumentRevisionForm
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorNature,
    IndicatorPeriodicity,
    ITProcess,
    PerformanceIndicator,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningScope,
    PlanningTemplate,
    ReferenceValue,
    ReferenceValueKind,
)
from governance.serializers import PlanningActionSerializer
from governance.services.audit_presentation import action_label, object_names, record_url


def test_audit_action_label_matches_mcp_access_toggled():
    assert action_label("settings.mcp_access.toggled") == "MCP access toggled"


@pytest.mark.django_db
def test_indicator_create_handles_invalid_unit_uuid_when_planning_enforced(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)

    url = reverse("management:indicator-create")
    get_response = client.get(f"{url}?unit=not-a-uuid")
    assert get_response.status_code == 200

    post_response = client.post(url, data={"unit": "not-a-uuid"})
    assert post_response.status_code == 200
    assert "unit" in post_response.context["form"].errors


@pytest.mark.django_db
def test_guiding_document_revision_form_handles_invalid_control_uuid(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(
        code="DOC-BUG-1",
        kind=GuidingDocumentKind.POLICY,
        unit=unit,
        owner=owner,
    )
    release = SCFCatalogRelease.objects.first() or SCFCatalogRelease.objects.create(
        version="2026.1",
        version_year=2026,
        version_minor=1,
        source_hash="a" * 64,
        source_name="scf-test.xlsx",
    )

    form = GuidingDocumentRevisionForm(
        data={
            "catalog_release": str(release.pk),
            "controls": ["not-a-uuid"],
        },
        instance=GuidingDocumentRevision(document=document),
    )
    assert not form.is_valid()
    assert "controls" in form.errors


@pytest.mark.django_db
def test_planning_action_serializer_scopes_contributing_goals_child_relation(unit, other_unit, user_factory):
    user_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    user_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    body = GovernanceBody.objects.create(code="CG-BUG", name="Committee", unit=other_unit, chair=user_b)
    template = PlanningTemplate.objects.first() or PlanningTemplate.objects.create(
        code="TPL-BUG", name="Template"
    )
    today = timezone.localdate()
    cycle_b = PlanningCycle.objects.create(
        code="CYC-B",
        title="Other Unit Cycle",
        scope=PlanningScope.SELECTED_UNITS,
        template=template,
        owner=user_b,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=user_b,
    )
    cycle_b.covered_units.add(other_unit)
    foundation_b = PlanningFoundationRevision.objects.create(
        semver="1.0.0",
        cycle=cycle_b,
        revision=1,
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=user_b,
    )
    plan_b = ICTPlan.objects.create(
        cycle=cycle_b,
        kind=ICTPlanKind.STRATEGIC,
        code="PLAN-B",
        title="Plan B",
    )
    revision_b = ICTPlanRevision.objects.create(
        semver="1.0.0",
        plan=plan_b,
        foundation=foundation_b,
        revision=1,
        start_date=today,
        end_date=today + timedelta(days=180),
        next_review=today + timedelta(days=90),
        presentation="Presentation",
        introduction="Introduction",
        created_by=user_b,
    )
    obj_b = ICTStrategicObjective.objects.create(code="OBJ-HIDDEN", unit=other_unit)
    obj_ver_b = ICTStrategicObjectiveVersion.objects.create(
        objective=obj_b,
        plan_revision=revision_b,
        title="Hidden Objective",
        description="Desc",
        target_description="Target",
        start_date=today,
        target_date=today + timedelta(days=90),
        owner=user_b,
    )
    hidden_goal = PlanningGoal.objects.create(
        plan_revision=revision_b,
        strategic_objective=obj_ver_b,
        code="G-HIDDEN",
        title="Hidden Goal",
        description="Desc",
        target_description="Target",
        target_date=today + timedelta(days=90),
        owner=user_b,
    )

    request = RequestFactory().post("/api/v1/management/planning/actions/")
    request.user = user_a
    serializer = PlanningActionSerializer(context={"request": request})
    queryset = serializer.fields["contributing_goals"].child_relation.queryset
    assert not queryset.filter(pk=hidden_goal.pk).exists()


@pytest.mark.django_db
def test_process_cycle_serializers_scope_participants_child_relation(unit, other_unit, user_factory):
    user_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    user_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    today = timezone.localdate()
    allowed_process = ITProcess.objects.create(
        code="PRC-A",
        name="Allowed Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=unit,
        owner=user_a,
        inputs="In",
        outputs="Out",
        next_review=today + timedelta(days=90),
    )
    hidden_process = ITProcess.objects.create(
        code="PRC-B",
        name="Hidden Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=other_unit,
        owner=user_b,
        inputs="In",
        outputs="Out",
        next_review=today + timedelta(days=90),
    )

    request = RequestFactory().post("/api/v1/portfolio/process-cycles/")
    request.user = user_a
    create_qs = ProcessCycleSerializer(context={"request": request}).fields["participants"].child_relation.queryset
    assert create_qs.filter(pk=allowed_process.pk).exists()
    assert not create_qs.filter(pk=hidden_process.pk).exists()

    update_qs = (
        ProcessCycleUpdateSerializer(context={"request": request}).fields["participants"].child_relation.queryset
    )
    assert update_qs.filter(pk=allowed_process.pk).exists()
    assert not update_qs.filter(pk=hidden_process.pk).exists()


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
def test_responsible_api_writes_auth_user_audit_object_type(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    created = client.post(
        "/api/v1/settings/users/",
        data={
            "username": "audit.target",
            "first_name": "Audit",
            "last_name": "Target",
            "email": "audit.target@example.com",
            "is_active": True,
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    user_id = created.json()["id"]

    updated = client.patch(
        f"/api/v1/settings/users/{user_id}/",
        data={"last_name": "Updated"},
        content_type="application/json",
    )
    assert updated.status_code == 200, updated.content

    create_event = AuditEvent.objects.filter(action="settings.user.created", object_id=str(user_id)).latest(
        "occurred_at"
    )
    update_event = AuditEvent.objects.filter(action="settings.user.updated", object_id=str(user_id)).latest(
        "occurred_at"
    )
    assert create_event.object_type == "auth.user"
    assert update_event.object_type == "auth.user"
    assert record_url(create_event) == reverse("management:user-detail", args=[user_id])
    assert ("auth.user", str(user_id)) in object_names([create_event])


@pytest.mark.django_db
def test_indicator_measurement_api_checks_unit_scope_before_active_flag(client, unit, other_unit, user_factory):
    manager_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    uom = ReferenceValue.objects.filter(kind=ReferenceValueKind.INDICATOR_UNIT, active=True).first()
    if uom is None:
        uom = ReferenceValue.objects.create(
            kind=ReferenceValueKind.INDICATOR_UNIT, code="PCT", label="Percent"
        )
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    foreign_process = ITProcess.objects.create(
        code="PRC-FOREIGN-IND",
        name="Foreign Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=other_unit,
        owner=manager_b,
        inputs="In",
        outputs="Out",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    inactive_foreign_indicator = PerformanceIndicator.objects.create(
        code="IND-FOREIGN-INACTIVE",
        name="Foreign Inactive Indicator",
        description="Desc",
        unit=other_unit,
        owner=manager_b,
        process=foreign_process,
        unit_of_measure=uom,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="x / y",
        active=False,
    )

    client.force_login(manager_a)
    response = client.post(
        "/api/v1/management/measurements/",
        data={
            "indicator": str(inactive_foreign_indicator.pk),
            "period_start": date(2026, 1, 1).isoformat(),
            "period_end": date(2026, 1, 31).isoformat(),
            "actual_value": "95.00",
            "evidence_summary": "Probe",
        },
        content_type="application/json",
    )
    assert response.status_code == 403, response.content


@pytest.mark.django_db
def test_process_monitoring_overview_handles_vacant_position_owner(client, unit, user_factory):
    from core.holders import holder_for
    from core.models import JobPosition, JobPositionKind, OrganizationUnit, Position
    from governance.services import process_execution as monitoring

    child_unit = OrganizationUnit.objects.create(code="TIC-SUB", name="Subunit", parent=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    parent_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="VAC-MON", name="Vacant Role")
    vacant_pos = Position.objects.create(unit=child_unit, career_position=career)

    today = timezone.localdate()
    ITProcess.objects.create(
        code="PRC-PARENT-OWN",
        name="Parent Owned Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=unit,
        owner=parent_owner,
        workflow_keys=["guiding-documents"],
        inputs="In",
        outputs="Out",
        next_review=today + timedelta(days=90),
    )
    ITProcess.objects.create(
        code="PRC-VACANT",
        name="Vacant Position Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=child_unit,
        owner=None,
        owner_holder=holder_for(position=vacant_pos),
        workflow_keys=["guiding-documents"],
        inputs="In",
        outputs="Out",
        next_review=today + timedelta(days=90),
    )

    assert monitoring.owner_for("guiding-documents", child_unit.pk) == parent_owner.pk
    assert None not in monitoring.owners(manager).get("guiding-documents", set())

    client.force_login(manager)
    resp = client.get(reverse("management:process-monitoring"))
    assert resp.status_code == 200


@pytest.mark.django_db
def test_zero_step_bpmn_model_rejected_by_steps_profile_and_editor(client, unit, user_factory):
    from governance.services import bpm, bpm_steps, bpms_compile
    from tests.support.bpm import start as start_cycle
    from tests.support.bpmn import definitions, element, flow

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    process = ITProcess.objects.create(
        code="PRC-EMPTY",
        name="Zero Step Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=unit,
        owner=owner,
        lifecycle="PLANNED",
        inputs="In",
        outputs="Out",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    xml = definitions(
        element("startEvent", "SE-0001", name="Start")
        + element("endEvent", "EE-0099", name="End")
        + flow("SF-0001", "SE-0001", "EE-0099"),
        executable=True,
    )
    graph, problems = bpms_compile.compiled(xml, unit=unit)
    assert problems == []
    assert bpms_compile.profile(graph)
    assert bpm_steps.rearranged(xml) is False

    cycle = start_cycle(owner, process)
    draft = cycle.revisions.get(purpose="TO_BE")
    bpm.save_revision(owner, draft, xml=xml, version=draft.version)
    draft.refresh_from_db()
    assert bpm.publish_eligibility(owner, draft)

    client.force_login(owner)
    resp = client.get(reverse("management:process-steps", args=[process.pk]))
    assert resp.status_code == 200


@pytest.mark.django_db
def test_bpms_plan_cancelled_task_does_not_corrupt_schedule_or_retry_due_date(unit, user_factory):
    from governance.bpms_models import ProcessIncident
    from governance.services import bpms_engine, bpms_plan
    from governance.services.bpm_steps import xml_from_steps
    from tests.support.bpms import adopt, run_jobs
    from work.flows import StepActual
    from work.models import TaskStatus

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    process = ITProcess.objects.create(
        code="PRC-CANCEL-PLAN",
        name="Planned Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=unit,
        owner=owner,
        inputs="In",
        outputs="Out",
        next_review=timezone.localdate() + timedelta(days=90),
    )

    def _step(code, name, duration, predecessors=()):
        return {
            "code": code,
            "name": name,
            "performer": "starter",
            "unit": "",
            "duration": duration,
            "due_in": "",
            "template": "",
            "presets": {},
            "predecessors": list(predecessors),
            "description": "",
            "decision": "",
            "separate_from": [],
            "evidence_required": False,
            "manual": False,
        }

    xml = xml_from_steps(
        [_step("Step_1", "First", 10), _step("Step_2", "Second", 5, ["Step_1"])],
        [],
        process_code="P-PLAN",
        name="Planned Process",
    )
    adopt((owner, reviewer), process, xml)

    today = timezone.localdate()
    instance = bpms_engine.start(owner, process, target_date=today + timedelta(days=60))
    run_jobs()
    instance.refresh_from_db()
    initial_projected_end = instance.projected_end
    step1_id = next(
        ident for ident, node in instance.deployment.graph["nodes"].items() if node["name"] == "First"
    )
    step1_task = bpms_plan.tasks(instance)[step1_id]

    step1_task.status = TaskStatus.CANCELLED
    step1_task.closed_at = timezone.now() - timedelta(days=3)
    step1_task.save()
    run_jobs()

    assert bpms_plan._actual(step1_task, today) == StepActual()
    bpms_plan.reproject(instance.pk)
    instance.refresh_from_db()
    assert instance.projected_end >= initial_projected_end

    incident = ProcessIncident.objects.get(instance=instance, state=ProcessIncident.State.OPEN)
    bpms_engine.retry(owner, incident)
    run_jobs()
    retried_task = bpms_plan.tasks(instance)[step1_id]
    assert retried_task.pk != step1_task.pk
    assert retried_task.due_date >= today


@pytest.mark.django_db
def test_bpms_manual_project_event_start_accepts_project_unit_team_member(unit, user_factory):
    from core.models import AccessRole, CapabilityCode, OrganizationUnit, RoleAssignment
    from core.permissions import action_capability_candidates
    from governance.services import bpms_engine
    from tests.support.bpmn import definitions, element, flow
    from tests.support.bpms import conditional
    from tests.support.project_processes import available
    from work.models import Project, ProjectMember

    child_unit = OrganizationUnit.objects.create(code="TIC-CHILD", name="Child Unit", parent=unit)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)

    child_exec_role = AccessRole.objects.create(code="CHILD_TASK_EXEC", name="Child Task Executor")
    child_exec_role.capabilities.add(
        action_capability_candidates(CapabilityCode.TASKS_MANAGE, "execute")[0],
        action_capability_candidates(CapabilityCode.TASKS_MANAGE, "read")[0],
    )
    child_member = user_factory(role=None)
    RoleAssignment.objects.create(user=child_member, role=child_exec_role, unit=child_unit)

    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPS", label="Operations"
        )
    process = ITProcess.objects.create(
        code="PRC-PRJ-CHILD",
        name="Project Event Process",
        description="Desc",
        purpose="Purpose",
        category=category,
        unit=unit,
        owner=owner,
        inputs="In",
        outputs="Out",
        next_review=timezone.localdate() + timedelta(days=90),
    )

    resp_ext = (
        "<bpmn:extensionElements>"
        '<govtic:responsibility key="reviewer" name="Reviewer"/>'
        "</bpmn:extensionElements>"
    )
    xml = definitions(
        resp_ext
        + element(
            "startEvent",
            "SE-0801",
            conditional("SE-0801"),
            name="Project Planned",
            govtic__objectType="work.project",
            govtic__trigger="state:status:PLANNED",
        )
        + element("userTask", "UT-0802", name="Review Project", govtic__performer="binding:reviewer")
        + element("endEvent", "EE-0899", name="Done")
        + flow("SF-0801", "SE-0801", "UT-0802")
        + flow("SF-0802", "UT-0802", "EE-0899"),
        executable=True,
    )
    deployment = available((owner, reviewer), process, xml)

    today = timezone.localdate()
    project = Project.objects.create(
        code="PRJ-CHILD-1",
        title="Child Unit Project",
        unit=child_unit,
        manager=owner,
        created_by=owner,
        status="PLANNED",
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    ProjectMember.objects.create(project=project, user=child_member, unit=child_unit, added_by=owner)

    start_id = next(
        ident for ident, node in deployment.graph["nodes"].items() if node["kind"] == "startEvent"
    )
    instance = bpms_engine.start(
        owner,
        process,
        element_id=start_id,
        subject=project,
        responsibilities={"reviewer": f"user:{child_member.pk}"},
    )
    assert instance.project_id == project.pk
    assert instance.responsibilities == {"reviewer": f"user:{child_member.pk}"}


@pytest.mark.django_db
def test_planning_foundation_decide_respects_external_decisions(client, unit, user_factory, planning_case):
    """planning_foundation_decide must allow PLANNING_MANAGE when cycle.external_decisions is True."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import PlanningCycle, PlanningFoundationRevision, PlanningFoundationState

    _manager, _approver, cycle, foundation, _need, _revision, _action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(external_decisions=True)
    PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(
        state=PlanningFoundationState.PREPARATION_REVIEW
    )
    recorder = user_factory(role=None)
    role = AccessRole.objects.create(code="PLAN_EXT_REC", name="Planning external recorder")
    role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    RoleAssignment.objects.create(user=recorder, role=role, unit=None)

    client.force_login(recorder)
    url = reverse("management:planning-foundation-decide", kwargs={"pk": foundation.pk, "gate": "work"})
    resp = client.get(url)
    assert resp.status_code == 200


@pytest.mark.django_db
def test_refer_source_avoids_for_update_on_outer_join_or_distinct(
    unit, user_factory, planning_case, monkeypatch
):
    """refer_source must not call select_for_update() on LEFT OUTER JOIN or DISTINCT querysets (PG 500)."""
    from django.db.models import QuerySet
    from django.db.models.sql.constants import LOUTER

    from governance.models import (
        GovernanceRisk,
        ICTPlanRevision,
        ICTPlanRevisionState,
        IndicatorDirection,
        IndicatorManagementLevel,
        IndicatorMeasurement,
        IndicatorNature,
        IndicatorPeriodicity,
        MeasurementState,
        PerformanceIndicator,
        PlanningDemand,
        PlanningResultReview,
        RiskStatus,
        Service,
    )
    from governance.services import planning_value

    _manager, _approver, _cycle, _foundation, _need, revision, action = planning_case
    actor = _full_access_user(user_factory, "CANREF")
    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-REF", label="Operational"
        )
    uom = ReferenceValue.objects.filter(kind=ReferenceValueKind.INDICATOR_UNIT, active=True).first()
    if uom is None:
        uom = ReferenceValue.objects.create(
            kind=ReferenceValueKind.INDICATOR_UNIT, code="PCT", label="%"
        )
    today = timezone.localdate()
    risk = GovernanceRisk.objects.create(
        code="RSK-FORUPD",
        title="Risk",
        description="Desc",
        unit=unit,
        owner=actor,
        category=cat,
        probability=3,
        impact=3,
        residual_probability=3,
        residual_impact=3,
        treatment_plan="Plan",
        status=RiskStatus.OPEN,
        next_review=today + timedelta(days=90),
    )
    demand = PlanningDemand.objects.create(
        title="Demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Need",
        unit=unit,
        owner=actor,
        requester=actor,
    )
    svc = Service.objects.create(
        name="Svc Ref", service_type="BUSINESS", description="Desc", unit=unit, owner=actor
    )
    ind = PerformanceIndicator.objects.create(
        code="IND-REF-1",
        name="Indicator",
        description="Desc",
        unit=unit,
        owner=actor,
        service=svc,
        unit_of_measure=uom,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="x",
        target_value=Decimal("100"),
    )
    action.linked_indicators.add(ind)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.plan.current_revision = revision
    revision.plan.save(update_fields=["current_revision", "updated_at"])
    meas = IndicatorMeasurement.objects.create(
        indicator=ind,
        period_start=today - timedelta(days=30),
        period_end=today - timedelta(days=1),
        actual_value=Decimal("50"),
        measured_by=actor,
        state=MeasurementState.APPROVED,
        approved_by=actor,
        approved_at=timezone.now(),
    )
    review = PlanningResultReview.objects.bulk_create(
        [
            PlanningResultReview(
                demand=demand,
                measurement=meas,
                reviewed_by=actor,
                outcome="PARTIAL",
                analysis="Still needs work",
            )
        ]
    )[0]

    orig_sfu = QuerySet.select_for_update

    def guarded_sfu(self, *args, **kwargs):
        if kwargs.get("of") is None:
            has_louter = any(
                getattr(join, "join_type", None) == LOUTER for join in self.query.alias_map.values()
            )
            assert not self.query.distinct, f"select_for_update on DISTINCT queryset for {self.model}"
            assert not has_louter, f"select_for_update on LEFT OUTER JOIN queryset for {self.model}"
        return orig_sfu(self, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", guarded_sfu)

    d1 = planning_value.refer_source(actor, "risk", risk.pk)
    assert d1.source_risk_id == risk.pk
    d2 = planning_value.refer_source(actor, "result", review.pk)
    assert d2.source_result_id == review.pk


@pytest.mark.django_db
def test_planning_assurance_consolidate_handles_legacy_assessment_without_solution(
    client, unit, planning_case
):
    """consolidate view must redirect to planning-assurance instead of NoReverseMatch when solution_id is None."""
    from governance.architecture_models import PlanningSolutionAssessment
    from governance.models import PlanningDemand, PlanningSolutionOption

    manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    demand = PlanningDemand.objects.create(
        title="Legacy Demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Why",
        unit=unit,
        owner=manager,
        requester=manager,
    )
    option = PlanningSolutionOption.objects.create(
        demand=demand,
        title="Legacy option",
        approach="REUSE",
        description="Keep running",
        expected_benefit="Continuity",
        risks="Low",
        person_days=Decimal("5"),
        assumptions="Standard",
    )
    assessment = PlanningSolutionAssessment.objects.create(
        plan_revision=revision,
        demand=demand,
        option=option,
        solution=None,
        requirements="Essential reqs",
        catalog_analysis="Checked catalog",
        conclusion="EXISTING",
        dimensions={"architecture": {"applicable": True, "conclusion": "OK", "evidence": "Ev"}},
    )
    client.force_login(manager)
    resp = client.post(reverse("management:planning-assessment-consolidate", args=[assessment.pk]))
    assert resp.status_code == 302
    assert resp["Location"].startswith(reverse("management:planning-assurance", args=[revision.pk]))


@pytest.mark.django_db
def test_clone_plan_contents_retargets_dropped_objectives_and_validates_macro_action(unit, planning_case):
    """Cloning onto a newer strategic revision cleans dropped objectives/goals and rejects dropped macro-actions."""
    from django.core.exceptions import ValidationError

    from governance.models import (
        ICTPlan,
        ICTPlanKind,
        ICTPlanRevision,
        ICTPlanRevisionState,
        ICTStrategicObjective,
        ICTStrategicObjectiveVersion,
        PlanningAction,
        PlanningBudgetItem,
        PlanningCycle,
        PlanningGoal,
        PlanningMilestone,
        PlanningMode,
        PlanningRisk,
        PlanningTacticalObjective,
    )
    from governance.services.planning import create_plan_revision

    manager, _approver, cycle, foundation, _need, strat_r1, strat_act1 = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(mode=PlanningMode.SEPARATE)
    cycle.refresh_from_db()
    ICTPlan.objects.filter(pk=strat_r1.plan_id).update(kind=ICTPlanKind.STRATEGIC)
    strat_r1.plan.refresh_from_db()
    today = strat_r1.start_date
    kept_ver = strat_r1.ict_objective_versions.first()
    dropped_obj = ICTStrategicObjective.objects.create(code="IO-DROP")
    dropped_ver = ICTStrategicObjectiveVersion.objects.create(
        plan_revision=strat_r1,
        objective=dropped_obj,
        title="Dropped Strategic Objective",
        description="Will be dropped in R2",
        target_description="Target",
        owner=manager,
        start_date=today,
        target_date=strat_r1.end_date,
    )
    dropped_goal = PlanningGoal.objects.create(
        plan_revision=strat_r1,
        strategic_objective=dropped_ver,
        code="G-DROP",
        title="Dropped Strategic Goal",
        description="Desc",
        target_description="Result",
        target_date=strat_r1.end_date,
        owner=manager,
    )
    dropped_macro = PlanningAction.objects.create(
        plan_revision=strat_r1,
        objective=kept_ver,
        code="ACT-DROP-MACRO",
        title="Dropped Macro Action",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=strat_r1.end_date,
    )
    kept_macro = PlanningAction.objects.create(
        plan_revision=strat_r1,
        objective=kept_ver,
        code="ACT-KEPT-MACRO",
        title="Kept Macro Action",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=strat_r1.end_date,
    )
    ICTPlanRevision.objects.filter(pk=strat_r1.pk).update(state=ICTPlanRevisionState.APPROVED)
    strat_r1.refresh_from_db()
    strat_r1.plan.current_revision = strat_r1
    strat_r1.plan.save(update_fields=["current_revision", "updated_at"])

    # Create tactical plan T1 authorized by strat_r1.
    tact_plan = ICTPlan.objects.create(
        cycle=cycle,
        kind=ICTPlanKind.TACTICAL,
        unit=unit,
        code="TACT-RETARGET",
        title="Tactical Plan",
        approval_body=cycle.final_body,
    )
    tact_r1 = ICTPlanRevision.objects.create(
        plan=tact_plan,
        foundation=foundation,
        strategic_plan_revision=strat_r1,
        revision=1,
        presentation="Tactical presentation",
        introduction="Tactical introduction",
        start_date=today,
        end_date=strat_r1.end_date,
        next_review=strat_r1.next_review,
        created_by=manager,
    )
    tact_kept = PlanningTacticalObjective.objects.create(
        plan_revision=tact_r1,
        strategic_objective=kept_ver,
        code="TO-KEPT",
        title="Kept Tactical Obj",
        description="Desc",
        owner=manager,
    )
    tact_dropped = PlanningTacticalObjective.objects.create(
        plan_revision=tact_r1,
        strategic_objective=dropped_ver,
        code="TO-DROP",
        title="Dropped Tactical Obj",
        description="Desc",
        owner=manager,
    )
    tact_act_kept = PlanningAction.objects.create(
        plan_revision=tact_r1,
        tactical_objective=tact_kept,
        strategic_action=dropped_macro,
        code="TA-KEPT",
        title="Kept Tactical Action",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=strat_r1.end_date,
    )
    tact_act_kept.contributing_goals.add(dropped_goal)
    tact_act_dropped = PlanningAction.objects.create(
        plan_revision=tact_r1,
        tactical_objective=tact_dropped,
        code="TA-DROP",
        title="Dropped Tactical Action",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=strat_r1.end_date,
    )
    PlanningMilestone.objects.create(
        plan_revision=tact_r1,
        action=tact_act_dropped,
        title="Milestone on dropped action",
        acceptance_criteria="Delivered",
        due_date=strat_r1.end_date,
    )
    PlanningBudgetItem.objects.create(
        plan_revision=tact_r1,
        action=tact_act_dropped,
        fiscal_year=today.year,
        category="Servers",
        planned_amount=Decimal("100.00"),
    )
    PlanningRisk.objects.create(
        plan_revision=tact_r1,
        action=tact_act_dropped,
        code="PR-DROP",
        title="Risk on dropped action",
        description="Desc",
        probability=2,
        impact=2,
        response="MITIGATE",
        treatment="Mitigate",
        owner=manager,
        due_date=strat_r1.end_date,
    )
    ICTPlanRevision.objects.filter(pk=tact_r1.pk).update(state=ICTPlanRevisionState.APPROVED)
    tact_plan.current_revision = tact_r1
    tact_plan.save(update_fields=["current_revision", "updated_at"])

    # Create strategic R2 with kept_ver and kept_macro_r2 (dropping dropped_ver, dropped_goal, dropped_macro).
    strat_r2 = ICTPlanRevision.objects.create(
        plan=strat_r1.plan,
        foundation=foundation,
        predecessor=strat_r1,
        revision=2,
        presentation="Strategic R2 presentation",
        introduction="Strategic R2 introduction",
        start_date=today,
        end_date=strat_r1.end_date,
        next_review=strat_r1.next_review,
        created_by=manager,
    )
    kept_ver_r2 = ICTStrategicObjectiveVersion.objects.create(
        plan_revision=strat_r2,
        objective=kept_ver.objective,
        title="Kept Strategic Objective R2",
        description="Desc",
        target_description="Target",
        owner=manager,
        start_date=today,
        target_date=strat_r1.end_date,
    )
    kept_macro_r2 = PlanningAction.objects.create(
        plan_revision=strat_r2,
        objective=kept_ver_r2,
        predecessor_action=kept_macro,
        code="ACT-KEPT-MACRO",
        title="Kept Macro Action R2",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=strat_r1.end_date,
    )
    ICTPlanRevision.objects.filter(pk=strat_r1.pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=strat_r2.pk).update(state=ICTPlanRevisionState.APPROVED)
    strat_r2.refresh_from_db()
    strat_r1.plan.current_revision = strat_r2
    strat_r1.plan.save(update_fields=["current_revision", "updated_at"])

    # A dropped macro-action must fail validation rather than silently clearing strategic_action.
    with pytest.raises(ValidationError) as exc_info:
        create_plan_revision(tact_plan, manager, strategic_plan_revision=strat_r2)
    assert "strategic_action" in exc_info.value.message_dict
    assert not tact_plan.revisions.filter(state=ICTPlanRevisionState.DRAFT).exists()

    # Once aligned to a kept macro-action, cloning succeeds while cleanly dropping removed objectives/goals.
    PlanningAction.objects.filter(pk=tact_act_kept.pk).update(strategic_action=kept_macro)
    tact_r2 = create_plan_revision(tact_plan, manager, strategic_plan_revision=strat_r2)
    tact_objs = PlanningTacticalObjective.objects.filter(plan_revision=tact_r2)
    assert tact_objs.count() == 1
    assert tact_objs.get().strategic_objective_id == kept_ver_r2.pk
    tact_actions = PlanningAction.objects.filter(plan_revision=tact_r2)
    cloned_action = tact_actions.get(code="TA-KEPT")
    assert cloned_action.strategic_action_id == kept_macro_r2.pk
    assert not cloned_action.contributing_goals.exists()
    assert not tact_actions.filter(code="TA-DROP").exists()


@pytest.mark.django_db
def test_create_plan_revision_only_maps_accepted_needs(unit, planning_case):
    """create_plan_revision must filter PlanningNeed by state=ACCEPTED when building need_by_key."""
    from governance.models import (
        ICTPlanRevision,
        ICTPlanRevisionState,
        PlanningAction,
        PlanningFoundationRevision,
        PlanningFoundationState,
        PlanningNeed,
        PlanningNeedCampaign,
        PlanningNeedCampaignState,
        PlanningNeedState,
    )
    from governance.services.planning import create_plan_revision

    manager, _approver, cycle, foundation, accepted_need, revision, action = planning_case
    action.needs.add(accepted_need)
    foundation2 = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        predecessor=foundation,
        revision=foundation.revision + 1,
        state=PlanningFoundationState.READY,
        methodology=foundation.methodology,
        organizational_strategies=foundation.organizational_strategies,
        work_plan=foundation.work_plan,
        work_start=foundation.work_start,
        work_end=foundation.work_end,
        created_by=manager,
    )
    campaign2 = PlanningNeedCampaign.objects.create(
        foundation=foundation2,
        title="Second Campaign",
        instructions="Collect",
        starts_on=revision.start_date,
        ends_on=revision.end_date,
        state=PlanningNeedCampaignState.CONSOLIDATED,
        created_by=manager,
    )
    rejected_dup = PlanningNeed.objects.create(
        campaign=campaign2,
        unit=accepted_need.unit,
        code=accepted_need.code,
        category="SERVICE",
        title="Rejected duplicate code",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        requester=manager,
        state=PlanningNeedState.REJECTED,
        decision_reason="Not approved",
    )
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.plan.current_revision = revision
    revision.plan.save(update_fields=["current_revision", "updated_at"])

    rev2 = create_plan_revision(revision.plan, manager, foundation=foundation2)
    cloned_action = PlanningAction.objects.get(plan_revision=rev2, code=action.code)
    linked_ids = set(cloned_action.needs.values_list("pk", flat=True))
    assert rejected_dup.pk not in linked_ids


@pytest.mark.django_db
def test_can_refer_matches_refer_source_for_result_contract_and_improvement(
    unit, user_factory, planning_case
):
    """can_refer must agree with refer_source for result reviews, renewed contracts, and service improvements."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import (
        Contract,
        ContractStatus,
        ICTPlanRevision,
        ICTPlanRevisionState,
        IndicatorDirection,
        IndicatorManagementLevel,
        IndicatorMeasurement,
        IndicatorNature,
        IndicatorPeriodicity,
        MeasurementState,
        PerformanceIndicator,
        PlanningDemand,
        PlanningResultReview,
        Service,
        Supplier,
    )
    from governance.service_management_models import ServiceImprovement
    from governance.services import planning_value

    _manager, _approver, _cycle, _foundation, _need, revision, action = planning_case
    actor = _full_access_user(user_factory, "CANREF")
    today = timezone.localdate()
    uom = ReferenceValue.objects.filter(kind=ReferenceValueKind.INDICATOR_UNIT, active=True).first()
    if uom is None:
        uom = ReferenceValue.objects.create(
            kind=ReferenceValueKind.INDICATOR_UNIT, code="PCT-CR", label="%"
        )
    svc = Service.objects.create(
        name="Svc Imp", service_type="BUSINESS", description="Desc", unit=unit, owner=actor
    )
    demand = PlanningDemand.objects.create(
        title="Demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Why",
        unit=unit,
        owner=actor,
        requester=actor,
    )
    ind = PerformanceIndicator.objects.create(
        code="IND-CR-1",
        name="Indicator",
        description="Desc",
        unit=unit,
        owner=actor,
        service=svc,
        unit_of_measure=uom,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="x",
        target_value=Decimal("100"),
    )
    action.linked_indicators.add(ind)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.plan.current_revision = revision
    revision.plan.save(update_fields=["current_revision", "updated_at"])
    meas = IndicatorMeasurement.objects.create(
        indicator=ind,
        period_start=today - timedelta(days=30),
        period_end=today - timedelta(days=1),
        actual_value=Decimal("50"),
        measured_by=actor,
        state=MeasurementState.APPROVED,
        approved_by=actor,
        approved_at=timezone.now(),
    )
    review = PlanningResultReview.objects.bulk_create(
        [
            PlanningResultReview(
                demand=demand,
                measurement=meas,
                reviewed_by=actor,
                outcome="PARTIAL",
                analysis="Gap",
            )
        ]
    )[0]
    assert planning_value.can_refer(actor, review, "source_result") is True

    supplier = Supplier.objects.create(
        legal_name="Vendor Ref", tax_id="11222333000181", tax_country="BR"
    )
    contract = Contract.objects.create(
        number="CT-REF-01",
        year=today.year,
        object="Support services",
        unit=unit,
        supplier=supplier,
        status=ContractStatus.NORMAL,
    )
    PlanningDemand.objects.create(
        title="Prior contract demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Old",
        unit=unit,
        owner=actor,
        requester=actor,
        source_contract=contract,
        state="SATISFIED",
    )
    assert planning_value.can_refer(actor, contract, "source_contract") is True

    imp = ServiceImprovement.objects.create(
        unit=unit,
        owner=actor,
        service=svc,
        title="Improve availability",
        due_date=today + timedelta(days=14),
        expected_result="Better SLA",
    )
    svc_user = user_factory(role=None)
    svc_role = AccessRole.objects.create(code="SVC_REF_ONLY", name="Service + planning contribute")
    svc_role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
                *granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE),
            ]
        )
    )
    RoleAssignment.objects.create(user=svc_user, role=svc_role, unit=unit)
    assert planning_value.can_refer(svc_user, imp, "source_improvement") is True


@pytest.mark.django_db
def test_save_action_protects_approved_revision_unreadable_solution_and_hidden_links(
    unit, user_factory, planning_case
):
    """save_action must reject moving actions out of approved revisions, clearing unreadable solutions, and dropping hidden links."""
    from django.core.exceptions import PermissionDenied, ValidationError

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
    from governance.models import (
        ICTPlanRevision,
        ICTPlanRevisionState,
        PlanningDemand,
        PlanningNeed,
        PlanningNeedState,
        PlanningSolution,
        PlanningVisibility,
    )
    from governance.services import planning_solutions
    from tests.support.planning_workspace import add_team_member

    manager, _approver, cycle, foundation, need, revision, action = planning_case
    # (a) Action in APPROVED revision cannot be moved to another DRAFT revision.
    other_unit = OrganizationUnit.objects.create(code="U-ACT-SAV", name="Other Unit")
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    draft_rev = ICTPlanRevision.objects.create(
        plan=revision.plan,
        foundation=foundation,
        revision=99,
        presentation="Presentation",
        introduction="Introduction",
        start_date=revision.start_date,
        end_date=revision.end_date,
        next_review=revision.next_review,
        created_by=manager,
    )
    with pytest.raises(ValidationError):
        planning_solutions.save_action(manager, action, {"plan_revision": draft_rev})
    ICTPlanRevision.objects.filter(pk=draft_rev.pk).update(state=ICTPlanRevisionState.DISCARDED)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.DRAFT)

    # (b) Unreadable solution FK cannot be cleared, and hidden need cannot be orphaned on solution switch.
    hidden_demand = PlanningDemand.objects.create(
        title="Other unit demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Secret",
        unit=other_unit,
        owner=manager,
        requester=manager,
    )
    hidden_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=other_unit,
        code="N-HID-SOL",
        category="SERVICE",
        title="Hidden need",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        requester=manager,
        state=PlanningNeedState.ACCEPTED,
        inventory_item=hidden_demand,
        visibility=PlanningVisibility.INTERNAL,
    )
    sol_hidden = PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL-HID",
        title="Hidden Solution",
        unit=unit,
        owner=manager,
        description="Summary",
        analysis_reason="Reason",
    )
    sol_hidden.needs.set([hidden_need])
    sol_visible = PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL-VIS",
        title="Visible Solution",
        unit=unit,
        owner=manager,
        description="Summary",
        analysis_reason="Reason",
    )
    vis_demand = PlanningDemand.objects.create(
        title="Visible unit demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Need",
        unit=unit,
        owner=manager,
        requester=manager,
    )
    vis_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=unit,
        code="N-VIS-SOL",
        category="SERVICE",
        title="Visible need",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        requester=manager,
        state=PlanningNeedState.ACCEPTED,
        inventory_item=vis_demand,
        visibility=PlanningVisibility.INTERNAL,
    )
    sol_visible.needs.set([vis_need])

    action.solution = sol_hidden
    action.save(update_fields=["solution", "updated_at"])
    action.needs.set([hidden_need])

    limited = user_factory(role=None)
    role = AccessRole.objects.create(code="PLAN_LIM_ACT", name="Limited planning manager")
    role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    # Give global planning manage so ensure_cycle_manager passes on institutional cycle,
    # wait: for hidden_demand to be invisible to limited, scope limited to `unit` and cycle to SELECTED_UNITS!
    from governance.models import PlanningCycle

    PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    cycle.refresh_from_db()
    through = PlanningCycle.covered_units.through
    through.objects.filter(planningcycle_id=cycle.pk).delete()
    through.objects.bulk_create([through(planningcycle_id=cycle.pk, organizationunit_id=unit.pk)])
    RoleAssignment.objects.create(user=limited, role=role, unit=unit)
    add_team_member(cycle, limited, role="COORDINATOR")

    # (b1) Clearing unreadable solution must raise PermissionDenied.
    with pytest.raises(PermissionDenied):
        planning_solutions.save_action(limited, action, {"solution": None})

    # (b2) Switching solution when action retains a hidden need outside the target solution must fail.
    action.solution = None
    action.save(update_fields=["solution", "updated_at"])
    with pytest.raises(ValidationError):
        planning_solutions.save_action(limited, action, {"solution": sol_visible, "needs": [vis_need]})


@pytest.mark.django_db
def test_planning_content_edit_goal_with_solution_context_reopens_selected_solution(
    client, unit, planning_case
):
    """Creating a PlanningGoal with ?solution=<pk> must route through save_solution and reopen a SELECTED solution."""
    from governance.models import (
        PlanningDemand,
        PlanningNeed,
        PlanningNeedState,
        PlanningSolution,
        PlanningSolutionOption,
    )

    manager, _approver, _cycle, _foundation, need, revision, _action = planning_case
    obj_ver = revision.ict_objective_versions.first()
    fresh_demand = PlanningDemand.objects.create(
        title="Fresh demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Why",
        unit=unit,
        owner=manager,
        requester=manager,
    )
    fresh_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=unit,
        code="N-SOL-REOPEN",
        category="SERVICE",
        title="Fresh need",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        requester=manager,
        state=PlanningNeedState.ACCEPTED,
        inventory_item=fresh_demand,
    )
    solution = PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL-REOPEN",
        title="Selected Solution",
        unit=unit,
        owner=manager,
        description="Summary",
        analysis_reason="Simple",
    )
    solution.needs.set([fresh_need])
    option = PlanningSolutionOption.objects.create(
        solution=solution,
        title="Option 1",
        approach="REUSE",
        description="Reuse",
        expected_benefit="Benefit",
        risks="Low",
        person_days=Decimal("10"),
        assumptions="Standard",
    )
    PlanningSolution.objects.filter(pk=solution.pk).update(
        state="SELECTED",
        selected_option=option,
        decision_reason="Best fit",
        decided_by=manager,
        decided_at=timezone.now(),
    )

    client.force_login(manager)
    url = (
        reverse("management:planning-content-create", kwargs={"kind": "goal", "parent_pk": revision.pk})
        + f"?solution={solution.pk}"
    )
    resp = client.post(
        url,
        data={
            "code": "GOAL-REOPEN-1",
            "title": "New Goal",
            "description": "Goal desc",
            "target_description": "Target",
            "target_date": revision.end_date.isoformat(),
            "owner": manager.pk,
            "strategic_objective": obj_ver.pk,
            "visibility": "INTERNAL",
            "sort_order": 1,
        },
    )
    assert resp.status_code == 302, resp.context["form"].errors
    solution.refresh_from_db()
    assert solution.goals.filter(code="GOAL-REOPEN-1").exists()
    assert solution.state == "DRAFT"
    assert solution.selected_option_id is None


@pytest.mark.django_db
def test_planning_need_edit_preserves_hidden_m2m_links(client, unit, user_factory, planning_case):
    """planning_need_edit must preserve out-of-scope M2M links instead of wiping them on form.save_m2m()."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
    from governance.models import (
        PlanningNeed,
        PlanningNeedCampaign,
        PlanningNeedCampaignState,
        PlanningNeedState,
        Service,
    )
    from tests.support.planning_workspace import add_team_member

    manager, _approver, cycle, foundation, _need, revision, _action = planning_case
    other_unit = OrganizationUnit.objects.create(code="U-NEED-HID", name="Other Need Unit")
    svc_visible = Service.objects.create(
        name="Visible Svc", service_type="BUSINESS", description="Desc", unit=unit, owner=manager
    )
    svc_hidden = Service.objects.create(
        name="Hidden Svc", service_type="BUSINESS", description="Desc", unit=other_unit, owner=manager
    )
    campaign = PlanningNeedCampaign.objects.filter(foundation=foundation).first()
    if campaign is None:
        campaign = PlanningNeedCampaign.objects.create(
            foundation=foundation,
            title="Open Campaign",
            instructions="Collect",
            starts_on=revision.start_date,
            ends_on=revision.end_date,
            state=PlanningNeedCampaignState.OPEN,
            created_by=manager,
        )
    else:
        PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(
            state=PlanningNeedCampaignState.OPEN,
            starts_on=timezone.localdate() - timedelta(days=1),
            ends_on=timezone.localdate() + timedelta(days=30),
        )
        campaign.refresh_from_db()
    editor = user_factory(role=None)
    role = AccessRole.objects.create(code="PLAN_NEED_M2M", name="Unit need editor")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE),
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
            ]
        )
    )
    RoleAssignment.objects.create(user=editor, role=role, unit=unit)
    add_team_member(cycle, editor, role="COLLABORATOR")

    need = PlanningNeed.objects.create(
        campaign=campaign,
        unit=unit,
        code="N-M2M-1",
        category="SERVICE",
        title="Original title",
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        requester=editor,
        state=PlanningNeedState.DRAFT,
    )
    need.services.set([svc_visible, svc_hidden])

    client.force_login(editor)
    url = reverse("management:planning-need-edit", kwargs={"campaign_pk": campaign.pk, "pk": need.pk})
    resp = client.post(
        url,
        data={
            "unit": unit.pk,
            "code": need.code,
            "title": "Updated title",
            "category": need.category,
            "description": need.description,
            "justification": need.justification,
            "expected_outcome": need.expected_outcome,
            "visibility": need.visibility,
            "services": [str(svc_visible.pk)],
        },
    )
    assert resp.status_code == 302
    need.refresh_from_db()
    assert need.title == "Updated title"
    assert set(need.services.values_list("pk", flat=True)) == {svc_visible.pk, svc_hidden.pk}


@pytest.mark.django_db
def test_apply_cycle_edit_adds_new_owner_to_cycle_team(user_factory, planning_case):
    """Changing cycle.owner via apply_cycle_edit must grant active COORDINATOR team membership even when team is locked."""
    from copy import copy

    from governance.services import planning_access
    from governance.services.planning import apply_cycle_edit

    _manager, _approver, cycle, _foundation, _need, revision, _action = planning_case
    assert not cycle.team_editable()
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    previous = copy(cycle)
    cycle.owner = new_owner
    cycle.save(update_fields=["owner", "updated_at"])

    apply_cycle_edit(cycle, previous)
    assert planning_access.can_view_cycle(new_owner, cycle, restricted=True) is True
    planning_access.team(new_owner, revision, consolidate=True)


@pytest.mark.django_db
def test_planning_has_scope_returns_false_for_empty_selected_units_cycle(user_factory, planning_case):
    """_planning_has_scope must not return vacuous True when SELECTED_UNITS cycle has zero covered_units."""
    from core.models import CapabilityCode
    from governance.management_views.planning import _planning_has_scope
    from governance.models import PlanningCycle, PlanningScope

    manager, _approver, cycle, _foundation, _need, _revision, _action = planning_case
    empty_cycle = PlanningCycle.objects.create(
        code="CYC-EMPTY-SCOPE",
        title="Empty selected units cycle",
        scope=PlanningScope.SELECTED_UNITS,
        template=cycle.template,
        owner=manager,
        created_by=manager,
        preparation_body=cycle.preparation_body,
        inventory_body=cycle.inventory_body,
        final_body=cycle.final_body,
    )

    nobody = user_factory(role=None)
    assert _planning_has_scope(nobody, empty_cycle, CapabilityCode.PLANNING_APPROVE) is False


@pytest.mark.django_db
def test_role_held_risk_acceptance_enforces_sod_for_co_holders(unit, user_factory):
    """Co-holders of a role-held risk must not approve or return their own role's pending acceptance."""
    from django.core.exceptions import ValidationError

    from core.holders import holder_for
    from core.models import AccessRole
    from governance.models import (
        Criticality,
        GovernanceRisk,
        RiskPolicy,
        RiskPolicyState,
        RiskResponse,
        RiskStatus,
    )
    from governance.services import risks

    today = timezone.localdate()
    holder_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    holder_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    gov_role = AccessRole.objects.get(code=Role.GOVERNANCE_MANAGER)
    role_holder = holder_for(role=gov_role, unit=unit)

    RiskPolicy.objects.filter(state=RiskPolicyState.APPROVED).update(state=RiskPolicyState.SUPERSEDED)
    RiskPolicy.objects.create(
        version=901,
        state=RiskPolicyState.APPROVED,
        appetite_level=Criticality.LOW,
        capacity_level=Criticality.HIGH,
        escalation_level=Criticality.CRITICAL,
        effective_from=today - timedelta(days=1),
        next_review=today + timedelta(days=180),
        created_by=holder_a,
        approved_by=holder_b,
        approved_at=timezone.now(),
    )
    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-SOD", label="Operational"
        )
    risk = GovernanceRisk.objects.create(
        code="RSK-ROLE-SOD",
        title="Role-held risk",
        description="Desc",
        unit=unit,
        owner=None,
        owner_holder=role_holder,
        category=cat,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.ACCEPT,
        treatment_plan="Accept with monitoring",
        status=RiskStatus.OPEN,
        next_review=today + timedelta(days=30),
    )
    risks.record_risk_snapshot(
        risk, holder_a, rationale="Accepted by role holder A", accepted_until=today + timedelta(days=60)
    )
    assert risks.acceptance_pending(risk) is True
    assert risks.can_approve_acceptance(holder_b, risk) is False
    with pytest.raises(ValidationError):
        risks.approve_risk_acceptance(risk, holder_b)
    with pytest.raises(ValidationError):
        risks.return_risk_acceptance(risk, holder_b, reason="Returning own role acceptance")


@pytest.mark.django_db
def test_governance_risk_form_allows_position_and_role_holders_to_treat_and_accept(unit, user_factory):
    """GovernanceRiskForm.clean() must recognize position-held and role-held risk owners."""
    from core.holder_forms import holder_value
    from core.holders import holder_for
    from core.models import AccessRole, JobPosition, JobPositionKind, Position, PositionLeadership
    from governance.forms import GovernanceRiskForm
    from governance.models import (
        Criticality,
        GovernanceRisk,
        RiskPolicy,
        RiskPolicyState,
        RiskResponse,
        RiskStatus,
    )

    today = timezone.localdate()
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    gov_role = AccessRole.objects.get(code=Role.GOVERNANCE_MANAGER)
    role_holder = holder_for(role=gov_role, unit=unit)
    career = JobPosition.objects.create(code="JP-RSK-FRM", name="IT Analyst", kind=JobPositionKind.CAREER)
    position = Position.objects.create(
        unit=unit,
        career_position=career,
        leadership=PositionLeadership.HEAD,
        occupant=actor,
    )
    pos_holder = holder_for(position=position)

    RiskPolicy.objects.filter(state=RiskPolicyState.APPROVED).update(state=RiskPolicyState.SUPERSEDED)
    RiskPolicy.objects.create(
        version=902,
        state=RiskPolicyState.APPROVED,
        appetite_level=Criticality.MEDIUM,
        capacity_level=Criticality.HIGH,
        escalation_level=Criticality.CRITICAL,
        effective_from=today - timedelta(days=1),
        next_review=today + timedelta(days=180),
        created_by=actor,
        approved_by=approver,
        approved_at=timezone.now(),
    )
    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-HLD", label="Operational"
        )

    # (a) Role-held risk owner editing treatment_plan
    role_risk = GovernanceRisk.objects.create(
        code="RSK-ROLE-FRM",
        title="Role risk",
        description="Desc",
        unit=unit,
        owner=None,
        owner_holder=role_holder,
        category=cat,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Initial plan",
        status=RiskStatus.OPEN,
        next_review=today + timedelta(days=30),
    )
    form_role = GovernanceRiskForm(
        data={
            "visibility": role_risk.visibility,
            "code": role_risk.code,
            "title": role_risk.title,
            "description": role_risk.description,
            "unit": str(unit.pk),
            "category": str(cat.pk),
            "owner": holder_value(role_holder),
            "probability": 2,
            "impact": 2,
            "residual_probability": 2,
            "residual_impact": 2,
            "response": RiskResponse.MITIGATE,
            "treatment_plan": "Updated treatment by role holder",
            "status": RiskStatus.OPEN,
            "next_review": (today + timedelta(days=90)).isoformat(),
            "rationale": "Updated plan rationale",
        },
        instance=role_risk,
        actor=actor,
    )
    assert form_role.is_valid(), form_role.errors

    # (b) Position-held risk owner accepting risk
    pos_risk = GovernanceRisk.objects.create(
        code="RSK-POS-FRM",
        title="Pos risk",
        description="Desc",
        unit=unit,
        owner=actor,
        owner_holder=pos_holder,
        category=cat,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Initial plan",
        status=RiskStatus.OPEN,
        next_review=today + timedelta(days=30),
    )
    form_pos = GovernanceRiskForm(
        data={
            "visibility": pos_risk.visibility,
            "code": pos_risk.code,
            "title": pos_risk.title,
            "description": pos_risk.description,
            "unit": str(unit.pk),
            "category": str(cat.pk),
            "owner": holder_value(pos_holder),
            "probability": 2,
            "impact": 2,
            "residual_probability": 1,
            "residual_impact": 2,
            "response": RiskResponse.ACCEPT,
            "accepted_until": (today + timedelta(days=60)).isoformat(),
            "treatment_plan": "Accepted by position holder",
            "status": RiskStatus.OPEN,
            "next_review": (today + timedelta(days=90)).isoformat(),
            "rationale": "Within appetite",
        },
        instance=pos_risk,
        actor=actor,
    )
    assert form_pos.is_valid(), form_pos.errors


@pytest.mark.django_db
def test_decide_change_selects_eligible_decision_owner_when_change_owner_lacks_gov_read(unit, user_factory):
    """decide_change must not fail GovernanceDecision.clean() when change.owner only has CHANGES_MANAGE or is inactive."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import ChangeAssessment, ChangeStatus, GovernanceBody
    from governance.services.oversight import decide_change

    cab_member = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    cab_role = AccessRole.objects.create(code="CAB_REV_ONLY", name="CAB Reviewer")
    cab_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.CHANGES_REVIEW))
    )
    RoleAssignment.objects.create(user=cab_member, role=cab_role, unit=unit)

    chg_owner = user_factory(role=None)
    chg_role = AccessRole.objects.create(code="CHG_MGR_ONLY", name="Change Manager Only")
    chg_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.CHANGES_MANAGE))
    )
    RoleAssignment.objects.create(user=chg_owner, role=chg_role, unit=unit)

    board = GovernanceBody.objects.create(
        code="CAB-DEC", name="CAB", unit=unit, chair=cab_member, change_authority=True
    )
    board.members.add(cab_member)

    change_type = ReferenceValue.objects.filter(kind=ReferenceValueKind.CHANGE_TYPE, active=True).first()
    if change_type is None:
        change_type = ReferenceValue.objects.create(
            kind=ReferenceValueKind.CHANGE_TYPE, code="APP-CHG", label="Application"
        )
    now = timezone.now()
    change = ChangeAssessment.objects.create(
        external_reference="CHG-CAB-1",
        title="Normal Change",
        unit=unit,
        change_type=change_type,
        requester=chg_owner,
        owner=chg_owner,
        assessed_by=chg_owner,
        assessed_at=now,
        decision_reviewer=cab_member,
        operational_class="NORMAL",
        status=ChangeStatus.ASSESSED,
        planned_start=now + timedelta(days=1),
        planned_end=now + timedelta(days=2),
        likelihood=2,
        impact_score=2,
        precondition_evidence="Rollback tested",
    )
    decided = decide_change(change, cab_member, approve=True, notes="Approved by CAB")
    assert decided.status == ChangeStatus.APPROVED
    assert decided.committee_decision_id is not None
    assert decided.committee_decision.owner_id == cab_member.pk


@pytest.mark.django_db
def test_guiding_document_approve_and_revoke_succeed_when_owner_inactive(unit, user_factory):
    """Deactivating GuidingDocument.owner must not block approving pending revisions or revoking active ones."""
    from governance.models import (
        GovernanceBody,
        GuidingDocument,
        GuidingDocumentKind,
        GuidingDocumentRevision,
        GuidingDocumentRevisionState,
        InstitutionalObjective,
        InstitutionalObjectiveVersion,
    )
    from governance.services.guiding_documents import approve_revision, revoke_revision, submit_revision

    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    body = GovernanceBody.objects.create(code="BD-GDOC", name="Board", chair=reviewer)
    doc = GuidingDocument.objects.create(
        code="DOC-INACT", kind=GuidingDocumentKind.INSTITUTIONAL_PLAN, owner=owner
    )
    rev = GuidingDocumentRevision.objects.create(
        document=doc,
        revision=1,
        title="Policy v1",
        summary="Summary",
        approval_body=body,
        state=GuidingDocumentRevisionState.DRAFT,
        effective_from=timezone.localdate(),
        effective_to=timezone.localdate() + timedelta(days=365),
        created_by=owner,
    )
    inst_obj = InstitutionalObjective.objects.create(document=doc, code="IO-INACT-1")
    InstitutionalObjectiveVersion.objects.create(
        document_revision=rev,
        objective=inst_obj,
        title="Goal",
        description="Desc",
        expected_outcome="Outcome",
    )
    submit_revision(rev, owner, reviewer=reviewer)
    rev.refresh_from_db()
    owner.is_active = False
    owner.save(update_fields=["is_active"])

    approved = approve_revision(rev, reviewer)
    assert approved.state == GuidingDocumentRevisionState.APPROVED
    doc.refresh_from_db()
    assert doc.current_revision_id == approved.pk

    revoked = revoke_revision(approved, reviewer, reason="Superseded by new mandate")
    assert revoked.state == GuidingDocumentRevisionState.REVOKED


@pytest.mark.django_db
def test_review_treatment_action_rejects_cancelled_task_and_terminal_due_date_extension(unit, user_factory):
    """review_treatment_action must reject CANCELLED tasks and reject due_date extension on DONE tasks."""
    from django.core.exceptions import ValidationError

    from governance.grc_models import ActionReviewOutcome, RiskTreatmentAction
    from governance.models import GovernanceRisk, RiskStatus
    from governance.services.institutional_risks import review_treatment_action
    from work.models import Task, TaskStatus

    today = timezone.localdate()
    central = user_factory(role=Role.GOVERNANCE_MANAGER)
    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-TA", label="Operational"
        )
    risk = GovernanceRisk.objects.create(
        code="RSK-TA-CAN",
        title="Risk",
        description="Desc",
        unit=unit,
        owner=central,
        category=cat,
        probability=3,
        impact=3,
        residual_probability=3,
        residual_impact=3,
        treatment_plan="Plan",
        status=RiskStatus.OPEN,
        next_review=today + timedelta(days=30),
    )
    orig_due = today + timedelta(days=10)
    cancelled_task = Task.objects.create(
        title="Cancelled action",
        unit=unit,
        assignee=central,
        created_by=central,
        status=TaskStatus.CANCELLED,
        due_date=orig_due,
    )
    ta_cancelled = RiskTreatmentAction.objects.create(risk=risk, task=cancelled_task, created_by=central)
    with pytest.raises(ValidationError):
        review_treatment_action(
            ta_cancelled,
            central,
            period_end=today,
            outcome=ActionReviewOutcome.NOT_DELIVERED,
            new_due_date=today + timedelta(days=40),
        )
    cancelled_task.refresh_from_db()
    assert cancelled_task.due_date == orig_due

    done_task = Task.objects.create(
        title="Done action",
        unit=unit,
        assignee=central,
        created_by=central,
        status=TaskStatus.DONE,
        due_date=orig_due,
    )
    ta_done = RiskTreatmentAction.objects.create(risk=risk, task=done_task, created_by=central)
    with pytest.raises(ValidationError):
        review_treatment_action(
            ta_done,
            central,
            period_end=today,
            outcome=ActionReviewOutcome.DELIVERED,
            new_due_date=today + timedelta(days=40),
        )
    # Reviewing a DONE task without new_due_date remains allowed.
    review = review_treatment_action(
        ta_done,
        central,
        period_end=today,
        outcome=ActionReviewOutcome.DELIVERED,
        evidence_url="https://example.org/evidence",
    )
    assert review.outcome == ActionReviewOutcome.DELIVERED


@pytest.mark.django_db
def test_treatment_payload_tracks_role_owner_holder_changes(unit, user_factory):
    """treatment_payload must reflect owner_holder changes on role-held risks while keeping person-owned payloads unchanged."""
    from core.holders import holder_for
    from core.models import AccessRole
    from governance.models import GovernanceRisk, RiskStatus
    from governance.services.institutional_risks import treatment_payload

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role_a = AccessRole.objects.get(code=Role.GOVERNANCE_MANAGER)
    role_b = AccessRole.objects.create(code="RISK_ROLE_B", name="Risk Role B")
    holder_a = holder_for(role=role_a, unit=unit)
    holder_b = holder_for(role=role_b, unit=unit)
    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-TP", label="Operational"
        )

    person_risk = GovernanceRisk.objects.create(
        code="RSK-TP-PER",
        title="Person risk",
        description="Desc",
        unit=unit,
        owner=actor,
        category=cat,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        treatment_plan="Plan",
        status=RiskStatus.OPEN,
        next_review=timezone.localdate() + timedelta(days=90),
    )
    assert "owner_holder" not in treatment_payload(person_risk)

    role_risk = GovernanceRisk.objects.create(
        code="RSK-TP-ROL",
        title="Role risk",
        description="Desc",
        unit=unit,
        owner=None,
        owner_holder=holder_a,
        category=cat,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        treatment_plan="Plan",
        status=RiskStatus.OPEN,
        next_review=timezone.localdate() + timedelta(days=90),
    )
    payload_a = treatment_payload(role_risk)
    role_risk.owner_holder = holder_b
    payload_b = treatment_payload(role_risk)
    assert payload_a != payload_b
    assert payload_b["owner_holder"] == str(holder_b.pk)


@pytest.mark.django_db
def test_reconcile_baseline_risk_controls_follows_explicit_equivalence_over_reused_code(unit, user_factory):
    """reconcile_baseline_risk_controls must resolve explicit SCFControlEquivalence before same-code fallback."""
    from compliance.models import (
        BaselineRevision,
        BaselineState,
        ComplianceProgram,
        ProgramControl,
        SCFCatalogRelease,
        SCFControl,
        SCFControlEquivalence,
        SCFDomain,
    )
    from governance.models import GovernanceRisk, GovernanceRiskControl, RiskStatus
    from governance.services.risks import reconcile_baseline_risk_controls

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    r1 = SCFCatalogRelease.objects.create(
        version="2024.1", version_year=2024, version_minor=1, source_hash="a" * 64
    )
    r2 = SCFCatalogRelease.objects.create(
        version="2025.1", version_year=2025, version_minor=1, source_hash="b" * 64
    )
    dom1 = SCFDomain.objects.create(release=r1, code="GOV", name="Governance")
    dom2 = SCFDomain.objects.create(release=r2, code="GOV", name="Governance")
    c_old = SCFControl.objects.create(
        release=r1, domain=dom1, code="GOV-91", title="Original Control", weight=5
    )
    c_reused = SCFControl.objects.create(
        release=r2, domain=dom2, code="GOV-91", title="Unrelated Reused Code", weight=5
    )
    c_target = SCFControl.objects.create(
        release=r2, domain=dom2, code="GOV-99", title="Renamed Original Control", weight=5
    )
    SCFControlEquivalence.objects.create(
        source_release=r1,
        target_release=r2,
        source_control=c_old,
        target_control=c_target,
        match_kind="MANUAL",
        content_equal=True,
    )

    program = ComplianceProgram.objects.create(code="PRG-EQ-RSK", name="Program", unit=unit)
    b1 = BaselineRevision.objects.create(
        program=program, release=r1, revision=1, state=BaselineState.DRAFT, created_by=actor
    )
    b2 = BaselineRevision.objects.create(
        program=program, release=r2, revision=2, state=BaselineState.DRAFT, created_by=actor
    )
    pc_old = ProgramControl.objects.create(baseline=b1, control=c_old)
    pc_reused = ProgramControl.objects.create(baseline=b2, control=c_reused)
    pc_target = ProgramControl.objects.create(baseline=b2, control=c_target)
    BaselineRevision.objects.filter(pk=b1.pk).update(state=BaselineState.ACTIVE)
    pc_old.refresh_from_db()

    cat = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if cat is None:
        cat = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR-EQ", label="Operational"
        )
    risk = GovernanceRisk.objects.create(
        code="RSK-EQ-1",
        title="Risk",
        description="Desc",
        unit=unit,
        owner=actor,
        category=cat,
        probability=2,
        impact=2,
        residual_probability=2,
        residual_impact=2,
        treatment_plan="Plan",
        status=RiskStatus.OPEN,
        next_review=timezone.localdate() + timedelta(days=90),
    )
    link = GovernanceRiskControl.objects.create(risk=risk, program_control=pc_old, linked_by=actor)
    BaselineRevision.objects.filter(pk=b1.pk).update(state=BaselineState.SUPERSEDED)
    BaselineRevision.objects.filter(pk=b2.pk).update(state=BaselineState.ACTIVE)
    b2.refresh_from_db()

    reconcile_baseline_risk_controls(b2, actor)
    link.refresh_from_db()
    assert link.program_control_id == pc_target.pk
    assert link.program_control_id != pc_reused.pk


def _full_access_user(user_factory, code_suffix: str):
    from core.models import AccessRole, Capability, RoleAssignment

    user = user_factory(role=None)
    role, _ = AccessRole.objects.get_or_create(
        code=f"TEST_ALL_CAPS_{code_suffix}", defaults={"name": f"All caps {code_suffix}"}
    )
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    return user


@pytest.mark.django_db
def test_contract_review_list_handles_boundary_months(client, unit, user_factory):
    """contract_review_list must not 500 on ?month=0000-01 (ValueError) or ?month=9999-12 (OverflowError)."""
    user = _full_access_user(user_factory, "CRV")
    client.force_login(user)
    url = reverse("management:contract-review-list")
    assert client.get(url, {"month": "0000-01"}).status_code == 200
    assert client.get(url, {"month": "9999-12"}).status_code == 200


@pytest.mark.django_db
def test_finance_views_and_evaluator_handle_oversized_integer_params(client, unit, user_factory):
    """Oversized ?year= and >4300-digit evaluator params must not crash with OverflowError/ValueError."""
    from governance.models import Contract, ContractStatus, Supplier, SupplierEvaluation

    user = _full_access_user(user_factory, "FINBIG")
    client.force_login(user)
    huge = "9" * 20
    enormous = "9" * 4500

    entry_url = reverse("management:finance-entry-list")
    overview_url = reverse("management:finance")
    assert client.get(entry_url, {"year": huge}).status_code == 200
    assert client.get(entry_url, {"year": enormous}).status_code == 200
    assert client.get(overview_url, {"year": enormous}).status_code == 200

    today = timezone.localdate()
    supplier = Supplier.objects.create(
        legal_name="Eval Vendor", tax_id="22333444000192", tax_country="BR"
    )
    contract = Contract.objects.create(
        number="CT-EVAL-BIG",
        year=today.year,
        object="Support",
        unit=unit,
        supplier=supplier,
        status=ContractStatus.NORMAL,
    )
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        contract=contract,
        unit=unit,
        evaluator=user,
        period_start=today - timedelta(days=30),
        period_end=today,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="OK",
    )
    eval_url = reverse("management:supplier-evaluation-evaluator", kwargs={"pk": evaluation.pk})
    resp = client.post(eval_url, {"evaluator": enormous, "reason": "Reassign"})
    assert resp.status_code == 302


@pytest.mark.django_db
def test_finance_entries_for_includes_financial_execute_and_pay_on_direct_entries(unit, user_factory):
    """entries_for(user, 'read'|'export') must include FINANCIAL_EXECUTE/FINANCIAL_PAY on direct entries."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
    from governance.finance_models import BudgetAppropriation
    from governance.models import FinancialEntry, FinancialEntryType, Supplier
    from governance.services import finance

    other_unit = OrganizationUnit.objects.create(code="U-FIN-BUD", name="Budget Unit")
    today = timezone.localdate()
    supplier = Supplier.objects.create(
        legal_name="Direct Vendor", tax_id="33444555000103", tax_country="BR"
    )
    approp = BudgetAppropriation.objects.create(
        unit=unit,
        fiscal_year=today.year,
        code="APP-DIRECT-1",
        name="Direct credit",
        expense_nature="3.3.90.40",
        initial_amount=Decimal("5000.00"),
    )
    entry = FinancialEntry.objects.create(
        appropriation=approp,
        supplier=supplier,
        entry_type=FinancialEntryType.COMMITMENT,
        reference="NE-DIR-1",
        description="Direct commitment",
        amount=Decimal("100.00"),
        fiscal_year=today.year,
        occurred_on=today,
    )

    executor = user_factory(role=None)
    exec_role = AccessRole.objects.create(code="FIN_EXEC_ONLY", name="Financial executor")
    exec_role.capabilities.set(
        Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.FINANCIAL_EXECUTE)
        )
    )
    bud_role = AccessRole.objects.create(code="FIN_BUD_READ", name="Budget reader")
    bud_role.capabilities.set(Capability.objects.filter(code="governance.budget.read"))
    RoleAssignment.objects.create(user=executor, role=exec_role, unit=unit)
    RoleAssignment.objects.create(user=executor, role=bud_role, unit=other_unit)

    payer = user_factory(role=None)
    pay_role = AccessRole.objects.create(code="FIN_PAY_ONLY", name="Payment officer")
    pay_role.capabilities.set(
        Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.FINANCIAL_PAY)
        )
    )
    RoleAssignment.objects.create(user=payer, role=pay_role, unit=unit)

    assert finance.entries_for(executor, "read").filter(pk=entry.pk).exists()
    assert finance.entries_for(payer, "read").filter(pk=entry.pk).exists()


@pytest.mark.django_db
def test_procurement_projection_excludes_unrelated_procurements_and_contracts(unit, planning_case):
    """procurement_projection must only include procurements and contracts allocated to the budget item's action."""
    from governance.architecture_models import PlanningProcurementAllocation, PlanningSolutionAssessment
    from governance.models import (
        Contract,
        ContractStatus,
        PlanningAction,
        PlanningBudgetItem,
        PlanningDemand,
        PlanningProcurement,
        PlanningSolutionOption,
        ProcurementLot,
        Supplier,
    )
    from governance.services.contracts import procurement_projection

    manager, _approver, _cycle, _foundation, _need, revision, action_a = planning_case
    today = revision.start_date
    obj_ver = revision.ict_objective_versions.first()
    action_b = PlanningAction.objects.create(
        plan_revision=revision,
        objective=obj_ver,
        code="ACT-PROJ-B",
        title="Action B",
        description="Desc",
        owner=manager,
        execution_unit=unit,
        planned_start=today,
        planned_end=revision.end_date,
    )
    item_a = PlanningBudgetItem.objects.create(
        plan_revision=revision,
        action=action_a,
        fiscal_year=today.year,
        category="Item A",
        planned_amount=Decimal("200.00"),
    )
    item_b = PlanningBudgetItem.objects.create(
        plan_revision=revision,
        action=action_b,
        fiscal_year=today.year,
        category="Item B",
        planned_amount=Decimal("200.00"),
    )
    supplier = Supplier.objects.create(
        legal_name="Proj Vendor", tax_id="44555666000114", tax_country="BR"
    )
    c1 = Contract.objects.create(
        number="CT-P-1", year=today.year, object="C1", unit=unit, supplier=supplier, status=ContractStatus.NORMAL
    )
    c3 = Contract.objects.create(
        number="CT-P-3", year=today.year, object="C3", unit=unit, supplier=supplier, status=ContractStatus.NORMAL
    )
    demand = PlanningDemand.objects.create(
        title="Proc Demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Why",
        unit=unit,
        owner=manager,
        requester=manager,
    )
    p1 = PlanningProcurement.objects.create(
        demand=demand,
        title="Procurement 1",
        fiscal_year=today.year,
        pca_reference="PCA-1",
        dfd_url="https://example.org/dfd1",
        etp_url="https://example.org/etp1",
        tr_url="https://example.org/tr1",
        external_url="https://example.org/p1",
    )
    p2 = PlanningProcurement.objects.create(
        demand=demand,
        title="Procurement 2",
        fiscal_year=today.year,
        pca_reference="PCA-2",
        dfd_url="https://example.org/dfd2",
        etp_url="https://example.org/etp2",
        tr_url="https://example.org/tr2",
        external_url="https://example.org/p2",
    )
    ProcurementLot.objects.create(procurement=p1, number="1", title="Lot 1", contract=c1, state="AWARDED")
    ProcurementLot.objects.create(procurement=p2, number="1", title="Lot 1", contract=c1, state="AWARDED")
    ProcurementLot.objects.create(procurement=p2, number="2", title="Lot 2", contract=c3, state="AWARDED")
    PlanningProcurement.objects.filter(pk__in=[p1.pk, p2.pk]).update(state="CONTRACTED")

    opt = PlanningSolutionOption.objects.create(
        demand=demand,
        title="Proc Option",
        approach="BUY",
        description="Scope",
        expected_benefit="Benefit",
        risks="Low",
        person_days=Decimal("5.00"),
        assumptions="Standard",
    )
    assessment = PlanningSolutionAssessment.objects.create(
        plan_revision=revision,
        demand=demand,
        option=opt,
        requirements="Req",
        catalog_analysis="Analyzed",
        conclusion="GAP",
        procurement_scope="Proc scope",
        dimensions={"technical": {"applicable": True, "conclusion": "OK", "evidence": "OK"}},
    )
    PlanningProcurementAllocation.objects.create(
        procurement=p1,
        assessment=assessment,
        action=action_a,
        budget_item=item_a,
        fiscal_year=today.year,
        amount=Decimal("100.00"),
        scope="Scope A",
    )
    PlanningProcurementAllocation.objects.create(
        procurement=p2,
        assessment=assessment,
        action=action_b,
        budget_item=item_b,
        fiscal_year=today.year,
        amount=Decimal("100.00"),
        scope="Scope B",
    )

    projected, shared_contracts = procurement_projection(c1, item_a)
    assert projected == Decimal("100.00")
    assert shared_contracts == {c1.pk}


@pytest.mark.django_db
def test_acquisition_lot_item_edit_preserves_superseded_revision_sources(client, unit, planning_case):
    """Web item_edit on an open lot must not wipe consolidated sources from a superseded plan revision."""
    from governance.acquisition_models import (
        AcquisitionCatalog,
        AcquisitionCatalogItem,
        AcquisitionCatalogVersion,
        AcquisitionClassification,
        AcquisitionItem,
        AcquisitionItemSource,
        LimitState,
    )
    from governance.architecture_models import PlanningProcurementAllocation, PlanningSolutionAssessment
    from governance.models import (
        ICTPlanRevision,
        ICTPlanRevisionState,
        PlanningBudgetItem,
        PlanningDemand,
        PlanningProcurement,
        PlanningSolutionOption,
        ProcurementLot,
    )
    from governance.services.planning import create_plan_revision

    manager, _approver, _cycle, _foundation, _need, rev1, action1 = planning_case
    today = rev1.start_date

    catalog = AcquisitionCatalog.objects.create(identifier="cat-sup", name="Catalog", nature="GOODS")
    cat_ver = AcquisitionCatalogVersion.objects.create(
        catalog=catalog,
        source_name="cat-sup.csv",
        source_hash="d" * 64,
        profile_snapshot={},
        state="PUBLISHED",
        created_by=manager,
    )
    catalog.current_version = cat_ver
    catalog.save(update_fields=["current_version", "updated_at"])
    cat_class = AcquisitionClassification.objects.create(
        version=cat_ver,
        code="CL-SUP",
        name="Hardware",
        label="Hardware",
        depth=1,
        path=["CL-SUP"],
        path_hash="1" * 64,
    )
    cat_item = AcquisitionCatalogItem.objects.create(
        version=cat_ver,
        classification=cat_class,
        code="ITEM-001",
        normalized_code="ITEM-001",
        description="Laptop",
        normalized_description="laptop",
        nature="GOODS",
        selectable=True,
    )
    ai1 = AcquisitionItem.objects.create(
        action=action1,
        original_item=cat_item,
        description="Laptop R1",
        reference_date=today,
        unit="unit",
        maximum_state=LimitState.DEFINED,
        maximum_quantity=Decimal("5.000000"),
    )
    ICTPlanRevision.objects.filter(pk=rev1.pk).update(state=ICTPlanRevisionState.APPROVED)
    rev1.refresh_from_db()
    rev1.plan.current_revision = rev1
    rev1.plan.save(update_fields=["current_revision", "updated_at"])
    rev2 = create_plan_revision(rev1.plan, manager)
    action2 = rev2.planningactions.get(code=action1.code)
    b_item = PlanningBudgetItem.objects.create(
        plan_revision=rev2,
        action=action2,
        fiscal_year=today.year,
        category="Hardware",
        planned_amount=Decimal("1000.00"),
    )
    ai2 = AcquisitionItem.objects.filter(action=action2).first()
    if ai2 is None:
        ai2 = AcquisitionItem.objects.create(
            action=action2,
            original_item=cat_item,
            description="Laptop R2",
            reference_date=today,
            unit="unit",
            maximum_state=LimitState.DEFINED,
            maximum_quantity=Decimal("5.000000"),
        )
    ICTPlanRevision.objects.filter(pk=rev1.pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=rev2.pk).update(state=ICTPlanRevisionState.APPROVED)
    rev2.plan.current_revision = rev2
    rev2.plan.save(update_fields=["current_revision", "updated_at"])

    demand = PlanningDemand.objects.create(
        title="Lot Demand",
        category="SERVICE",
        description="Desc",
        expected_outcome="Outcome",
        justification="Why",
        unit=unit,
        owner=manager,
        requester=manager,
    )
    proc = PlanningProcurement.objects.create(
        demand=demand,
        title="Proc Sup",
        fiscal_year=today.year,
        pca_reference="PCA-SUP",
        dfd_url="https://example.org/dfd-sup",
        external_url="https://example.org/proc-sup",
    )
    opt = PlanningSolutionOption.objects.create(
        demand=demand,
        title="Sup Option",
        approach="BUY",
        description="Scope",
        expected_benefit="Benefit",
        risks="Low",
        person_days=Decimal("5.00"),
        assumptions="Standard",
    )
    assessment = PlanningSolutionAssessment.objects.create(
        plan_revision=rev2,
        demand=demand,
        option=opt,
        requirements="Req",
        catalog_analysis="Analyzed",
        conclusion="GAP",
        procurement_scope="Proc scope",
        dimensions={"technical": {"applicable": True, "conclusion": "OK", "evidence": "OK"}},
    )
    PlanningProcurementAllocation.objects.create(
        procurement=proc,
        assessment=assessment,
        budget_item=b_item,
        action=action2,
        fiscal_year=today.year,
        amount=Decimal("1000.00"),
        scope="Scope Sup",
    )
    lot = ProcurementLot.objects.create(procurement=proc, number="1", title="Lot 1", state="OPEN")
    lot_item = AcquisitionItem.objects.create(
        lot=lot,
        original_item=cat_item,
        description="Initial lot item",
        reference_date=today,
        unit="unit",
        maximum_state=LimitState.DEFINED,
        maximum_quantity=Decimal("10.000000"),
    )
    AcquisitionItemSource.objects.create(item=lot_item, source=ai1, quantity=Decimal("5.000000"))
    AcquisitionItemSource.objects.create(item=lot_item, source=ai2, quantity=Decimal("5.000000"))

    client.force_login(manager)
    edit_url = reverse("management:acquisition-item-edit", kwargs={"pk": lot_item.pk})
    get_resp = client.get(edit_url)
    assert get_resp.status_code == 200
    assert get_resp.context["has_hidden_sources"] is True

    post_resp = client.post(
        edit_url,
        data={
            "description": "Updated description only",
            "reference_date": today.isoformat(),
            "unit": "unit",
            "minimum_state": LimitState.NONE,
            "amount_state": LimitState.NONE,
            f"source_{ai2.pk}": "5.000000",
        },
    )
    assert post_resp.status_code == 302
    lot_item.refresh_from_db()
    assert lot_item.description == "Updated description only"
    assert lot_item.sources.count() == 2
    assert lot_item.maximum_quantity == Decimal("10.000000")


@pytest.mark.django_db
def test_retry_dead_job_blocks_unreadable_glpi_job(client, unit, user_factory):
    """retry_dead_job / API retry / web job_retry must enforce _can_view_job before requeuing."""
    from core.models import AccessRole, BackgroundJob, Capability, CapabilityCode, JobStatus, RoleAssignment

    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="JOB_RETRY_NO_SYNC", name="Jobs retry without synced data")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                CapabilityCode.JOBS_VIEW,
                "operation.jobs.read",
                CapabilityCode.JOBS_RETRY,
                "operation.jobs.execute",
            ]
        )
    )
    RoleAssignment.objects.create(user=actor, role=role, unit=None)

    job = BackgroundJob.objects.create(
        job_type="glpi.sync_connection",
        status=JobStatus.DEAD,
        payload={"connection_id": "00000000-0000-0000-0000-000000000001"},
        unique_key="glpi-dead-test",
    )

    client.force_login(actor)
    api_resp = client.post(
        reverse("job-retry", kwargs={"pk": job.pk}),
        data={"reason": "Try retry"},
        content_type="application/json",
    )
    assert api_resp.status_code == 403
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD

    from django.core.exceptions import PermissionDenied

    from governance.management_views.operations import retry_dead_job

    with pytest.raises(PermissionDenied):
        retry_dead_job(job.pk, actor=actor, reason="Try retry direct", request_id="req-direct")
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD

    web_resp = client.post(
        reverse("management:job-retry", kwargs={"pk": job.pk}),
        data={"reason": "Try retry web"},
    )
    assert web_resp.status_code in (302, 403)
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD


@pytest.mark.django_db
def test_release_unit_of_handles_version_level_delivery_without_stage(client, unit, user_factory):
    """unit_of must skip nullable stage=None and resolve unit via contribution for version-level deliveries."""
    from governance.models import Service
    from governance.release_api import unit_of
    from governance.release_models import ItemVersion
    from work.models import Project, Task, TaskStructure
    from work.release_models import ReleaseDelivery, VersionProject

    admin = _full_access_user(user_factory, "RELDEL")
    today = timezone.localdate()
    svc = Service.objects.create(
        name="Svc Del", service_type="BUSINESS", description="Desc", unit=unit, owner=admin
    )
    version = ItemVersion.objects.create(
        unit=unit,
        owner=admin,
        service=svc,
        label="1.0.0",
        created_by=admin,
        content={
            "name": "Svc Del",
            "description": "Desc",
            "audience": "All",
            "request_instructions": "Portal",
            "request_url": "https://example.org",
            "service_hours": "24x7",
            "availability_target": "99.9",
            "rto_hours": 4,
            "rpo_hours": 1,
            "support_contact": "ops@example.org",
        },
    )
    project = Project.objects.create(
        code="PRJ-VDEL",
        title="Project",
        unit=unit,
        manager=admin,
        created_by=admin,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    vp = VersionProject.objects.create(version=version, project=project)
    task = Task.objects.create(
        title="Delivery task",
        unit=unit,
        project=project,
        assignee=admin,
        created_by=admin,
        structure_type=TaskStructure.PACKAGE,
    )

    unsaved = ReleaseDelivery(contribution=vp, task=task, stage=None, required=True)
    assert unit_of(unsaved) == unit.pk

    client.force_login(admin)
    resp = client.post(
        reverse("release-deliveries-list"),
        data={"contribution": str(vp.pk), "task": str(task.pk), "required": True},
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content


@pytest.mark.django_db
def test_release_delivery_update_enforces_original_project_management(client, unit, user_factory):
    """PATCH on ReleaseDelivery must verify can_manage_project on the ORIGINAL project before reassigning."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import Service
    from governance.release_models import (
        DeploymentTarget,
        ItemVersion,
        Release,
        ReleaseItem,
        ReleaseStage,
        StageItem,
    )
    from governance.services.releases import RELEASE_CAP, VERSION_CAP
    from integrations.release_models import ReleaseExecutor
    from work.models import Project, ProjectMember, Task, TaskStructure
    from work.release_models import ReleaseDelivery, VersionProject

    admin = _full_access_user(user_factory, "RELHIJ")
    attacker = user_factory(role=None)
    role = AccessRole.objects.create(code="REL_DEL_HIJACK", name="Version updater")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(VERSION_CAP),
                *granular_codes_for_capability(RELEASE_CAP),
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            ]
        )
    )
    RoleAssignment.objects.create(user=attacker, role=role, unit=unit)

    today = timezone.localdate()
    svc = Service.objects.create(
        name="Svc Hijack", service_type="BUSINESS", description="Desc", unit=unit, owner=admin
    )
    version = ItemVersion.objects.create(
        unit=unit,
        owner=admin,
        service=svc,
        label="1.0.0",
        created_by=admin,
        content={
            "name": "Svc Hijack",
            "description": "Desc",
            "audience": "All",
            "request_instructions": "Portal",
            "request_url": "https://example.org",
            "service_hours": "24x7",
            "availability_target": "99.9",
            "rto_hours": 4,
            "rpo_hours": 1,
            "support_contact": "ops@example.org",
        },
    )
    proj_a = Project.objects.create(
        code="PRJ-A-HIJ",
        title="Project A",
        unit=unit,
        manager=admin,
        created_by=admin,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    ProjectMember.objects.create(project=proj_a, user=attacker, unit=unit, added_by=admin)
    proj_b = Project.objects.create(
        code="PRJ-B-HIJ",
        title="Project B",
        unit=unit,
        manager=attacker,
        created_by=admin,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    vp_a = VersionProject.objects.create(version=version, project=proj_a)
    vp_b = VersionProject.objects.create(version=version, project=proj_b)
    task_a = Task.objects.create(
        title="Task A",
        unit=unit,
        project=proj_a,
        assignee=admin,
        created_by=admin,
        structure_type=TaskStructure.PACKAGE,
    )
    task_b = Task.objects.create(
        title="Task B",
        unit=unit,
        project=proj_b,
        assignee=attacker,
        created_by=attacker,
        structure_type=TaskStructure.PACKAGE,
    )
    target = DeploymentTarget.objects.create(
        unit=unit, environment=DeploymentTarget.Environment.PRODUCTION, audience="General"
    )
    executor = ReleaseExecutor.objects.create(unit=unit, name="Manual Hijack", manual=True)
    rel = Release.objects.create(
        code="REL-HIJ",
        title="Rel Hijack",
        unit=unit,
        owner=admin,
        justification="Go",
        acceptance_criteria="Criteria",
        communication="Comm",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    rel_item = ReleaseItem.objects.create(release=rel, version=version)
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=rel,
        target=target,
        executor=executor,
        position=1,
        title="Deploy",
        planned_start=now + timedelta(hours=1),
        planned_end=now + timedelta(hours=2),
    )
    StageItem.objects.create(stage=stage, item=rel_item)
    delivery = ReleaseDelivery.objects.create(
        contribution=vp_a, task=task_a, stage=stage, required=True
    )

    client.force_login(attacker)
    resp = client.patch(
        reverse("release-deliveries-detail", kwargs={"pk": delivery.pk}),
        data={"contribution": str(vp_b.pk), "task": str(task_b.pk), "required": False},
        content_type="application/json",
    )
    assert resp.status_code == 403
    delivery.refresh_from_db()
    assert delivery.contribution_id == vp_a.pk
    assert delivery.required is True


@pytest.mark.django_db
def test_release_stage_clean_forbids_moving_stage_between_releases(unit, user_factory):
    """ReleaseStage.clean() must reject moving an existing stage from an APPROVED release into a DRAFT release."""
    from django.core.exceptions import ValidationError

    from governance.release_models import DeploymentTarget, Release, ReleaseStage
    from integrations.release_models import ReleaseExecutor

    admin = _full_access_user(user_factory, "RELSTG")
    target = DeploymentTarget.objects.create(
        unit=unit, environment=DeploymentTarget.Environment.PRODUCTION, audience="General"
    )
    executor = ReleaseExecutor.objects.create(unit=unit, name="Manual Exec", manual=True)
    r1 = Release.objects.create(
        code="REL-1",
        title="Approved Rel",
        unit=unit,
        owner=admin,
        justification="Go",
        acceptance_criteria="Criteria",
        communication="Comm",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    r2 = Release.objects.create(
        code="REL-2",
        title="Draft Rel",
        unit=unit,
        owner=admin,
        justification="Go 2",
        acceptance_criteria="Criteria",
        communication="Comm",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=r1,
        target=target,
        executor=executor,
        position=1,
        title="Deploy",
        planned_start=now + timedelta(hours=1),
        planned_end=now + timedelta(hours=2),
    )
    Release.objects.filter(pk=r1.pk).update(state=Release.State.APPROVED)

    stage.release = r2
    with pytest.raises(ValidationError):
        stage.clean()


@pytest.mark.django_db
def test_protect_catalog_edges_blocks_relation_change_off_controlled_edge(unit, user_factory):
    """protect_catalog_edges must block changing a controlled DEPENDS_ON edge's relation to PROVIDED_BY."""
    from django.core.exceptions import ValidationError

    from governance.models import Service, Supplier
    from governance.release_models import DeploymentState, DeploymentTarget, ItemVersion
    from governance.topology_models import NodeKind, RelationKind, TopologyEdge, TopologyNode

    admin = _full_access_user(user_factory, "TOPEDG")
    svc_a = Service.objects.create(
        name="Svc A Edge", service_type="BUSINESS", description="Desc", unit=unit, owner=admin
    )
    svc_b = Service.objects.create(
        name="Svc B Edge", service_type="TECHNICAL", description="Desc", unit=unit, owner=admin
    )
    supplier = Supplier.objects.create(
        legal_name="Edge Vendor", tax_id="66777888000136", tax_country="BR"
    )
    ver_a = ItemVersion.objects.create(
        unit=unit,
        owner=admin,
        service=svc_a,
        label="1.0.0",
        created_by=admin,
        content={
            "name": "Svc A Edge",
            "description": "Desc",
            "audience": "All",
            "request_instructions": "Portal",
            "request_url": "https://example.org",
            "service_hours": "24x7",
            "availability_target": "99.9",
            "rto_hours": 4,
            "rpo_hours": 1,
            "support_contact": "ops@example.org",
        },
    )
    target = DeploymentTarget.objects.create(
        unit=unit, environment=DeploymentTarget.Environment.PRODUCTION, audience="General"
    )
    DeploymentState.objects.create(
        target_environment=target,
        service=svc_a,
        installed=ver_a,
        confirmed_by=admin,
        confirmed_at=timezone.now(),
    )
    node_a = TopologyNode.objects.get(service=svc_a)
    node_b = TopologyNode.objects.get(service=svc_b)
    node_sup, _ = TopologyNode.objects.get_or_create(
        supplier=supplier, defaults={"kind": NodeKind.SUPPLIER, "name": supplier.legal_name, "unit": unit}
    )

    from governance.services.releases import projection_write

    token = projection_write.set(True)
    try:
        edge = TopologyEdge.objects.create(
            source=node_a, target=node_b, relation=RelationKind.DEPENDS_ON
        )
    finally:
        projection_write.reset(token)

    edge.relation = RelationKind.PROVIDED_BY
    edge.target = node_sup
    with pytest.raises(ValidationError):
        edge.save()


@pytest.mark.django_db
def test_release_stage_activate_and_deactivate_reject_null_notes(client, unit, user_factory, settings):
    """activate and deactivate API actions must validate via NotesSerializer instead of coercing None to 'None'."""
    from governance.release_models import DeploymentTarget, Release, ReleaseStage
    from integrations.release_models import ReleaseExecutor

    settings.RELEASE_ALLOWED_ORIGINS = ["https://exec.example.org"]
    admin = _full_access_user(user_factory, "RELACT")
    target = DeploymentTarget.objects.create(
        unit=unit, environment=DeploymentTarget.Environment.PRODUCTION, audience="General"
    )
    executor = ReleaseExecutor.objects.create(
        unit=unit,
        name="Auto Act",
        manual=False,
        protocol_version=2,
        endpoint="https://exec.example.org",
        secret="s" * 32,
        supports_activation=True,
    )
    rel = Release.objects.create(
        code="REL-ACT",
        title="Rel Act",
        unit=unit,
        owner=admin,
        justification="Go",
        acceptance_criteria="Criteria",
        communication="Comm",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=rel,
        target=target,
        executor=executor,
        position=1,
        title="Stage",
        activation_required=True,
        planned_start=now + timedelta(hours=1),
        planned_end=now + timedelta(hours=2),
    )

    client.force_login(admin)
    for action_name in ("activate", "deactivate"):
        resp = client.post(
            reverse(f"release-stages-{action_name}", kwargs={"pk": stage.pk}),
            data={"notes": None},
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert "notes" in str(resp.json())


@pytest.mark.django_db
def test_portfolio_references_mixin_preserves_hidden_singular_fks_on_patch_and_put(
    client, unit, user_factory
):
    """PortfolioReferencesMixin must preserve redacted singular portfolio FKs on PATCH and PUT."""
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import (
        ContinuityPlan,
        IndicatorDirection,
        IndicatorManagementLevel,
        IndicatorNature,
        IndicatorPeriodicity,
        PerformanceIndicator,
        Product,
        Service,
    )

    admin = _full_access_user(user_factory, "PORTMX")
    today = timezone.localdate()
    strategy = ReferenceValue.objects.filter(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY, active=True
    ).first()
    if strategy is None:
        strategy = ReferenceValue.objects.create(
            kind=ReferenceValueKind.CONTINUITY_STRATEGY, code="BKP-MIX", label="Backup"
        )
    product = Product.objects.create(name="Hidden Product", description="Desc", unit=unit, owner=admin)
    service = Service.objects.create(
        name="Visible Service", service_type="BUSINESS", description="Desc", unit=unit, owner=admin
    )
    uom = ReferenceValue.objects.filter(kind=ReferenceValueKind.INDICATOR_UNIT, active=True).first()
    if uom is None:
        uom = ReferenceValue.objects.create(
            kind=ReferenceValueKind.INDICATOR_UNIT, code="PCT-MIX", label="%"
        )
    indicator = PerformanceIndicator.objects.create(
        code="IND-HID-PROD",
        name="Indicator",
        description="Desc",
        unit=unit,
        owner=admin,
        product=product,
        unit_of_measure=uom,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="x",
        target_value=Decimal("90"),
    )
    plan = ContinuityPlan.objects.create(
        code="BCP-HID-PROD",
        title="Plan",
        unit=unit,
        product=product,
        strategy=strategy,
        owner=admin,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        communication_plan="Notify stakeholders",
        next_review=today + timedelta(days=90),
    )

    editor = user_factory(role=None)
    role = AccessRole.objects.create(code="NO_PROD_EDITOR", name="Editor without products")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.INDICATORS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.CONTINUITY_MANAGE),
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
            ]
        )
    )
    RoleAssignment.objects.create(user=editor, role=role, unit=unit)

    client.force_login(editor)
    # 1. PerformanceIndicator PATCH {"product": null, "name": "New"} keeps hidden product.
    ind_url = reverse("performanceindicator-detail", kwargs={"pk": indicator.pk})
    get_ind = client.get(ind_url)
    assert get_ind.status_code == 200
    assert get_ind.json()["product"] is None
    patch_ind = client.patch(
        ind_url,
        data={"product": None, "name": "Renamed indicator"},
        content_type="application/json",
    )
    assert patch_ind.status_code == 200, patch_ind.content
    indicator.refresh_from_db()
    assert indicator.product_id == product.pk
    assert indicator.name == "Renamed indicator"

    # 2. ContinuityPlan PUT echoing redacted {"product": null} succeeds and preserves hidden product;
    # PATCH {"product": null, "service": service.pk} must NOT wipe product to swap in service.
    bcp_url = reverse("continuityplan-detail", kwargs={"pk": plan.pk})
    get_bcp = client.get(bcp_url)
    assert get_bcp.status_code == 200
    payload = get_bcp.json()
    assert payload["product"] is None
    payload["title"] = "Updated BCP Title"
    put_bcp = client.put(bcp_url, data=payload, content_type="application/json")
    assert put_bcp.status_code == 200, put_bcp.content
    plan.refresh_from_db()
    assert plan.product_id == product.pk
    assert plan.title == "Updated BCP Title"

    patch_bcp = client.patch(
        bcp_url,
        data={"product": None, "service": str(service.pk)},
        content_type="application/json",
    )
    assert patch_bcp.status_code == 400
    plan.refresh_from_db()
    assert plan.product_id == product.pk
    assert plan.service_id is None


@pytest.mark.django_db
def test_ingest_capacity_reuses_ineffective_improvement_instead_of_duplicating(unit, user_factory):
    """ingest_capacity must reuse an existing improvement verified effective=False instead of duplicating."""
    from governance.models import Service
    from governance.service_management_models import CapacityMetric, ServiceImprovement
    from governance.services import service_management

    owner = _full_access_user(user_factory, "CAPOWN")
    reviewer = _full_access_user(user_factory, "CAPREV")
    svc = Service.objects.create(
        name="Svc Cap", service_type="BUSINESS", description="Desc", unit=unit, owner=owner
    )
    metric = CapacityMetric.objects.create(
        unit=unit,
        owner=owner,
        service=svc,
        title="CPU headroom",
        resource_kind="TECHNICAL",
        unit_of_measure="cores",
        capacity=Decimal("100"),
        warning_percent=Decimal("80"),
        critical_percent=Decimal("95"),
    )
    now = timezone.now()
    service_management.ingest_capacity(
        actor=owner,
        values={
            "unit": unit,
            "owner": owner,
            "title": "Warn obs",
            "metric": metric,
            "source": "prom",
            "external_id": "cap-1",
            "measured_at": now - timedelta(hours=2),
            "value": Decimal("85"),
        },
    )
    imp = ServiceImprovement.objects.get(capacity_observation__metric=metric)
    imp.action_taken = "Tuned workers"
    imp.action_recorded_at = now - timedelta(hours=1)
    imp.save()
    service_management.verify_record(
        actor=reviewer, record=imp, notes="Still saturated", effective=False
    )

    service_management.ingest_capacity(
        actor=owner,
        values={
            "unit": unit,
            "owner": owner,
            "title": "Crit obs",
            "metric": metric,
            "source": "prom",
            "external_id": "cap-2",
            "measured_at": now,
            "value": Decimal("98"),
        },
    )
    items = list(ServiceImprovement.objects.filter(capacity_observation__metric=metric))
    assert len(items) == 1
    assert items[0].pk == imp.pk
    assert items[0].priority == "HIGH"


@pytest.mark.django_db
def test_collect_execution_evidence_succeeds_with_blank_release_callback_base_url(
    unit, user_factory, settings
):
    """collect_execution_evidence must produce a valid EvidenceArtifact URL even when RELEASE_CALLBACK_BASE_URL is blank."""
    from compliance.models import (
        AssessmentCampaign,
        BaselineRevision,
        BaselineState,
        CampaignStatus,
        ComplianceProgram,
        ControlAssessment,
        ProgramControl,
        SCFCatalogRelease,
        SCFControl,
        SCFDomain,
        TestExecution,
    )
    from governance.release_models import DeploymentTarget, Release, ReleaseStage
    from governance.service_management_models import ExecutionEvidenceCollection
    from governance.services.service_management import collect_execution_evidence
    from integrations.release_models import ReleaseExecution, ReleaseExecutor

    settings.RELEASE_CALLBACK_BASE_URL = ""
    settings.GOVTIC_PUBLIC_URL = ""
    actor = _full_access_user(user_factory, "EVIDCOL")
    today = timezone.localdate()

    rel_cat = SCFCatalogRelease.objects.create(
        version="2026.9", version_year=2026, version_minor=9, source_hash="c" * 64
    )
    dom = SCFDomain.objects.create(release=rel_cat, code="OPS", name="Operations")
    ctrl = SCFControl.objects.create(
        release=rel_cat, domain=dom, code="OPS-01", title="Release Control", weight=5
    )
    program = ComplianceProgram.objects.create(code="PRG-EVID", name="Program", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program, release=rel_cat, revision=1, state=BaselineState.DRAFT, created_by=actor
    )
    pc = ProgramControl.objects.create(baseline=baseline, control=ctrl)
    BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Campaign",
        status=CampaignStatus.ACTIVE,
        starts_on=today,
        due_date=today + timedelta(days=30),
        created_by=actor,
    )
    assessment = ControlAssessment.objects.create(
        campaign=campaign,
        program_control=pc,
        executor=actor,
        due_date=today + timedelta(days=15),
    )
    test_exec = TestExecution.objects.create(
        assessment=assessment, result="PASS", notes="OK"
    )

    target = DeploymentTarget.objects.create(
        unit=unit, environment=DeploymentTarget.Environment.PRODUCTION, audience="General"
    )
    executor = ReleaseExecutor.objects.create(unit=unit, name="Manual Evid", manual=True)
    release = Release.objects.create(
        code="REL-EV",
        title="Rel Ev",
        unit=unit,
        owner=actor,
        justification="Go",
        acceptance_criteria="Criteria",
        communication="Comm",
        deployment_plan="Plan",
        rollback_plan="Rollback",
    )
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=release,
        target=target,
        executor=executor,
        position=1,
        title="Deploy",
        planned_start=now + timedelta(hours=1),
        planned_end=now + timedelta(hours=2),
    )
    operation = ReleaseExecution.objects.create(
        stage=stage,
        executor=executor,
        action="DEPLOY",
        state="SUCCEEDED",
        payload={"destination": "prod", "items": []},
        result={"ok": True},
        requested_by=actor,
    )
    collection = ExecutionEvidenceCollection.objects.create(
        unit=unit,
        owner=actor,
        title="Stage deploy evidence",
        stage=stage,
        test_execution=test_exec,
    )

    result = collect_execution_evidence(collection.pk, operation.pk)
    assert "evidence_id" in result


@pytest.mark.django_db
def test_ensure_change_review_and_continuity_improvement_handle_inactive_owner(
    unit, user_factory, monkeypatch
):
    """ensure_change_review and continuity_improvement must fall back to an active owner when original owner is inactive."""
    from governance.models import (
        ChangeAssessment,
        ChangeStatus,
        ContinuityExercise,
        ContinuityPlan,
        ExerciseOutcome,
        Service,
    )
    from governance.services.service_management import continuity_improvement, ensure_change_review

    monkeypatch.setattr("governance.services.pdca.planning_enforced", lambda: False)

    active_user = _full_access_user(user_factory, "INACTREV")
    departed = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    now = timezone.now()
    strategy = ReferenceValue.objects.filter(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY, active=True
    ).first()
    if strategy is None:
        strategy = ReferenceValue.objects.create(
            kind=ReferenceValueKind.CONTINUITY_STRATEGY, code="BKP-IN", label="Backup"
        )
    change_type = ReferenceValue.objects.filter(kind=ReferenceValueKind.CHANGE_TYPE, active=True).first()
    if change_type is None:
        change_type = ReferenceValue.objects.create(
            kind=ReferenceValueKind.CHANGE_TYPE, code="APP-INACT", label="App"
        )
    change = ChangeAssessment.objects.create(
        external_reference="CHG-INACT-REV",
        title="Failed Change",
        unit=unit,
        change_type=change_type,
        requester=departed,
        owner=departed,
        decision_by=active_user,
        operational_class="EMERGENCY",
        status=ChangeStatus.FAILED,
        planned_start=now - timedelta(days=2),
        planned_end=now - timedelta(days=1),
        likelihood=2,
        impact_score=2,
    )
    svc = Service.objects.create(
        name="Svc Cont Inact", service_type="BUSINESS", description="Desc", unit=unit, owner=active_user
    )
    plan = ContinuityPlan.objects.create(
        code="BCP-INACT",
        title="Plan",
        unit=unit,
        service=svc,
        strategy=strategy,
        owner=active_user,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        next_review=today + timedelta(days=90),
    )
    ex_type = ReferenceValue.objects.filter(
        kind=ReferenceValueKind.EXERCISE_TYPE, active=True
    ).first()
    if ex_type is None:
        ex_type = ReferenceValue.objects.create(
            kind=ReferenceValueKind.EXERCISE_TYPE, code="TBL-INACT", label="Tabletop"
        )
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=ex_type,
        scheduled_for=today - timedelta(days=2),
        occurred_on=today - timedelta(days=1),
        led_by=departed,
        outcome=ExerciseOutcome.FAILED,
        corrective_actions="Fix failover",
    )

    departed.is_active = False
    departed.save(update_fields=["is_active"])

    review = ensure_change_review(change)
    assert review is not None
    assert review.owner.is_active is True

    imp = continuity_improvement(exercise, active_user)
    assert imp is not None
    assert imp.owner.is_active is True


@pytest.mark.django_db
def test_ingest_observation_leaves_measurement_pending_on_overlapping_measurement(
    unit, user_factory, planning_case
):
    """_project_observation must leave measurement_pending=True instead of aborting ingest_observation on date overlap."""
    from datetime import UTC, datetime

    from governance.models import (
        ICTPlanRevision,
        ICTPlanRevisionState,
        IndicatorDirection,
        IndicatorManagementLevel,
        IndicatorMeasurement,
        IndicatorNature,
        IndicatorPeriodicity,
        MeasurementState,
        PerformanceIndicator,
        Service,
    )
    from governance.service_management_models import ServiceAgreement, ServiceImprovement
    from governance.services.service_management import ingest_observation

    manager, _approver, _cycle, _foundation, _need, revision, action = planning_case
    actor = manager
    today = revision.start_date
    uom = ReferenceValue.objects.filter(kind=ReferenceValueKind.INDICATOR_UNIT, active=True).first()
    if uom is None:
        uom = ReferenceValue.objects.create(
            kind=ReferenceValueKind.INDICATOR_UNIT, code="PCT-OBS", label="%"
        )
    svc = Service.objects.create(
        name="Svc Obs", service_type="BUSINESS", description="Desc", unit=unit, owner=actor
    )
    ind = PerformanceIndicator.objects.create(
        code="IND-OBS-OVL",
        name="Availability",
        description="Desc",
        unit=unit,
        owner=actor,
        service=svc,
        unit_of_measure=uom,
        management_level=IndicatorManagementLevel.OPERATIONAL,
        nature=IndicatorNature.PROCESS,
        direction=IndicatorDirection.AT_LEAST,
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="x",
        target_value=Decimal("99.50"),
    )
    action.linked_indicators.add(ind)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.plan.current_revision = revision
    revision.plan.save(update_fields=["current_revision", "updated_at"])

    month_start = today.replace(day=1)
    month_end = month_start + timedelta(days=29)
    IndicatorMeasurement.objects.create(
        indicator=ind,
        period_start=month_start,
        period_end=month_end,
        actual_value=Decimal("99.90"),
        measured_by=actor,
        state=MeasurementState.DRAFT,
    )
    agreement = ServiceAgreement.objects.create(
        unit=unit,
        owner=actor,
        service=svc,
        indicator=ind,
        title="SLA v1",
        audience="All",
        valid_from=month_start - timedelta(days=10),
        valid_until=month_end + timedelta(days=60),
        calendar="24x7",
        availability_target=Decimal("99.50"),
        response_minutes=15,
        resolution_minutes=60,
        approved_by=actor,
        approved_at=timezone.now(),
    )

    obs = ingest_observation(
        actor=actor,
        values={
            "unit": unit,
            "owner": actor,
            "title": "Weekly SLA observation",
            "agreement": agreement,
            "source": "monitor",
            "external_id": "obs-overlap-1",
            "period_start": datetime(month_start.year, month_start.month, month_start.day, tzinfo=UTC),
            "period_end": datetime(
                (month_start + timedelta(days=7)).year,
                (month_start + timedelta(days=7)).month,
                (month_start + timedelta(days=7)).day,
                tzinfo=UTC,
            ),
            "quality": "COMPLETE",
            "availability": Decimal("95.00"),
            "response_minutes": 10,
            "resolution_minutes": 30,
            "method": "synthetic",
            "evidence": "Weekly report",
        },
    )
    assert obs.measurement_id is None
    assert obs.measurement_pending is True
    assert ServiceImprovement.objects.filter(observation=obs).exists()
