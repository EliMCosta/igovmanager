from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ExternalAuditDiligence,
    ExternalAuditEngagement,
    ExternalAuditReport,
    FindingAction,
    SCFEvidenceRequest,
)
from core.access_control import TASK_PARTICIPATION, granular_codes_for_capability
from core.models import AccessRole, AuditEvent, BackgroundJob, Role, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ConfigurationItem,
    ContinuityPlan,
    GovernanceBody,
    GuidingDocument,
    PlanningCycle,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.service_management_models import ChangePolicy
from governance.services.guiding_documents import submit_revision
from governance.services.oversight import (
    assess_change,
    submit_continuity_plan,
    submit_supplier_evaluation,
)
from tests.support import compliance as compliance_cases
from tests.support.compliance_assessment_tests import assessment_setup as assessment_setup
from tests.support.governance_oversight import join_change_board, reference
from tests.support.grc_governance import _catalog, _draft_revision
from tests.support.work import grant_work_management
from work.models import Project, Task, TaskPoolPolicy, TaskStatus
from work.services import assign_task

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _change(unit, owner, reviewer):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-REASSIGN",
        title="Update load balancer",
        description="Change recorded in GLPI.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(
        ConfigurationItem.objects.create(name="LB", description="LB", unit=unit).topology_node
    )
    join_change_board(unit, reviewer)
    return assess_change(change, owner, reviewer), "decision_reviewer"


def _continuity_plan(unit, owner, reviewer):
    service = Service.objects.create(
        name="Continuous service", service_type=ServiceType.TECHNICAL, description="Service", unit=unit
    )
    plan = ContinuityPlan.objects.create(
        code="PC-REASSIGN",
        title="Continuity plan",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical outage.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    return submit_continuity_plan(plan, owner, reviewer), "reviewer"


def _supplier_evaluation(unit, owner, reviewer):
    today = timezone.localdate()
    evaluation = SupplierEvaluation.objects.create(
        supplier=Supplier.objects.create(legal_name="Evaluated supplier"),
        unit=unit,
        period_start=today - timedelta(days=30),
        period_end=today,
        evaluator=owner,
        quality_score=4,
        timeliness_score=3,
        support_score=4,
        compliance_score=3,
        findings="Occasional delays.",
    )
    return submit_supplier_evaluation(evaluation, owner, reviewer), "reviewer"


def _guiding_document_revision(unit, owner, reviewer):
    release, control = _catalog(owner, "77")
    document = GuidingDocument.objects.create(code="POL-REASSIGN", kind="POLICY", unit=unit, owner=owner)
    revision = _draft_revision(document, release, control, owner)
    return submit_revision(revision, owner, reviewer), "reviewer"


def _audit(unit, owner):
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(code="REASSIGN", name="Reassignment program", unit=unit)
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-REASSIGN",
        title="External audit",
        audit_firm="External Auditors",
        scope="Program controls.",
        starts_on=today - timedelta(days=10),
        status="REPORT_RECEIVED",
        registered_by=owner,
    )
    return today, engagement


def _diligence(unit, owner, reviewer):
    today, engagement = _audit(unit, owner)
    diligence = ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-REASSIGN",
        title="Diligence",
        request_text="Submit evidence.",
        received_on=today - timedelta(days=5),
        response_due_date=today + timedelta(days=5),
        owner=owner,
    )
    return diligence, "owner"


def _finding_action(unit, owner, reviewer):
    today, engagement = _audit(unit, owner)
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=engagement.program,
        reference="REL-REASSIGN",
        title="Audit report",
        issuer=engagement.audit_firm,
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today + timedelta(days=5),
        file="compliance/external-audit-reports/reassign.pdf",
        original_name="reassign.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=owner,
    )
    finding = ComplianceFinding.objects.create(
        program=engagement.program,
        external_report=report,
        reference="AE-REASSIGN",
        title="Finding",
        description="Failure pointed out by the audit.",
        owner=owner,
        response_due_date=today + timedelta(days=5),
        remediation_due_date=today + timedelta(days=20),
    )
    action = FindingAction.objects.create(
        finding=finding,
        title="Remediation",
        description="Fix the control.",
        owner=owner,
        due_date=today + timedelta(days=10),
    )
    return action, "owner"


def _assessment_executor(unit, owner, reviewer, *, request):
    assessment, _manager, _reviewer = request.getfixturevalue("assessment_setup")
    return assessment, "executor"


@pytest.mark.parametrize(
    "build",
    [
        _change,
        _continuity_plan,
        _supplier_evaluation,
        _guiding_document_revision,
        _diligence,
        _finding_action,
        _assessment_executor,
    ],
    ids=lambda build: build.__name__.strip("_"),
)
def test_task_reassignment_delegates_to_the_source_service(request, build, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=replacement, role_id=Role.COMPLIANCE_MANAGER)
    # A normal change's decision moves only between members of the change advisory board.
    join_change_board(unit, replacement)
    # Sees the source and takes part in tasks, but lacks the source's review/ownership rights.
    invalid = user_factory(role=Role.VIEWER)
    participant = AccessRole.objects.create(code="TEST_TASK_PARTICIPANT", name="Participant")
    participant.capabilities.set(granular_codes_for_capability(TASK_PARTICIPATION))
    RoleAssignment.objects.create(user=invalid, role=participant)
    admin = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=admin, role_id=Role.COMPLIANCE_MANAGER)
    grant_work_management(admin)
    outsider = user_factory(role=Role.VIEWER)
    grant_work_management(outsider)
    extra = {"request": request} if build is _assessment_executor else {}
    source, field = build(unit, owner, reviewer, **extra)
    current = getattr(source, field)
    task = Task.objects.get(source_object_id=str(source.pk), source_snapshot__assignment_field=field)
    assert task.assignee == current

    for actor, assignee in ((outsider, replacement), (admin, invalid)):
        with pytest.raises(ValidationError), transaction.atomic():
            assign_task(actor=actor, task=task, assignee=assignee)
        source.refresh_from_db()
        assert getattr(source, field) == current

    assign_task(actor=admin, task=task, assignee=replacement, reason="Vacation")
    source.refresh_from_db()
    task.refresh_from_db()
    assert getattr(source, field) == replacement
    assert task.assignee == replacement
    assert AuditEvent.objects.filter(
        action="WORKFLOW_REASSIGN", object_id=str(source.pk), metadata__to=replacement.pk
    ).exists()


def test_governance_body_members_must_act_in_body_scope(unit, other_unit, user_factory):
    body = GovernanceBody.objects.create(code="CGOV-SCOPE", name="Local committee", unit=unit)
    foreign = user_factory(role=Role.VIEWER, unit=other_unit)
    inactive = user_factory(role=Role.VIEWER, unit=unit)
    inactive.is_active = False
    inactive.save()
    for user in (foreign, inactive):
        with pytest.raises(ValidationError), transaction.atomic():
            body.members.add(user)
    local, global_member = user_factory(role=Role.VIEWER, unit=unit), user_factory(role=Role.VIEWER)
    body.members.add(local, global_member)
    assert set(body.members.all()) == {local, global_member}


def test_need_links_lock_after_submission(planning_case):
    need = planning_case[4]
    item = ConfigurationItem.objects.create(name="Need item", description="Item", unit=need.unit)
    assert need.state != "DRAFT"
    with pytest.raises(ValidationError), transaction.atomic():
        need.configuration_items.add(item)
    type(need).objects.filter(pk=need.pk).update(state="RETURNED")
    need.configuration_items.add(item)
    with pytest.raises(ValidationError), transaction.atomic():
        item.planningneeds.remove(need)
    assert list(need.configuration_items.all()) == [item]


def test_cycle_scope_locks_once_plans_exist(planning_case, other_unit):
    cycle = planning_case[2]
    assert cycle.plans.exists()
    with pytest.raises(ValidationError), transaction.atomic():
        cycle.covered_units.add(other_unit)
    fresh = PlanningCycle.objects.create(
        code="PLAN-FRESH",
        title="Cycle without plans",
        mode=cycle.mode,
        scope="SELECTED_UNITS",
        template=cycle.template,
        owner=cycle.owner,
        preparation_body=cycle.preparation_body,
        inventory_body=cycle.inventory_body,
        final_body=cycle.final_body,
        appraisal_body=cycle.appraisal_body,
        external_decisions=False,
        created_by=cycle.owner,
    )
    fresh.covered_units.add(other_unit)
    with pytest.raises(ValidationError), transaction.atomic():
        other_unit.planning_cycles.remove(fresh)
    assert list(fresh.covered_units.all()) == [other_unit]


def test_change_policy_targets_share_the_policy_unit(unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    policy = ChangePolicy.objects.create(
        title="Routine",
        unit=unit,
        owner=owner,
        code="ROUTINE",
        revision=1,
        valid_from=timezone.now() - timedelta(days=1),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=1,
        preconditions="Backup",
        test_plan="Health check",
        rollback_plan="Restore",
        review_due=timezone.localdate() + timedelta(days=20),
    )
    local = ConfigurationItem.objects.create(name="Local", description="Item", unit=unit).topology_node
    foreign = ConfigurationItem.objects.create(
        name="External", description="Item", unit=other_unit
    ).topology_node
    with pytest.raises(ValidationError), transaction.atomic():
        policy.allowed_nodes.add(foreign)
    with pytest.raises(ValidationError), transaction.atomic():
        foreign.changepolicy_set.add(policy)
    policy.allowed_nodes.add(local)
    assert list(policy.allowed_nodes.all()) == [local]


def test_change_operational_update_is_queued_once_per_state(unit, user_factory, settings):
    from integrations.models import GLPIConnection
    from integrations.operational_models import OperationalUpdate
    from integrations.operations import import_record

    settings.RELEASE_CALLBACK_BASE_URL = "https://govtic.example"
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    connection = GLPIConnection.objects.create(
        name="Writeback",
        direction="BIDIRECTIONAL",
        base_url="https://glpi.example",
        version="10",
        app_token="a",
        user_token="u",
        operational_unit=unit,
        operational_owner=user_factory(role=Role.SERVICE_ARCHITECT, unit=unit),
    )
    record = import_record(connection, "Problem", {"id": 5, "name": "Problem", "status": 2})
    change, _ = _change(unit, owner, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    jobs = BackgroundJob.objects.filter(job_type="glpi.governance_update")
    assert not OperationalUpdate.objects.exists()

    record.change = change
    record.save()
    record.save()
    change.save()
    assert OperationalUpdate.objects.filter(record=record).count() == 1
    assert jobs.count() == 1

    ChangeAssessment.objects.filter(pk=change.pk).update(status="APPROVED")
    change.refresh_from_db()
    change.save()
    change.save()
    assert OperationalUpdate.objects.filter(record=record).count() == 2
    assert jobs.count() == 2


def test_imported_scf_catalog_relations_are_immutable(catalog_factory):
    release, control, _ = catalog_factory()
    request = SCFEvidenceRequest.objects.get(release=release)
    linked = list(request.controls.all())
    for mutate in (
        lambda: request.controls.add(control),
        lambda: request.controls.clear(),
        lambda: control.evidence_requests.remove(request),
    ):
        with pytest.raises(ValidationError), transaction.atomic():
            mutate()
    assert list(request.controls.all()) == linked


def test_role_deactivation_is_refused_while_open_work_needs_it(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    role = AccessRole.objects.create(code="TEST_POOL_ROLE", name="Pool role")
    task = Task.objects.create(title="Pool task", unit=unit, required_role=role)
    role.active = False
    with pytest.raises(ValidationError):
        role.save()
    Task.objects.filter(pk=task.pk).update(status=TaskStatus.CANCELLED)
    role.active = True
    policy = TaskPoolPolicy.objects.create(unit=unit, required_role=role, configured_by=admin)
    role.active = False
    with pytest.raises(ValidationError):
        role.save()
    TaskPoolPolicy.objects.filter(pk=policy.pk).delete()
    role.save()
    assert not AccessRole.objects.get(pk=role.pk).active


def test_unit_deactivation_is_refused_while_it_performs_open_tasks(other_unit, user_factory):
    assignee = user_factory(role=Role.PROJECT_MANAGER)
    task = Task.objects.create(title="Unit task", unit=other_unit, assignee=assignee)
    other_unit.active = False
    with pytest.raises(ValidationError):
        other_unit.save()
    Task.objects.filter(pk=task.pk).update(status=TaskStatus.DONE)
    other_unit.save()
    other_unit.refresh_from_db()
    assert not other_unit.active


def test_projects_and_tasks_cannot_be_deleted(unit, user_factory):
    actor = user_factory(role=Role.PROJECT_MANAGER)
    today = timezone.localdate()
    # Scrum projects start without a root package, so PROTECT on Task.project cannot mask the signal.
    project = Project.objects.create(
        approach="SCRUM",
        manager_role="SCRUM_MASTER",
        code="DEL-1",
        title="Protected project",
        description="Test",
        unit=unit,
        manager=actor,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        created_by=actor,
    )
    task = Task.objects.create(title="Standalone task", unit=unit, assignee=actor)
    for delete in (
        project.delete,
        task.delete,
        Task.objects.filter(pk=task.pk).delete,
    ):
        with pytest.raises(ValidationError), transaction.atomic():
            delete()
    assert Project.objects.filter(pk=project.pk).exists()
    assert Task.objects.filter(pk=task.pk).exists()
