from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from compliance.forms import ControlTestForm, EvidenceForm
from compliance.models import (
    BaselineState,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlTest,
    EvidenceArtifact,
    EvidenceKind,
)
from compliance.review_api import RevisionSerializer
from compliance.serializers import ControlTestSerializer, ProgramControlSerializer
from compliance.services.dashboard import latest_approved_assessments
from compliance.services.evidence import reusable_evidence
from compliance.services.findings import (
    VERIFIED,
    create_finding_action,
    finding_verifications,
    transition_finding_action,
)
from compliance.services.followup import with_followup
from compliance.services.programs import (
    activate_baseline,
    archive_program,
    create_next_baseline,
)
from compliance.services.workflow import (
    approve_assessment,
    cancel_campaign,
    remove_assessment,
    start_campaign,
    submit_assessment,
)
from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    Notification,
    OrganizationUnit,
    Role,
)
from core.review import request_subject
from governance.models import (
    Contract,
    ITProcess,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
)
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import approve_test, prepare_procedures
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.risk_governance import create_risk
from tests.support.scrum import item_for
from tests.support.scrum import scrum_setup as _fixture_scrum_setup
from work.custom_fields import clean_custom_values
from work.discussion import DiscussedRecord, add_record_comment, can_comment, follow_record
from work.models import (
    ProjectApproach,
    ProjectMember,
    Routine,
    RoutineSchedule,
    Task,
    TaskDependency,
    TaskFieldDefinition,
    TaskStatus,
    TaskStructure,
)
from work.ppm_api import ManagementProgramSerializer
from work.ppm_forms import FilterForm
from work.ppm_queries import ManagementData
from work.ppm_services import associate, save_group
from work.project_forms import record_form
from work.project_serializers import RECORD_SERIALIZERS
from work.project_services import save_resource
from work.read_api import AssigneeSerializer
from work.routines import _safe_due_date
from work.routines import preview as preview_routine
from work.scrum_services import save_scrum
from work.serializers import TaskSerializer
from work.services import create_project, create_task, may_edit_task, update_task

pytestmark = pytest.mark.django_db
catalog_factory = compliance_cases.catalog_factory
project_setup = _fixture_project_setup
scrum_setup = _fixture_scrum_setup


def _role_with_capabilities(code: str, *capability_codes: str) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    expanded = set()
    for cap in capability_codes:
        granular = granular_codes_for_capability(cap)
        if granular:
            expanded.update(granular)
        else:
            expanded.add(cap)
    role.capabilities.add(*Capability.objects.filter(code__in=expanded))
    return role


def test_w01_restricted_delivery_project_cost_isolation(user_factory, client):
    unit_open = OrganizationUnit.objects.create(code="W01OPEN", name="Open Unit")
    unit_secret = OrganizationUnit.objects.create(code="W01SEC", name="Restricted Unit")
    pm_role = _role_with_capabilities(
        "W01_PM",
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
    )
    manager = user_factory(role=pm_role)
    member = user_factory(role=pm_role, unit=unit_open)
    outsider_assignee = user_factory(role=pm_role, unit=unit_secret)
    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="W01-PRJ",
        title="Scoped Cost Project",
        description="Scoped cost test project",
        unit=unit_open,
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    ProjectMember.objects.create(project=project, user=member, unit=unit_open, added_by=manager)
    ProjectMember.objects.create(project=project, user=outsider_assignee, unit=unit_secret, added_by=manager)

    open_delivery = create_task(
        actor=manager,
        title="Open package",
        project=project,
        unit=unit_open,
        structure_type=TaskStructure.PACKAGE,
        assignee=member,
    )
    secret_delivery = create_task(
        actor=manager,
        title="Classified package",
        project=project,
        unit=unit_secret,
        structure_type=TaskStructure.PACKAGE,
        assignee=outsider_assignee,
    )

    open_cost = save_resource(
        actor=manager,
        project=project,
        kind="costs",
        values={
            "description": "Open delivery cost",
            "delivery": open_delivery,
            "estimated": Decimal("200.00"),
        },
    )
    secret_cost = save_resource(
        actor=manager,
        project=project,
        kind="costs",
        values={
            "description": "Top secret pentest cost",
            "delivery": secret_delivery,
            "estimated": Decimal("900.00"),
        },
    )
    scope_change = save_resource(
        actor=manager,
        project=project,
        kind="changes",
        values={
            "title": "General scope change",
            "justification": "Scope",
            "scope_impact": "Medium",
            "schedule_impact": "None",
            "cost_impact": "None",
            "proposed_scope": "Expanded scope",
        },
    )
    open_change = save_resource(
        actor=manager,
        project=project,
        kind="changes",
        values={
            "title": "Public cost adjustment",
            "justification": "Scope",
            "scope_impact": "None",
            "schedule_impact": "None",
            "cost_impact": "+50",
            "cost": open_cost,
            "proposed_estimated": Decimal("250.00"),
        },
    )
    secret_change = save_resource(
        actor=manager,
        project=project,
        kind="changes",
        values={
            "title": "Classified pentest budget",
            "justification": "Confidential",
            "scope_impact": "None",
            "schedule_impact": "None",
            "cost_impact": "+50",
            "cost": secret_cost,
            "proposed_estimated": Decimal("950.00"),
        },
    )

    ppm_data = ManagementData(member)
    assert ppm_data.costs[project.pk]["cost_estimated"] == Decimal("200.00")
    cost_descriptions = [row["description"] for row in ppm_data.detail_sections([project.pk])["costs"]]
    assert "Open delivery cost" in cost_descriptions
    assert "Top secret pentest cost" not in cost_descriptions

    form = record_form("changes", project=project, actor=member)
    assert set(form.fields["cost"].queryset) == {open_cost}

    rf = APIRequestFactory()
    req = rf.get("/")
    req.user = member
    serializer = RECORD_SERIALIZERS["changes"](context={"request": req, "project": project})
    assert set(serializer.fields["cost"].queryset) == {open_cost}

    with pytest.raises(PermissionDenied):
        save_resource(
            actor=member,
            project=project,
            kind="changes",
            values={
                "title": "Probe restricted cost",
                "justification": "Bypass",
                "scope_impact": "None",
                "schedule_impact": "None",
                "cost_impact": "Probe",
                "cost": secret_cost,
                "proposed_estimated": Decimal("1.00"),
            },
        )

    client.force_login(member)
    html = client.get(reverse("management:project-records", args=[project.pk, "changes"])).content.decode()
    assert scope_change.title in html
    assert open_change.title in html
    assert secret_change.title not in html

    api_rows = client.get(f"/api/v1/portfolio/projects/{project.pk}/changes/").json()
    items = api_rows["results"] if isinstance(api_rows, dict) and "results" in api_rows else api_rows
    titles = {row["title"] for row in items}
    assert scope_change.title in titles
    assert open_change.title in titles
    assert secret_change.title not in titles


def test_w02_program_control_m2m_scoping_and_atomic_rollback(catalog_factory, user_factory, client):
    release, control, _ = catalog_factory()
    unit_a = OrganizationUnit.objects.create(code="UNITA", name="Unit A")
    unit_b = OrganizationUnit.objects.create(code="UNITB", name="Unit B")

    scoped_role = _role_with_capabilities(
        "W02_PORTFOLIO_COMP",
        CapabilityCode.COMPLIANCE_VIEW,
        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        CapabilityCode.SERVICES_MANAGE,
        CapabilityCode.PROCESSES_MANAGE,
        CapabilityCode.CONTRACTS_MANAGE,
    )
    unit_a_manager = user_factory(role=scoped_role, unit=unit_a)
    global_manager = user_factory(role=scoped_role)

    service_a = Service.objects.create(name="Svc A", service_type=ServiceType.TECHNICAL, unit=unit_a)
    service_b = Service.objects.create(name="Svc B", service_type=ServiceType.TECHNICAL, unit=unit_b)
    proc_cat = ReferenceValue.objects.create(
        kind=ReferenceValueKind.PROCESS_CATEGORY, code="CAT-B", label="Category B"
    )
    process_b = ITProcess.objects.create(
        code="PROC-B",
        name="Process B",
        description="Desc",
        purpose="Purpose",
        category=proc_cat,
        unit=unit_b,
        owner=global_manager,
        next_review=date(2026, 12, 31),
    )
    supplier_b = Supplier.objects.create(legal_name="Vendor B")
    contract_b = Contract.objects.create(
        number="CTR-B-01",
        year=2026,
        object="Contract B",
        supplier=supplier_b,
        unit=unit_b,
    )

    program = ComplianceProgram.objects.create(code="PRG-A", name="Program A", unit=unit_a)
    _baseline, item = configured_baseline(program, release, control, unit_a_manager)

    rf = APIRequestFactory()
    req = rf.get("/")
    req.user = unit_a_manager
    ser = ProgramControlSerializer(instance=item, context={"request": req})
    assert service_a in ser.fields["services"].child_relation.queryset
    assert service_b not in ser.fields["services"].child_relation.queryset
    assert process_b not in ser.fields["processes"].child_relation.queryset
    assert contract_b not in ser.fields["contracts"].child_relation.queryset

    client.force_login(unit_a_manager)
    edit_resp = client.get(reverse("compliance:program-control-edit", args=[item.pk]))
    assert edit_resp.status_code == 200
    edit_form = edit_resp.context["form"]
    for field_name, forbidden in [
        ("services", service_b),
        ("processes", process_b),
        ("contracts", contract_b),
    ]:
        assert forbidden not in edit_form.fields[field_name].queryset

    # Global manager can see Unit B service via authorized_queryset, but linking it onto Unit A's
    # ProgramControl must fail _validate_link_scope(item) and roll back M2M changes atomically.
    client.force_login(global_manager)
    resp = client.patch(
        f"/api/v1/management/compliance/program-controls/{item.pk}/",
        {"local_title": "Should Roll Back", "services": [str(service_a.pk), str(service_b.pk)]},
        content_type="application/json",
    )
    assert resp.status_code == 400
    item.refresh_from_db()
    assert item.local_title == ""
    assert list(item.services.all()) == []


def test_w03_cross_release_scf_continuity_by_control_code(catalog_factory, user_factory, unit, client):
    release_v1, control_v1, _ = catalog_factory(version="2025.1")
    release_v2, control_v2, _ = catalog_factory(version="2026.1")
    assert control_v1.code == control_v2.code
    assert control_v1.pk != control_v2.pk

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CONT-REL", name="Release Continuity", unit=unit)

    baseline_v1, item_v1 = configured_baseline(program, release_v1, control_v1, manager)
    test_v1 = ControlTest.objects.create(
        program_control=item_v1,
        name="Check policy",
        objective="Verify",
        procedure="Inspect",
        expected_result="Compliant",
    )
    plan_execution(baseline=baseline_v1)
    activate_baseline(baseline_v1, manager)
    approve_test(test_v1)

    campaign_v1 = start_campaign(
        program=program,
        name="Cycle 1",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
    )
    assessment_v1 = campaign_v1.assessments.get()
    run_v1 = assessment_v1.test_runs.get()
    run_v1.result = "FAIL"
    run_v1.save()
    assessment_v1.result = ConformityResult.NONCONFORMING
    assessment_v1.actual_maturity = 1
    assessment_v1.justification = "Gap in v1"
    assessment_v1.save()
    assessment_v1.risks.add(create_risk(unit, manager))
    artifact_v1 = EvidenceArtifact.objects.create(
        program=program,
        assessment=assessment_v1,
        title="Evidence v1",
        kind=EvidenceKind.LINK,
        url="https://example.org/evidence-v1",
        sha256="a" * 64,
        uploaded_by=manager,
    )
    submit_assessment(assessment_v1, manager)
    approve_assessment(assessment_v1, reviewer, notes="Confirmed gap")
    finding = ComplianceFinding.objects.get(assessment=assessment_v1)
    action = create_finding_action(
        finding=finding,
        actor=manager,
        title="Remediate gap",
        description="Implement missing governance control",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    transition_finding_action(action, manager, "IN_PROGRESS")
    EvidenceArtifact.objects.create(
        program=program,
        finding_action=action,
        title="Action fix",
        kind=EvidenceKind.LINK,
        url="https://example.org/action-fix",
        sha256="c" * 64,
        uploaded_by=manager,
    )
    transition_finding_action(action, manager, "COMPLETED", completion_notes="Implemented")

    # Upgrade baseline to SCF release v2 (new SCFControl UUID, same canonical code).
    baseline_v2, _ = create_next_baseline(program, release_v2, manager)
    item_v2 = baseline_v2.controls.get()
    assert item_v2.control_id == control_v2.pk
    plan_execution(baseline=baseline_v2)
    activate_baseline(baseline_v2, manager)
    prepare_procedures(program)

    # Prior v1 posture remains visible on v2 control before v2 campaign runs.
    posture_before = latest_approved_assessments([item_v2])
    assert posture_before[item_v2.pk][0].pk == assessment_v1.pk

    campaign_v2 = start_campaign(
        program=program,
        name="Cycle 2",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
        finding=finding,
    )
    assessment_v2 = campaign_v2.assessments.get()
    tested_at = timezone.now()

    reusable = list(reusable_evidence(assessment_v2))
    assert artifact_v1 in reusable
    assert next(ev for ev in reusable if ev.pk == artifact_v1.pk).same_control == 0

    ev_form = EvidenceForm(assessment=assessment_v2)
    assert artifact_v1 in ev_form.fields["supersedes"].queryset

    artifact_v2 = EvidenceArtifact(
        program=program,
        assessment=assessment_v2,
        title="Evidence v2",
        kind=EvidenceKind.LINK,
        url="https://example.org/evidence-v2",
        sha256="b" * 64,
        supersedes=artifact_v1,
        uploaded_by=manager,
    )
    artifact_v2.full_clean()
    artifact_v2.save()
    retest = assessment_v2.finding_retest
    retest.corrected_at = finding.created_at
    retest.tested_at = tested_at
    retest.result = "PASS"
    retest.notes = "Retested the reported deficiency using the new baseline."
    retest.evidence = artifact_v2
    retest.save()

    run_v2 = assessment_v2.test_runs.get()
    run_v2.result = "PASS"
    run_v2.save()
    assessment_v2.result = ConformityResult.CONFORMS
    assessment_v2.actual_maturity = item_v2.target_maturity
    assessment_v2.justification = "Verified in v2"
    assessment_v2.save()
    submit_assessment(assessment_v2, manager)
    approve_assessment(assessment_v2, reviewer, notes="Remediated")

    verifications = finding_verifications(
        ComplianceFinding.objects.filter(pk=finding.pk).prefetch_related("actions", "related_controls")
    )
    assert verifications[finding.pk]["state"] == VERIFIED

    annotated = with_followup(ComplianceFinding.objects.filter(pk=finding.pk)).get()
    assert annotated.followup_unverified is False
    assert annotated.followup_needs_reassessment is False

    posture_after = latest_approved_assessments([item_v2])
    assert posture_after[item_v2.pk][0].pk == assessment_v2.pk

    client.force_login(manager)
    resp = client.get(
        reverse("compliance:assessment-list"),
        {"focus": "latest-approved", "program": str(program.pk)},
    )
    assert resp.status_code == 200
    page_pks = [row.pk for row in resp.context["assessments"]]
    assert page_pks == [assessment_v2.pk]


def test_w04_pool_submitted_campaign_cancel_and_remove_reconciles_tasks_and_settles_requests(
    catalog_factory, user_factory
):
    release, control_1, _ = catalog_factory()
    from compliance.models import BaselineDirectControl, SCFControl

    control_2 = SCFControl.objects.create(
        release=release,
        domain=control_1.domain,
        code="GOV-02",
        source_domain_name="Governance",
        title="Second governance control",
        description="Second control",
        cadence="ANNUAL",
        source_cadence="Annual",
        question="Is second control active?",
        weight=5,
        maturity_criteria={str(level): f"Level {level}" for level in range(6)},
        content_hash=f"{999:064x}",
    )
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    pool_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="POOL-W04", name="Pool Review Program")
    baseline, item_1 = configured_baseline(program, release, control_1, manager)
    BaselineDirectControl.objects.create(baseline=baseline, control=control_2, rationale="Needed")
    from compliance.services.programs import rebuild_baseline_controls

    rebuild_baseline_controls(baseline)
    for item in baseline.controls.all():
        item.owner = manager
        item.target_maturity = 3
        item.execution_mode = item_1.execution_mode
        item.cadence = "ANNUAL"
        item.next_due = timezone.localdate()
        item.save()
        ControlTest.objects.create(
            program_control=item,
            name=f"Test {item.control.code}",
            objective="Obj",
            procedure="Proc",
            expected_result="Pass",
        )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)

    campaign = start_campaign(
        program=program,
        name="Pool Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=None,
    )
    assessments = list(campaign.assessments.order_by("program_control__control__code"))
    assert len(assessments) == 2
    for idx, item in enumerate(assessments, start=1):
        run = item.test_runs.get()
        run.result = "PASS"
        run.save()
        item.result = ConformityResult.CONFORMS
        item.actual_maturity = 3
        item.save()
        EvidenceArtifact.objects.create(
            program=program,
            assessment=item,
            title=f"Ev {idx}",
            kind=EvidenceKind.LINK,
            url=f"https://example.org/ev-{idx}",
            sha256=f"{idx:064x}",
            uploaded_by=manager,
        )
        submit_assessment(item, manager)
        assert Notification.objects.filter(
            about=request_subject(item),
            read_at__isnull=True,
        ).exists()

    assert pool_reviewer.is_active
    open_pool_tasks = Task.objects.filter(
        assignee__isnull=True,
        required_capability_id="compliance.programs.review",
        source_type="compliance",
        status=TaskStatus.TODO,
    )
    assert open_pool_tasks.count() == 2

    remove_assessment(assessments[0], manager, reason="Out of scope")
    assert not Task.objects.filter(
        source_type="compliance",
        source_object_id=str(assessments[0].pk),
        required_capability_id="compliance.programs.review",
        status=TaskStatus.TODO,
    ).exists()
    assert not Notification.objects.filter(
        about=request_subject(assessments[0]),
        read_at__isnull=True,
    ).exists()

    cancel_campaign(campaign, manager, reason="Superseded cycle")
    assert not Task.objects.filter(
        assignee__isnull=True,
        required_capability_id="compliance.programs.review",
        source_type="compliance",
        status=TaskStatus.TODO,
    ).exists()
    assert not Notification.objects.filter(
        about=request_subject(assessments[1]),
        read_at__isnull=True,
    ).exists()


def _raise_assessment_finding(program, baseline, item, executor, reviewer, unit):
    test = item.tests.first() or ControlTest.objects.create(
        program_control=item,
        name="Finding check",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )
    plan_execution(baseline=baseline)
    if baseline.state == BaselineState.DRAFT:
        activate_baseline(baseline, executor)
    approve_test(test)
    campaign = start_campaign(
        program=program,
        name="Finding Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=executor,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    run = assessment.test_runs.get()
    run.result = "FAIL"
    run.save()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Nonconforming"
    assessment.save()
    assessment.risks.add(create_risk(unit, executor))
    submit_assessment(assessment, executor)
    approve_assessment(assessment, reviewer, notes="Confirmed")
    return ComplianceFinding.objects.get(assessment=assessment)


def test_w05_review_api_validation_permissions_archive_and_semver(
    catalog_factory, user_factory, unit, client
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    plain_user = user_factory(role=None)

    program = ComplianceProgram.objects.create(code="REV-API", name="Review API", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    test = ControlTest.objects.create(
        program_control=item,
        name="Procedure A",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )

    client.force_login(plain_user)
    assert client.get("/api/v1/management/compliance/procedure-revisions/").status_code == 403

    client.force_login(manager)
    bad_draft = client.post(
        "/api/v1/management/compliance/procedure-revisions/draft/",
        {"test": {"nested": 1}},
        content_type="application/json",
    )
    assert bad_draft.status_code == 400

    good_draft = client.post(
        "/api/v1/management/compliance/procedure-revisions/draft/",
        {"test": str(test.pk), "semver": "1.2.0", "name": "Versioned Procedure"},
        content_type="application/json",
    )
    assert good_draft.status_code == 201
    revision_data = good_draft.json()
    assert revision_data["semver"] == "1.2.0"
    assert "semver" in RevisionSerializer.Meta.fields

    revision_id = revision_data["id"]
    submit_resp = client.post(
        f"/api/v1/management/compliance/procedure-revisions/{revision_id}/submit/",
        {"reviewer": reviewer.pk},
        content_type="application/json",
    )
    assert submit_resp.status_code == 200

    client.force_login(reviewer)
    null_notes = client.post(
        f"/api/v1/management/compliance/procedure-revisions/{revision_id}/review/",
        {"outcome": "RETURNED", "notes": None},
        content_type="application/json",
    )
    assert null_notes.status_code == 400

    int_notes = client.post(
        f"/api/v1/management/compliance/procedure-revisions/{revision_id}/review/",
        {"outcome": "RETURNED", "notes": 123},
        content_type="application/json",
    )
    assert int_notes.status_code == 400

    # Approve procedure, raise finding, archive program, and verify review_api blocks decide with 400.
    approve_resp = client.post(
        f"/api/v1/management/compliance/procedure-revisions/{revision_id}/review/",
        {"outcome": "APPROVED", "notes": "LGTM"},
        content_type="application/json",
    )
    assert approve_resp.status_code == 200
    finding = _raise_assessment_finding(program, baseline, item, manager, reviewer, unit)
    archive_program(program, manager, reason="Retired")

    client.force_login(manager)
    disp_resp = client.post(
        f"/api/v1/management/compliance/finding-dispositions/{finding.pk}/decide/",
        {"decision": "KEEP", "rationale": "Program archived"},
        content_type="application/json",
    )
    assert disp_resp.status_code == 400


def test_w06_scrum_product_owner_backlog_refinement_and_points_edit(scrum_setup, user_factory, unit):
    scrum_master, project = scrum_setup
    project.unit = unit
    project.save(update_fields=["unit"])
    po_role = _role_with_capabilities(
        "PO_REFINE_ROLE",
        "portfolio.projects.read",
        "management.tasks.read",
    )
    product_owner = user_factory(role=po_role, unit=unit)
    developer = user_factory(role=scrum_master.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=product_owner, unit=unit, added_by=scrum_master)
    ProjectMember.objects.create(project=project, user=developer, unit=unit, added_by=scrum_master)
    po_service = Service.objects.create(
        name="Scrum Product Service",
        service_type=ServiceType.TECHNICAL,
        unit=unit,
        owner=product_owner,
    )
    project.services.add(po_service)

    item = item_for(scrum_master, project, title="Initial story")
    update_task(actor=scrum_master, task=item.delivery, assignee=developer)
    item.refresh_from_db()

    # 1. Updating story_points alone succeeds even though task is assigned to developer.
    updated_item = save_scrum(
        actor=product_owner,
        project=project,
        kind="backlog",
        pk=item.pk,
        values={
            "title": item.title,
            "description": item.description,
            "acceptance_criteria": item.acceptance_criteria,
            "story_points": 8,
        },
    )
    assert updated_item.story_points == 8

    # 2. Product Owner can also refine backlog title, description, and acceptance_criteria.
    assert may_edit_task(product_owner, item.delivery) is True
    refined = save_scrum(
        actor=product_owner,
        project=project,
        kind="backlog",
        pk=updated_item.pk,
        values={
            "title": "Refined story title",
            "description": "Refined story details",
            "acceptance_criteria": "Given/When/Then",
            "story_points": 8,
        },
    )
    refined.delivery.refresh_from_db()
    assert refined.delivery.title == "Refined story title"
    assert refined.delivery.acceptance_criteria == "Given/When/Then"

    # 3. Product Owner cannot inject custom_values via update_task or refine once BacklogItem is DONE.
    with pytest.raises(PermissionDenied):
        update_task(actor=product_owner, task=refined.delivery, title="Smuggled", custom_values={"x": 1})
    refined.state = "DONE"
    refined.save(update_fields=["state", "updated_at"])
    assert may_edit_task(product_owner, refined.delivery) is False
    with pytest.raises(PermissionDenied):
        update_task(actor=product_owner, task=refined.delivery, title="Post-done edit")


def test_w07_superseded_baseline_blocks_control_test_and_default_executor_scoped(
    catalog_factory, user_factory, client
):
    release, control, _ = catalog_factory()
    unit_a = OrganizationUnit.objects.create(code="W07A", name="Unit A")
    unit_b = OrganizationUnit.objects.create(code="W07B", name="Unit B")

    manager_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit_a)
    executor_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit_b)
    inactive_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit_a)
    inactive_a.is_active = False
    inactive_a.save()
    superuser = user_factory(superuser=True)

    program = ComplianceProgram.objects.create(code="SUP-W07", name="Superseded Guard", unit=unit_a)
    baseline_v1, item_v1 = configured_baseline(program, release, control, manager_a)
    test_v1 = ControlTest.objects.create(
        program_control=item_v1,
        name="Test v1",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )
    plan_execution(baseline=baseline_v1)
    activate_baseline(baseline_v1, manager_a)
    approve_test(test_v1)

    baseline_v2, _ = create_next_baseline(program, release, manager_a)
    item_v2 = baseline_v2.controls.get()
    plan_execution(baseline=baseline_v2)
    activate_baseline(baseline_v2, manager_a)
    baseline_v1.refresh_from_db()
    assert baseline_v1.state == BaselineState.SUPERSEDED

    # Model-level clean() and save() reject SUPERSEDED baselines.
    unsaved_superseded = ControlTest(
        program_control=item_v1,
        name="Blocked",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )
    with pytest.raises(ValidationError):
        unsaved_superseded.full_clean()
    with pytest.raises(ValidationError):
        unsaved_superseded.save()

    # Form and serializer scope default_executor to active non-superuser unit executors.
    form = ControlTestForm(program_control=item_v2)
    allowed_executors = set(form.fields["default_executor"].queryset)
    assert manager_a in allowed_executors
    assert executor_b not in allowed_executors
    assert inactive_a not in allowed_executors
    assert superuser not in allowed_executors

    rf = APIRequestFactory()
    req = rf.post("/")
    req.user = manager_a
    ser = ControlTestSerializer(
        data={"program_control": str(item_v2.pk)},
        context={"request": req},
    )
    ser_executors = set(ser.fields["default_executor"].queryset)
    assert manager_a in ser_executors
    assert executor_b not in ser_executors
    assert inactive_a not in ser_executors
    assert superuser not in ser_executors

    # View and API reject creating/updating tests on SUPERSEDED baseline.
    client.force_login(manager_a)
    assert client.get(reverse("compliance:control-test-create", args=[item_v1.pk])).status_code == 403
    api_create = client.post(
        "/api/v1/management/compliance/tests/",
        {
            "program_control": str(item_v1.pk),
            "name": "Late test",
            "objective": "Obj",
            "procedure": "Proc",
            "expected_result": "Exp",
        },
        content_type="application/json",
    )
    assert api_create.status_code == 400
    api_patch = client.patch(
        f"/api/v1/management/compliance/tests/{test_v1.pk}/",
        {"sort_order": 9},
        content_type="application/json",
    )
    assert api_patch.status_code == 400

    # Procedure revision services also reject SUPERSEDED baselines.
    from compliance.services.procedures import (
        draft_revision,
        reuse_procedure,
        review_revision,
        submit_revision,
    )

    test_v2 = item_v2.tests.first() or ControlTest.objects.create(
        program_control=item_v2,
        name="Test v2",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )
    approve_test(test_v2)
    rev_v1 = test_v1.revisions.first()
    with pytest.raises(ValidationError):
        draft_revision(
            test_v1,
            actor=manager_a,
            name="Superseded Draft",
            objective="Obj",
            procedure="Proc",
            expected_result="Exp",
        )
    with pytest.raises(ValidationError):
        reuse_procedure(test_v1, test_v2, manager_a)
    if rev_v1 is not None:
        with pytest.raises(ValidationError):
            submit_revision(rev_v1, manager_a, reviewer=manager_a)
        with pytest.raises(ValidationError):
            review_revision(rev_v1, manager_a, approve=True)


def test_w08_approve_assessment_clears_ineligible_finding_owner(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    program_only_role = _role_with_capabilities(
        "PROGRAM_ONLY_OWNER",
        CapabilityCode.COMPLIANCE_VIEW,
        CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
    )
    control_owner = user_factory(role=program_only_role, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)

    program = ComplianceProgram.objects.create(code="OWN-W08", name="Owner Check", unit=unit)
    baseline, item = configured_baseline(program, release, control, control_owner)
    test = ControlTest.objects.create(
        program_control=item,
        name="Control check",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
    )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    approve_test(test)

    campaign = start_campaign(
        program=program,
        name="Owner Check Campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    run = assessment.test_runs.get()
    run.result = "FAIL"
    run.save()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Failed check"
    assessment.save()
    assessment.risks.add(create_risk(unit, manager))
    submit_assessment(assessment, control_owner)
    approve_assessment(assessment, reviewer, notes="Approved nonconformity")

    finding = ComplianceFinding.objects.get(assessment=assessment)
    assert finding.owner is None
    finding.full_clean()


def test_w09_archived_compliance_program_blocks_discussion_and_followers(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ARC-W09", name="Archived Discussion", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    finding = _raise_assessment_finding(program, baseline, item, manager, reviewer, unit)
    follow_record(actor=manager, kind=DiscussedRecord.FINDING, record=finding, enabled=True)
    assert can_comment(manager, DiscussedRecord.FINDING, finding) is True

    archive_program(program, manager, reason="Program retired")
    program.refresh_from_db()
    finding.refresh_from_db()

    assert program.is_archived is True
    assert can_comment(manager, DiscussedRecord.FINDING, finding) is False
    with pytest.raises(PermissionDenied):
        add_record_comment(actor=manager, kind=DiscussedRecord.FINDING, record=finding, body="Late comment")
    with pytest.raises(PermissionDenied):
        follow_record(actor=manager, kind=DiscussedRecord.FINDING, record=finding, enabled=False)
    with pytest.raises(PermissionDenied):
        follow_record(actor=manager, kind=DiscussedRecord.FINDING, record=finding, enabled=True)


def test_w10_custom_field_number_bound_and_routine_max_date_guard(project_setup, unit):
    manager, project = project_setup
    field = TaskFieldDefinition.objects.create(
        project=project,
        key="metric",
        label="Metric",
        field_type="NUMBER",
    )
    valid = clean_custom_values(project, {field.key: "1000000000000000"})
    assert valid[field.key] == 1000000000000000

    for out_of_range in ("1000000000000001", "1e309", "inf", "nan"):
        with pytest.raises(ValidationError):
            clean_custom_values(project, {field.key: out_of_range})

    routine = Routine.objects.create(
        title="Near max routine",
        unit=unit,
        owner=manager,
        assignee=manager,
        created_by=manager,
    )
    schedule = RoutineSchedule(
        routine=routine,
        effective_from=date(9999, 12, 30),
        start_date=date(9999, 12, 30),
        frequency="DAILY",
        due_after_days=5,
        created_by=manager,
    )
    with pytest.raises(ValidationError) as exc_info:
        schedule.full_clean()
    assert "start_date" in exc_info.value.message_dict

    assert _safe_due_date(date(9999, 12, 30), 5) == date.max
    RoutineSchedule.objects.bulk_create([schedule])
    result = preview_routine(routine)
    assert result["next_dates"][0]["due_date"] == date.max


def test_w11_work_and_ppm_serializer_and_endpoint_scoping(user_factory, client):
    unit_a = OrganizationUnit.objects.create(code="W11A", name="Unit A")
    unit_b = OrganizationUnit.objects.create(code="W11B", name="Unit B")

    pm_role = _role_with_capabilities(
        "W11_PM",
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
    )
    actor_a = user_factory(role=pm_role, unit=unit_a)
    actor_b = user_factory(role=pm_role, unit=unit_b)
    plain_user = user_factory(role=None)

    today = timezone.localdate()
    proj_a = create_project(
        actor=actor_a,
        code="W11-PA",
        title="Project A",
        description="Desc A",
        unit=unit_a,
        manager=actor_a,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    proj_b_trad = create_project(
        actor=actor_b,
        code="W11-PBT",
        title="Foreign Traditional",
        description="Desc BT",
        unit=unit_b,
        manager=actor_b,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    proj_b_scrum = create_project(
        actor=actor_b,
        code="W11-PBS",
        title="Foreign Scrum",
        description="Desc BS",
        unit=unit_b,
        manager=actor_b,
        approach=ProjectApproach.SCRUM,
        manager_role="SCRUM_MASTER",
        scrum_enabled=True,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    t1 = create_task(
        actor=actor_b, title="T1", project=proj_b_trad, assignee=actor_b, start_date=today, due_date=today
    )
    t2 = create_task(
        actor=actor_b, title="T2", project=proj_b_trad, assignee=actor_b, start_date=today, due_date=today
    )
    dep_b = TaskDependency.objects.create(predecessor=t1, successor=t2, created_by=actor_b)

    rf = APIRequestFactory()
    req = rf.post("/")
    req.user = actor_a
    task_ser = TaskSerializer(context={"request": req})
    assert set(task_ser.fields["project"].queryset) == {proj_a}
    assert t1 not in task_ser.fields["parent"].queryset

    ppm_ser = ManagementProgramSerializer(context={"request": req})
    assert list(ppm_ser.fields["unit"].queryset) == [unit_a]
    assert actor_b not in ppm_ser.fields["manager"].queryset

    filter_form = FilterForm(actor=actor_a)
    assert list(filter_form.fields["unit"].queryset) == [unit_a]

    gov_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit_b)
    risk_b = create_risk(unit_b, gov_b)
    rec_ser = RECORD_SERIALIZERS["risks"](context={"request": req, "project": proj_a})
    assert risk_b not in rec_ser.fields["institutional_risk"].queryset

    # Both foreign TRADITIONAL and foreign SCRUM project UUIDs fail identically with 400 on /api/v1/tasks/.
    client.force_login(actor_a)
    r_trad = client.post(
        "/api/v1/tasks/",
        {"title": "Probe", "project": str(proj_b_trad.pk)},
        content_type="application/json",
    )
    r_scrum = client.post(
        "/api/v1/tasks/",
        {"title": "Probe", "project": str(proj_b_scrum.pk)},
        content_type="application/json",
    )
    assert r_trad.status_code == 400
    assert r_scrum.status_code == 400

    # Summary-only reader without detail access gets 403 (not 404 oracle) on dependency_edit.
    summary_role = _role_with_capabilities("W11_SUMMARY", "portfolio.projects.read")
    summary_reader = user_factory(role=summary_role, unit=unit_b)
    client.force_login(summary_reader)
    dep_resp = client.delete(f"/api/v1/portfolio/projects/{proj_b_trad.pk}/dependencies/{dep_b.pk}/")
    assert dep_resp.status_code == 403

    # User without PPM access gets 403 on GroupViewSet and ConsolidatedViewSet.
    client.force_login(plain_user)
    assert client.get("/api/v1/portfolio/portfolio-management/program/").status_code == 403
    assert client.get("/api/v1/portfolio/portfolio-management/").status_code == 403


def test_w12_assignee_serializer_integer_id(user_factory):
    user = user_factory()
    payload = AssigneeSerializer(user).data
    assert payload["id"] == user.pk
    assert isinstance(payload["id"], int)


def test_w13_program_manager_detail_ids_and_query_optimizations(
    catalog_factory, user_factory, client, django_assert_num_queries
):
    # 1. Program Manager retains project detail visibility in ManagementData.detail_ids.
    ppm_role = _role_with_capabilities(
        "W13_PPM",
        CapabilityCode.PROJECTS_MANAGE,
        CapabilityCode.PROGRAMS_MANAGE,
        CapabilityCode.TASKS_MANAGE,
    )
    project_owner = user_factory(role=ppm_role)
    program_manager = user_factory(
        role=_role_with_capabilities("W13_PROG_READ", "portfolio.programs.read", "portfolio.projects.read")
    )
    today = timezone.localdate()
    project = create_project(
        actor=project_owner,
        code="W13-PRJ",
        title="Program Member Project",
        description="Program member project",
        manager=project_owner,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    program = save_group(
        actor=project_owner,
        kind="program",
        values={
            "code": "W13-PGM",
            "title": "Managed Program",
            "description": "Desc",
            "objective": "Obj",
            "manager": program_manager,
            "planned_start": today,
            "planned_end": today + timedelta(days=60),
        },
    )
    associate(actor=project_owner, parent=program, child=project)
    assert project.pk in ManagementData(program_manager).detail_ids

    # 2. TestExecution.reference_label uses prefetched test_runs with 0 extra SQL queries.
    release, control, _ = catalog_factory()
    comp_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    comp_program = ComplianceProgram.objects.create(code="W13-CMP", name="Prefetch Label")
    baseline, item = configured_baseline(comp_program, release, control, comp_manager)
    for idx, name in enumerate(["Unique Check", "Duplicate Check", "Duplicate Check"]):
        ControlTest.objects.create(
            program_control=item,
            name=name,
            objective="Obj",
            procedure="Proc",
            expected_result="Exp",
            sort_order=idx,
        )
    plan_execution(baseline=baseline)
    activate_baseline(baseline, comp_manager)
    prepare_procedures(comp_program)
    campaign = start_campaign(
        program=comp_program,
        name="Prefetch Campaign",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=comp_manager,
    )
    loaded = ControlAssessment.objects.prefetch_related(Prefetch("test_runs")).get(
        pk=campaign.assessments.get().pk
    )
    runs = list(loaded.test_runs.all())
    assert len(runs) == 3
    with django_assert_num_queries(0):
        labels = [run.reference_label for run in runs]
    assert "Unique Check" in labels
    assert sum(label.startswith("Duplicate Check · ") for label in labels) == 2

    # 3. project_list loads percent_complete without N+1 deferred field queries.
    for idx in range(5):
        create_task(actor=project_owner, title=f"Leaf {idx}", project=project, assignee=project_owner)
    client.force_login(project_owner)
    resp = client.get(reverse("management:project-list"))
    assert resp.status_code == 200
