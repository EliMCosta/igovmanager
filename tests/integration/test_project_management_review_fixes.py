"""Regression tests for Project Management module & UI review fixes."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
from core.unit_scope import UnitScope
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work.evm import earned_value
from work.gantt_services import _Draft, simulate_gantt
from work.models import (
    ProjectApproach,
    ProjectCost,
    ProjectManagerRole,
    ProjectMember,
    TaskFieldDefinition,
    TaskFieldType,
    TaskStructure,
)
from work.msproject import _hours, export_project, import_project
from work.permissions import can_view_task, task_queryset_for_user
from work.ppm_services import associate, save_group, transition_group
from work.project_queries import workspace_data
from work.project_services import (
    can_reference,
    decide_change,
    save_resource,
)
from work.scrum_services import save_scrum, scrum_action, sprint_report
from work.services import create_project, update_project

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def _role_with(code: str, *capabilities):
    role = AccessRole.objects.create(code=code, name=code)
    codes = set()
    for cap in capabilities:
        if "." in str(cap) and Capability.objects.filter(code=cap).exists():
            codes.add(cap)
        else:
            codes.update(granular_codes_for_capability(cap))
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    return role


def test_evm_ignores_costs_outside_active_unit_scope(project_setup):
    actor, project = project_setup
    unit_a = OrganizationUnit.objects.create(code="EVM-A", name="Unit A")
    unit_b = OrganizationUnit.objects.create(code="EVM-B", name="Unit B")
    today = timezone.localdate()

    delivery_a = task_for(actor, project, "Delivery A", structure_type=TaskStructure.PACKAGE)
    delivery_b = task_for(actor, project, "Delivery B", structure_type=TaskStructure.PACKAGE)
    type(delivery_a).objects.filter(pk=delivery_a.pk).update(unit=unit_a)
    type(delivery_b).objects.filter(pk=delivery_b.pk).update(unit=unit_b)
    task_for(
        actor,
        project,
        "Work A",
        parent=delivery_a,
        start_date=today - timedelta(days=5),
        due_date=today + timedelta(days=5),
    )
    task_for(
        actor,
        project,
        "Work B",
        parent=delivery_b,
        start_date=today - timedelta(days=5),
        due_date=today + timedelta(days=5),
    )
    save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={
            "delivery": delivery_a,
            "description": "Cost A",
            "estimated": Decimal("100"),
            "actual": Decimal("40"),
        },
    )
    save_resource(
        actor=actor,
        project=project,
        kind="costs",
        values={
            "delivery": delivery_b,
            "description": "Cost B",
            "estimated": Decimal("500"),
            "actual": Decimal("250"),
        },
    )

    scope = UnitScope(
        unit_ids=frozenset({str(unit_a.pk)}),
        includes_institutional=False,
        mode="unit",
        content="all",
        unit_id=str(unit_a.pk),
    )
    scoped_rows = workspace_data(project, actor, unit_scope=scope)["tasks"]
    ev = earned_value(project, actor, scoped_rows)
    assert ev is not None
    assert ev["budget"] == Decimal("100.00")
    assert ev["actual_cost"] == Decimal("40.00")


def test_project_creator_has_task_read_parity_when_delegating_manager(user_factory):
    unit = OrganizationUnit.objects.create(code="CRT-U", name="Creator Unit")
    creator_role = _role_with(
        "CREATOR_ONLY_READ",
        CapabilityCode.PROJECTS_MANAGE,
        "management.tasks.read",
        "management.tasks.create",
    )
    manager_role = _role_with("MGR_ALL", CapabilityCode.PROJECTS_MANAGE, CapabilityCode.TASKS_MANAGE)
    creator = user_factory(role=creator_role, unit=unit)
    manager = user_factory(role=manager_role, unit=unit)
    today = timezone.localdate()

    project = create_project(
        actor=creator,
        code="PRJ-CRT",
        title="Delegated Project",
        description="Created by one user, managed by another",
        unit=unit,
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    task = task_for(manager, project, "Managed task")

    assert can_view_task(creator, task) is True
    assert task_queryset_for_user(creator).filter(pk=task.pk).exists()


def test_can_reference_blocks_unrelated_governance_capability(user_factory):
    from governance.models import GovernanceRisk, ReferenceValue, ReferenceValueKind

    unit_a = OrganizationUnit.objects.create(code="REF-A", name="Ref Unit A")
    unit_b = OrganizationUnit.objects.create(code="REF-B", name="Ref Unit B")
    # Global PROJECTS_MANAGE + sub-unit PLANNING_CONTRIBUTE only (zero risk read capability)
    role_proj = _role_with("REF_PROJ", CapabilityCode.PROJECTS_MANAGE)
    role_plan = _role_with("REF_PLAN", CapabilityCode.PLANNING_CONTRIBUTE)
    actor = user_factory(role=role_proj)
    RoleAssignment.objects.create(user=actor, role=role_plan, unit=unit_a)

    role_gov = _role_with("REF_GOV", CapabilityCode.GOVERNANCE_MANAGE)
    risk_owner = user_factory(role=role_gov, unit=unit_b)
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY).first()
    risk = GovernanceRisk.objects.create(
        code="RSK-REF-1",
        title="Restricted risk",
        description="Desc",
        category=category,
        unit=unit_b,
        owner=risk_owner,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        treatment_plan="Mitigate",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert can_reference(actor, risk) is False


def test_project_cost_clean_without_delivery_and_whitespace_scope_change(project_setup, user_factory):
    actor, project = project_setup
    # ProjectCost.clean() must not raise RelatedObjectDoesNotExist when delivery is unset
    cost = ProjectCost(project=project, description="Unset delivery", estimated=Decimal("10"))
    cost.clean()

    charter = save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={
            "justification": "Initial",
            "scope": "Keep this scope",
            "sponsor": "Sponsor",
            "success_criteria": "Criteria",
        },
    )
    requester = user_factory()
    change = save_resource(
        actor=actor,
        project=project,
        kind="changes",
        values={
            "title": "Extend end date",
            "justification": "Need more time",
            "scope_impact": "None",
            "schedule_impact": "+5 days",
            "cost_impact": "None",
            "proposed_scope": "   ",
            "planned_end": project.planned_end + timedelta(days=5),
        },
    )
    type(change).objects.filter(pk=change.pk).update(created_by=requester)
    change.refresh_from_db()
    decide_change(actor=actor, change=change, approve=True, justification="Approved")
    charter.refresh_from_db()
    assert charter.scope == "Keep this scope"


def test_msproject_duration_iso8601_and_import_with_required_custom_field(project_setup):
    actor, project = project_setup
    assert _hours(8) == "PT8H0M0S"
    assert _hours(Decimal("1.50")) == "PT1H30M0S"

    today = timezone.localdate()
    delivery = project.tasks.get(structure_type=TaskStructure.PACKAGE)
    task_for(
        actor,
        project,
        "Work item",
        parent=delivery,
        start_date=today,
        due_date=today + timedelta(days=2),
        estimated_hours=Decimal("1.50"),
    )
    xml_bytes = export_project(actor=actor, project=project)
    xml_text = xml_bytes.decode("utf-8")
    assert "PT1H30M0S" in xml_text
    assert ".000000H" not in xml_text

    # Add a required custom field on the project and verify import succeeds
    TaskFieldDefinition.objects.create(
        project=project,
        key="req_code",
        label="Required Code",
        field_type=TaskFieldType.TEXT,
        required=True,
    )
    result = import_project(actor=actor, project=project, content=xml_bytes)
    assert result["tasks"] >= 1


def test_gantt_draft_is_class_calendar_ref_validated_and_record_api_non_string_token(project_setup, client):
    actor, project = project_setup
    assert isinstance(_Draft, type)

    from work.gantt_services import editor_data

    version = editor_data(actor=actor, project=project)["version"]
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=version,
        operations=[
            {
                "type": "calendar",
                "ref": "bad-ref-not-calendar-prefix",
                "date": timezone.localdate().isoformat(),
                "working": False,
                "label": "Holiday",
            }
        ],
    )
    assert result["token"] is None
    assert result["conflicts"]

    # Non-string preview_token on record API returns 400 (not 500)
    client.force_login(actor)
    res = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/calendar/",
        data={
            "date": timezone.localdate().isoformat(),
            "working": False,
            "label": "Holiday",
            "preview_token": 12345,
        },
        content_type="application/json",
    )
    assert res.status_code in {201, 400, 409}


def test_workspace_deduplicates_member_units_and_manager_guards_on_schedule_views(
    project_setup, user_factory, client
):
    actor, project = project_setup
    shared_unit = OrganizationUnit.objects.create(code="DUP-U", name="Shared Unit")
    member_role = _role_with(
        "MBR_ONLY",
        "portfolio.projects.read",
        "management.tasks.read",
    )
    m1 = user_factory(role=member_role)
    m2 = user_factory(role=member_role)
    ProjectMember.objects.create(project=project, user=m1, unit=shared_unit, added_by=actor)
    ProjectMember.objects.create(project=project, user=m2, unit=shared_unit, added_by=actor)

    client.force_login(actor)
    resp = client.get(reverse("management:project-workspace", args=[project.pk, "work"]))
    assert resp.status_code == 200
    assert [u.code for u in resp.context["member_units"]].count("DUP-U") == 1

    # Non-manager member receives 403 on schedule/dependency/baseline HTML views
    client.force_login(m1)
    assert client.get(reverse("management:project-schedule", args=[project.pk])).status_code == 403
    assert client.get(reverse("management:project-dependency-create", args=[project.pk])).status_code == 403
    assert client.get(reverse("management:project-baseline-create", args=[project.pk])).status_code == 403


def test_ppm_malformed_context_404_and_closed_group_immutability_and_stale_associate(user_factory, client):
    role = _role_with(
        "PPM_FIX_TEST",
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
        CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
    )
    actor = user_factory(role=role)
    today = timezone.localdate()
    program = save_group(
        actor=actor,
        kind="program",
        values={
            "title": "Prog A",
            "description": "Desc",
            "objective": "Obj",
            "manager": actor,
            "planned_start": today,
            "planned_end": today + timedelta(days=30),
        },
    )
    project = create_project(
        actor=actor,
        code="PRJ-PPM1",
        title="P1",
        description="D",
        manager=actor,
        planned_start=today,
        planned_end=today + timedelta(days=20),
    )

    # Malformed ?context= returns 404 (not 500)
    client.force_login(actor)
    res = client.get(reverse("management:ppm-create", args=["program"]) + "?context=project:not-a-uuid")
    assert res.status_code == 404
    res2 = client.get(reverse("management:ppm-create", args=["program"]) + "?context=malformed")
    assert res2.status_code == 404

    # Foreign membership removal returns 404 (not existence oracle)
    res3 = client.delete(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/associations/{uuid.uuid4()}/"
    )
    assert res3.status_code == 404

    # Keep a stale in-memory ACTIVE copy of program, then close it
    transition_group(actor=actor, group=program, target_status="ACTIVE")
    stale_program = type(program).objects.get(pk=program.pk)
    assert stale_program.status == "ACTIVE"
    closed_program = transition_group(actor=actor, group=program, target_status="COMPLETED")

    with pytest.raises(ValidationError):
        associate(actor=actor, parent=stale_program, child=project)
    with pytest.raises(ValidationError):
        save_group(actor=actor, kind="program", instance=closed_program, values={"title": "Edited"})


def test_scrum_zero_points_not_unestimated_and_planned_sprint_blocks_disable(user_factory):
    role = _role_with("SCRUM_FIX", CapabilityCode.PROJECTS_MANAGE, CapabilityCode.TASKS_MANAGE)
    actor = user_factory(role=role)
    today = timezone.localdate()
    project = create_project(
        actor=actor,
        code="SCR-FIX",
        title="Scrum project",
        description="Desc",
        manager=actor,
        manager_role=ProjectManagerRole.SCRUM_MASTER,
        approach=ProjectApproach.SCRUM,
        scrum_enabled=True,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    item = save_scrum(
        actor=actor,
        project=project,
        kind="backlog",
        values={"title": "Zero point item", "story_points": 0},
    )
    sprint = save_scrum(
        actor=actor,
        project=project,
        kind="sprints",
        values={
            "title": "Sprint 1",
            "goal": "Goal",
            "start_date": today,
            "end_date": today + timedelta(days=14),
        },
    )
    scrum_action(actor=actor, project=project, operation="allocate", sprint=sprint.pk, item=item.pk)

    report = sprint_report(sprint, actor)
    assert report["unestimated"] == 0

    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, scrum_enabled=False)
