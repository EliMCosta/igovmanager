from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    Notification,
    Role,
)
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from work.adapters import SourceTaskSpec
from work.models import (
    ProjectStatus,
    Task,
    TaskFollower,
    TaskKind,
    TaskOrigin,
    TaskStatus,
)
from work.permissions import can_claim_task
from work.reconciliation import reconcile_operational_tasks
from work.services import (
    add_attachment,
    add_comment,
    add_project_member,
    claim_task,
    close_source_task,
    configure_pool_policy,
    create_project,
    create_task,
    emit_deadline_alerts,
    remove_attachment,
    remove_project_member,
    return_task_to_pool,
    transition_project,
    transition_task,
    update_project,
    upsert_source_task,
)


@pytest.mark.django_db
def test_removing_last_unit_representative_preserves_open_task_scope(unit, other_unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    representative = user_factory(role=Role.VIEWER, unit=other_unit)
    replacement = user_factory(role=Role.VIEWER, unit=other_unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        manager=admin,
        unit=unit,
        code="UNIT-REPRESENTATION",
        title="Two-unit team",
        description="Shared execution",
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    member = add_project_member(actor=admin, project=project, user=representative, unit=other_unit)
    task = create_task(
        actor=admin, project=project, unit=other_unit, assignee=admin, title="Other unit delivery"
    )

    with pytest.raises(ValidationError, match="representative"):
        remove_project_member(actor=admin, member=member)
    assert project.memberships.filter(pk=member.pk).exists()
    task.refresh_from_db()
    task.full_clean()

    add_project_member(actor=admin, project=project, user=replacement, unit=other_unit)
    remove_project_member(actor=admin, member=member)
    assert not project.memberships.filter(pk=member.pk).exists()
    task.refresh_from_db()
    task.full_clean()


@pytest.mark.django_db
def test_project_summary_hides_restricted_content_and_institutional_requires_global_role(
    client,
    unit,
    other_unit,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    unit_viewer = user_factory(role=Role.VIEWER, unit=unit)
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    global_viewer = user_factory(role=Role.VIEWER)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-SCOPE",
        title="Project visible in summary",
        description="Description reserved to the team.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Internal project task",
        assignee=manager,
    )
    institutional = create_project(
        actor=admin,
        code="PRJ-GLOBAL",
        title="Institutional project",
        description="Reserved institutional scope.",
        manager=admin,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )

    client.force_login(unit_viewer)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.status_code == 200
    assert "Description reserved" not in response.content.decode()
    assert "Internal project task" not in response.content.decode()
    api_response = client.get(f"/api/v1/portfolio/projects/{project.pk}/")
    assert api_response.status_code == 200
    assert api_response.json()["description"] == ""
    assert api_response.json()["team"] == []
    assert api_response.json()["tasks"] == []
    assert client.get(reverse("management:project-detail", args=[institutional.pk])).status_code == 403

    client.force_login(outsider)
    assert client.get(reverse("management:project-detail", args=[project.pk])).status_code == 403

    client.force_login(global_viewer)
    assert client.get(reverse("management:project-detail", args=[institutional.pk])).status_code == 200


@pytest.mark.django_db
def test_project_target_can_precede_calculated_forecast(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-DATES",
        title="Project with consistent dates",
        description="Validates the period.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Delivery at period end",
        assignee=manager,
        start_date=today + timedelta(days=5),
        due_date=today + timedelta(days=20),
    )

    updated = update_project(actor=admin, project=project, planned_end=today + timedelta(days=10))
    assert updated.planned_end == today + timedelta(days=10)
    assert updated.forecast_finish > updated.planned_end
    assert updated.forecast_variance > 0


@pytest.mark.django_db
def test_last_eligible_project_member_and_role_assignment_cannot_be_removed(
    unit,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    replacement = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    role = AccessRole.objects.get(pk=Role.SERVICE_ARCHITECT)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-POOL",
        title="Project with functional pool",
        description="Pool restricted to the team.",
        manager=admin,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    membership = add_project_member(actor=admin, project=project, user=worker, unit=unit)
    create_task(
        actor=admin,
        project=project,
        unit=unit,
        title="Functional project activity",
        required_role=role,
    )

    with pytest.raises(ValidationError, match="last eligible"):
        remove_project_member(actor=admin, member=membership)
    assignment = worker.role_assignments.get(role=role, unit=unit)
    with pytest.raises(ValidationError, match="backs an open project or task"):
        with transaction.atomic():
            assignment.delete()

    add_project_member(actor=admin, project=project, user=replacement, unit=unit)
    remove_project_member(actor=admin, member=membership)
    assert not project.memberships.filter(user=worker).exists()


@pytest.mark.django_db
def test_capability_assignment_can_be_removed_when_an_eligible_user_remains(
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    role = AccessRole.objects.create(
        code="JOB_OPERATOR",
        name="Task operator",
        description="Grants the capability required by the test task.",
    )
    capability = Capability.objects.get(pk="operation.jobs.execute")
    role.capabilities.add(Capability.objects.get(pk="operation.jobs.read"), capability)
    worker = user_factory(role=None)
    assignment = worker.role_assignments.create(role=role)
    remaining_worker = user_factory(role=None)
    remaining_worker.role_assignments.create(role=role)
    create_task(
        actor=admin,
        title="Activity available to more than one user",
        required_capability=capability,
    )

    assignment.delete()

    assert not worker.role_assignments.exists()


@pytest.mark.django_db
def test_project_pool_requires_active_project_policy_role_scope_and_membership(
    unit,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    member = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    nonmember = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    wrong_scope = user_factory(role=Role.SERVICE_ARCHITECT)
    grant_work_management(member, unit=unit)
    grant_work_management(nonmember, unit=unit)
    grant_work_management(wrong_scope)
    role = AccessRole.objects.get(pk=Role.SERVICE_ARCHITECT)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-CLAIM",
        title="Project with controlled claiming",
        description="Validates every pool condition.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    add_project_member(actor=admin, project=project, user=member, unit=unit)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Task available in the pool",
        required_role=role,
    )
    configure_pool_policy(
        actor=admin,
        unit=unit,
        required_role=role,
        self_claim_enabled=True,
    )

    assert not can_claim_task(member, task)
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task.refresh_from_db()
    assert can_claim_task(member, task)
    assert not can_claim_task(nonmember, task)
    assert not can_claim_task(wrong_scope, task)

    claim_task(actor=member, task=task)
    task.refresh_from_db()
    assert task.assignee == member
    assert task.required_role == role


@pytest.mark.django_db
def test_source_task_reuses_identity_reopens_and_resets_next_responsibility(
    unit,
    user_factory,
):
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(first, unit=unit)
    spec = SourceTaskSpec(
        source_type="governance",
        source_object_id="stable-object",
        responsibility_key="approval",
        title="Synchronized responsibility",
        description="Run the first step.",
        unit_id=str(unit.pk),
        assignee_id=first.pk,
        kind=TaskKind.EXECUTE,
        domain="estrategia",
        snapshot={"domain_key": "estrategia", "participant_ids": [first.pk]},
    )
    task, outcome = upsert_source_task(spec)
    assert outcome == "created"
    transition_task(actor=first, task=task, action="block", justification="External dependency")

    review_spec = SourceTaskSpec(
        **{
            **spec.__dict__,
            "assignee_id": second.pk,
            "kind": TaskKind.REVIEW,
            "description": "Run the review.",
            "snapshot": {"domain_key": "estrategia", "participant_ids": [second.pk]},
        }
    )
    updated, outcome = upsert_source_task(review_spec)
    assert updated.pk == task.pk
    assert outcome == "updated"
    assert updated.assignee == second
    assert updated.status == TaskStatus.TODO
    assert updated.claimed_at is None

    assert close_source_task(source_key=spec.source_key)
    reopened, outcome = upsert_source_task(review_spec)
    assert reopened.pk == task.pk
    assert outcome == "reopened"
    assert reopened.status == TaskStatus.TODO
    assert reopened.activities.filter(event_type="SOURCE_REOPENED").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("cancelled", [False, True])
def test_source_closure_keeps_inactive_assignee_without_allowing_reopening(unit, user_factory, cancelled):
    worker = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    spec = SourceTaskSpec(
        source_type="governance",
        source_object_id="revoked-custodian",
        responsibility_key="execute",
        title="Historical responsibility",
        unit_id=str(unit.pk),
        assignee_id=worker.pk,
        snapshot={"original_responsibility": "retained"},
    )
    task, _ = upsert_source_task(spec)
    type(worker).objects.filter(pk=worker.pk).update(is_active=False)
    assert close_source_task(source_key=spec.source_key, cancelled=cancelled)
    task.refresh_from_db()
    assert task.status == (TaskStatus.CANCELLED if cancelled else TaskStatus.DONE)
    assert task.assignee_id == worker.pk
    assert task.source_snapshot == spec.snapshot
    assert task.closed_at and task.activities.filter(event_type="SOURCE_CLOSED").count() == 1
    assert not close_source_task(source_key=spec.source_key, cancelled=cancelled)
    with pytest.raises(ValidationError):
        upsert_source_task(spec)
    task.refresh_from_db()
    assert task.is_terminal


@pytest.mark.django_db
def test_source_pool_claim_survives_reconciliation(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    worker = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(worker, unit=unit)
    capability = Capability.objects.get(pk="governance.strategy.execute")
    spec = SourceTaskSpec(
        source_type="governance",
        source_object_id="functional-source",
        responsibility_key="execute",
        title="Functional responsibility",
        unit_id=str(unit.pk),
        required_capability_id=capability.pk,
        domain="estrategia",
        snapshot={
            "domain_key": "estrategia",
            "participant_ids": [worker.pk],
            "functional": True,
        },
    )
    task, _ = upsert_source_task(spec)
    configure_pool_policy(
        actor=admin,
        unit=unit,
        required_capability=capability,
        self_claim_enabled=True,
    )
    claim_task(actor=worker, task=task)

    reconciled, outcome = upsert_source_task(spec)

    assert outcome == "unchanged"
    assert reconciled.assignee == worker
    assert reconciled.claimed_at is not None


@pytest.mark.django_db
def test_reconciliation_failure_does_not_close_active_source_task(
    monkeypatch,
    user_factory,
):
    user_factory(role=Role.ADMIN)
    spec = SourceTaskSpec(
        source_type="operation",
        source_object_id="failing-source",
        responsibility_key="retry",
        title="Operation still active",
        unit_id=None,
        required_capability_id=CapabilityCode.JOBS_RETRY,
        origin=TaskOrigin.OPERATION,
        snapshot={"access_capability": CapabilityCode.JOBS_RETRY},
    )
    task, _ = upsert_source_task(spec)
    monkeypatch.setattr("work.reconciliation._operation_specs", lambda: [spec])

    def fail_upsert(_spec):
        raise ValidationError("Simulated failure.")

    monkeypatch.setattr("work.reconciliation.upsert_source_task", fail_upsert)

    result = reconcile_operational_tasks()

    task.refresh_from_db()
    assert result["failures"] == 1
    assert task.status == TaskStatus.TODO


@pytest.mark.django_db
def test_reconcile_all_tasks_closes_stale_grc_pending_task(user_factory):
    from governance.grc_models import GRCReport
    from governance.services.grc_work import pending_task
    from work.reconciliation import reconcile_all_tasks

    owner = user_factory()
    today = timezone.localdate()
    report = GRCReport.objects.create(
        period_start=today.replace(day=1),
        period_end=today,
        due_date=today + timedelta(days=15),
        created_by=owner,
    )
    task = pending_task(
        report,
        assignee=owner,
        title="Prepare periodic report",
        url="/manage/grc-reports/",
    )
    # A bulk update (no signals, no finish_task()) moves the report out of its
    # pending states, the same way a mass state change would in production.
    GRCReport.objects.filter(pk=report.pk).update(state="VALIDATED")

    result = reconcile_all_tasks()

    task.refresh_from_db()
    assert task.status == TaskStatus.DONE
    assert result["closed"] >= 1


@pytest.mark.django_db
def test_assigned_capability_task_blocks_last_supporting_assignment_removal(
    unit,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    worker = user_factory(role=None)
    role = AccessRole.objects.create(
        code="CAPABILITY_WORKER",
        name="Capability worker",
        description="Supports the capability required by the task.",
    )
    capability = Capability.objects.get(pk="operation.jobs.execute")
    role.capabilities.add(
        Capability.objects.get(pk="operation.jobs.read"),
        Capability.objects.get(pk="management.tasks.read"),
        capability,
    )
    assignment = worker.role_assignments.create(role=role, unit=unit)
    create_task(
        actor=admin,
        title="Task assigned by capability",
        unit=unit,
        assignee=worker,
        required_capability=capability,
    )

    with pytest.raises(ValidationError, match="backs an open project or task"):
        with transaction.atomic():
            assignment.delete()

    assert worker.role_assignments.filter(pk=assignment.pk).exists()


@pytest.mark.django_db
def test_project_rejects_out_of_period_dates_and_reopening_after_closure(
    unit,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-INVARIANTS",
        title="Project with invariants",
        description="Validates period and closure.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=10),
    )

    overrun = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Starts after the project",
        assignee=manager,
        start_date=today + timedelta(days=11),
    )
    assert overrun.start_date > project.planned_end
    assert overrun.schedule_warnings
    with pytest.raises(ValidationError):
        create_task(
            actor=manager,
            project=project,
            unit=unit,
            title="Due before the project",
            assignee=manager,
            due_date=today - timedelta(days=1),
        )

    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Valid delivery",
        assignee=manager,
        due_date=today + timedelta(days=5),
    )
    transition_task(actor=manager, task=overrun, action="done")
    transition_task(actor=manager, task=task, action="done")
    transition_project(actor=admin, project=project, target_status=ProjectStatus.COMPLETED)

    with pytest.raises(ValidationError, match="reopen closed project"):
        transition_task(
            actor=manager,
            task=task,
            action="reopen",
            justification="Improper reopening.",
        )


@pytest.mark.django_db
def test_deadline_alerts_are_deduplicated_per_due_date(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    today = timezone.localdate()
    task = create_task(
        actor=actor,
        title="Task with deadline alert",
        unit=unit,
        assignee=actor,
        due_date=today + timedelta(days=3),
    )

    assert emit_deadline_alerts(today=today) == {"sent": 1}
    assert emit_deadline_alerts(today=today) == {"sent": 0}
    task.due_date = today + timedelta(days=4)
    task.full_clean()
    task.save(update_fields=["due_date", "updated_at"])
    assert emit_deadline_alerts(today=today + timedelta(days=1)) == {"sent": 1}
    assert Notification.objects.filter(recipient=actor, title__contains="three days").count() == 2


@pytest.mark.django_db
def test_deadline_field_alerts_and_overdue_escalates_to_managers(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(manager, unit=unit)
    grant_work_management(worker, unit=unit)
    today = timezone.localdate()
    create_task(
        actor=manager,
        title="Task with final deadline",
        unit=unit,
        assignee=worker,
        due_date=today + timedelta(days=30),
        deadline=today - timedelta(days=1),
    )

    assert emit_deadline_alerts(today=today) == {"sent": 2}
    assert Notification.objects.filter(recipient=worker, title="Overdue task").exists()
    assert Notification.objects.filter(recipient=manager, title="Overdue task").exists()
    assert emit_deadline_alerts(today=today) == {"sent": 0}


@pytest.mark.django_db
def test_blocking_notifies_each_follower_and_manager(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    grant_work_management(worker, unit=unit)
    follower = user_factory(role=Role.VIEWER, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="PRJ-BLOCK",
        title="Project with blocking",
        description="Notifies stakeholders.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    add_project_member(actor=admin, project=project, user=worker, unit=unit)
    add_project_member(actor=admin, project=project, user=follower, unit=unit)
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Blocked work",
        assignee=worker,
    )
    TaskFollower.objects.create(task=task, user=follower)

    transition_task(actor=worker, task=task, action="block", justification="Access unavailable")

    assert Notification.objects.filter(recipient=manager, title="Task blocked").count() == 1
    assert Notification.objects.filter(recipient=follower, title="Task blocked").count() == 1


@pytest.mark.django_db
def test_transition_outcomes_and_pool_return_notify_followers_not_actor(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(manager, unit=unit)
    grant_work_management(worker, unit=unit)
    follower = user_factory(role=Role.VIEWER, unit=unit)
    role = worker.role_assignments.get(role=Role.SERVICE_ARCHITECT).role

    task = create_task(actor=manager, unit=unit, title="Annual review", assignee=worker)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    assert TaskFollower.objects.filter(task=task, user=manager).exists()
    self_assigned = create_task(actor=worker, unit=unit, title="Own task", assignee=worker)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=self_assigned)
    assert not TaskFollower.objects.filter(task=self_assigned, user=worker).exists()
    TaskFollower.objects.create(task=task, user=follower)

    # A generated title reads in each reader's language in the outcome notice too (R6-PLAN-08).
    from django.utils import translation
    from django.utils.translation import gettext_lazy

    from core.localization import freeze_text

    Task.objects.filter(pk=task.pk).update(
        source_snapshot={"title_i18n": freeze_text(gettext_lazy("Annual review"))}
    )
    task.refresh_from_db()
    transition_task(actor=worker, task=task, action="start")
    transition_task(actor=worker, task=task, action="done")
    assert Notification.objects.filter(recipient=follower, title="Task completed").count() == 1
    assert not Notification.objects.filter(recipient=worker, title="Task completed").exists()
    with translation.override("pt-br"):
        assert Notification.objects.get(recipient=follower, title="Task completed").display_message == (
            "Revisão anual"
        )

    transition_task(actor=manager, task=task, action="reopen", justification="Rework needed")
    assert Notification.objects.filter(recipient=follower, title="Task reopened").count() == 1

    transition_task(actor=worker, task=task, action="cancel", justification="No longer needed")
    assert Notification.objects.filter(recipient=follower, title="Task cancelled").count() == 1

    pool_task = create_task(actor=manager, unit=unit, title="Pool task", required_role=role)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=pool_task)
    configure_pool_policy(actor=manager, unit=unit, required_role=role, self_claim_enabled=True)
    claim_task(actor=worker, task=pool_task)
    TaskFollower.objects.create(task=pool_task, user=follower)
    return_task_to_pool(actor=worker, task=pool_task, justification="No availability.")
    assert Notification.objects.filter(recipient=follower, title="Task returned to the pool").count() == 1


@pytest.mark.django_db
def test_comment_attachment_is_private_audited_and_immutable_after_close(
    client,
    settings,
    tmp_path,
    unit,
    user_factory,
):
    settings.MEDIA_ROOT = tmp_path
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    task = create_task(
        actor=actor,
        title="Task with private attachment",
        unit=unit,
        assignee=actor,
    )
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    comment = add_comment(actor=actor, task=task, body="Supporting file.")
    content = b"safe UTF-8 content\n"
    attachment = add_attachment(
        actor=actor,
        task=task,
        comment=comment,
        upload=SimpleUploadedFile("support.txt", content, content_type="text/plain"),
    )
    assert attachment.sha256 == hashlib.sha256(content).hexdigest()
    assert attachment.comment == comment

    client.force_login(actor)
    response = client.get(
        reverse(
            "management:task-attachment-download",
            args=[task.pk, attachment.pk],
        )
    )
    assert response.status_code == 200
    assert response["Content-Disposition"].startswith("attachment;")
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Cache-Control"] == "private, no-store"
    assert b"".join(response.streaming_content) == content

    transition_task(actor=actor, task=task, action="done")
    with pytest.raises(ValidationError, match="immutable"):
        remove_attachment(actor=actor, attachment=attachment)


@pytest.mark.parametrize(
    "case,status",
    [
        ("assignee", 200),
        ("closed", 200),
        ("follower", 200),
        ("unrelated_reader", 403),
        ("wrong_scope", 403),
        ("unrelated_exporter", 403),
        ("foreign_attachment", 404),
        ("removed", 404),
        ("anonymous", 302),
    ],
)
@pytest.mark.django_db
def test_task_evidence_download_follows_task_read_access(
    client, settings, tmp_path, unit, other_unit, user_factory, case, status
):
    from core.models import AuditEvent, RoleAssignment
    from core.permissions import has_action_capability

    settings.MEDIA_ROOT = tmp_path
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(manager)
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="TASK_EVIDENCE_READER", name="Task evidence reader")
    codes = {"management.tasks.read"}
    if case == "unrelated_exporter":
        codes.add("management.tasks.export")
    if case == "closed":
        codes.add("management.tasks.execute")
    role.capabilities.add(*Capability.objects.filter(pk__in=codes))
    assignment = RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    task = create_task(
        actor=manager,
        title="Independent review evidence",
        unit=unit,
        assignee=manager if case in {"follower", "unrelated_reader", "unrelated_exporter"} else reader,
    )
    if case == "follower":
        TaskFollower.objects.create(task=task, user=reader)
    content = b"Evidence shared with the assigned reviewer.\n"
    attachment = add_attachment(
        actor=manager,
        task=task,
        upload=SimpleUploadedFile("evidence.txt", content, content_type="text/plain"),
    )
    if case == "closed":
        plan_execution(task=task)
        transition_task(actor=reader, task=task, action="done")
    if case == "wrong_scope":
        assignment.unit = other_unit
        assignment.save()
    if case == "removed":
        remove_attachment(actor=manager, attachment=attachment)
    if case == "foreign_attachment":
        task = create_task(actor=manager, title="Another review", unit=unit, assignee=reader)
    assert has_action_capability(reader, CapabilityCode.TASKS_MANAGE, "export", unit_id=str(unit.pk)) == (
        case == "unrelated_exporter"
    )
    if case != "anonymous":
        client.force_login(reader)
    downloads = AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(attachment.pk))
    before = downloads.count()
    response = client.get(reverse("management:task-attachment-download", args=[task.pk, attachment.pk]))
    assert response.status_code == status
    if status == 200:
        assert b"".join(response.streaming_content) == content
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Content-Disposition"].startswith("attachment;")
        event = downloads.get(actor=reader)
        assert event.metadata["task_id"] == str(task.pk)
        assert event.metadata["sha256"] == hashlib.sha256(content).hexdigest()
        assert downloads.count() == before + 1
    else:
        assert downloads.count() == before


@pytest.mark.parametrize("closed_source", [False, True])
@pytest.mark.django_db
def test_shared_evidence_reaches_reviewer_task_with_provenance_and_api_download(
    client, settings, tmp_path, unit, user_factory, closed_source
):
    from core.models import RoleAssignment
    from work.models import TaskAttachment

    settings.MEDIA_ROOT = tmp_path
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(manager)
    reviewer = user_factory(role=None)
    role = AccessRole.objects.create(code="SHARED_EVIDENCE_REVIEWER", name="Evidence reviewer")
    role.capabilities.add(
        *Capability.objects.filter(pk__in={"management.tasks.read", "management.tasks.execute"})
    )
    RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
    source = create_task(actor=manager, title="Executor evidence", unit=unit, assignee=manager)
    target = create_task(actor=manager, title="Independent review", unit=unit, assignee=reviewer)
    content = b"Inventory evidence for independent review.\n"
    attachment = add_attachment(
        actor=manager,
        task=source,
        upload=SimpleUploadedFile("inventory.txt", content, content_type="text/plain"),
    )

    if closed_source:
        plan_execution(task=source)
        transition_task(actor=manager, task=source, action="done")
    client.force_login(manager)
    page = client.get(reverse("management:task-detail", args=[source.pk]))
    assert target.pk in {candidate.pk for candidate in page.context["share_target_tasks"]}
    share_url = reverse("management:task-attachment-share", args=[source.pk, attachment.pk])
    assert share_url in page.content.decode()
    response = client.post(share_url, {"target_task": target.pk})
    assert response.status_code == 302
    shared = TaskAttachment.objects.get(task=target)

    assert shared.task_id == target.pk
    assert shared.sha256 == attachment.sha256 == hashlib.sha256(content).hexdigest()
    assert shared.comment.task_id == target.pk
    assert attachment.sha256 in shared.comment.body
    assert "Executor evidence" in shared.comment.body
    assert TaskAttachment.objects.filter(task=target).count() == 1
    # The reviewer reads the copy under their own task, through the API, without export rights.
    client.force_login(reviewer)
    response = client.get(f"/api/v1/tasks/{target.pk}/attachments/{shared.pk}/download/")
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == content
    page = client.get(reverse("management:task-detail", args=[target.pk]))
    assert page.status_code == 200
    assert "inventory.txt" in page.content.decode()


@pytest.mark.django_db
def test_evidence_sharing_needs_only_read_access_to_the_completed_source(
    client, settings, tmp_path, unit, other_unit, user_factory
):
    from core.models import RoleAssignment
    from core.permissions import has_action_capability
    from work.models import TaskAttachment

    settings.MEDIA_ROOT = tmp_path
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(manager)
    sender = user_factory(role=None)
    read_role = AccessRole.objects.create(code="SHARE_SOURCE_READER", name="Read source evidence")
    read_role.capabilities.add(Capability.objects.get(pk="management.tasks.read"))
    RoleAssignment.objects.create(user=sender, role=read_role, unit=unit)
    write_role = AccessRole.objects.create(code="SHARE_TARGET_WRITER", name="Attach to target")
    write_role.capabilities.add(
        *Capability.objects.filter(pk__in={"management.tasks.read", "management.tasks.create"})
    )
    RoleAssignment.objects.create(user=sender, role=write_role, unit=other_unit)
    source = create_task(actor=manager, title="Completed delivery", unit=unit, assignee=manager)
    target = create_task(actor=manager, title="Review delivery", unit=other_unit, assignee=sender)
    TaskFollower.objects.create(task=source, user=sender)
    attachment = add_attachment(
        actor=manager,
        task=source,
        upload=SimpleUploadedFile("delivery.txt", b"Delivery evidence.", content_type="text/plain"),
    )
    plan_execution(task=source)
    transition_task(actor=manager, task=source, action="done")
    assert not has_action_capability(sender, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(unit.pk))
    client.force_login(sender)
    response = client.get(reverse("management:task-detail", args=[source.pk]))
    assert target.pk in {candidate.pk for candidate in response.context["share_target_tasks"]}
    share_url = reverse("management:task-attachment-share", args=[source.pk, attachment.pk])
    assert share_url in response.content.decode()
    assert client.post(share_url, {"target_task": target.pk}).status_code == 302
    assert TaskAttachment.objects.get(task=target).sha256 == attachment.sha256
    source.refresh_from_db()
    attachment.refresh_from_db()
    assert source.status == TaskStatus.DONE
    assert source.attachments.count() == 1 and attachment.removed_at is None


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_comment_locks_the_task_graph_before_the_task(unit, user_factory):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    task = create_task(actor=actor, title="Commented task", unit=unit, assignee=actor)

    with advisory_lock_before_rows("work_task", GRAPH_LOCK):
        add_comment(actor=actor, task=task, body="Noted.")


@pytest.mark.django_db
def test_api_supports_comment_attachments_and_rejects_source_managed_patch(
    client,
    settings,
    tmp_path,
    unit,
    user_factory,
):
    settings.MEDIA_ROOT = tmp_path
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    manual = create_task(actor=actor, title="Task via API", unit=unit, assignee=actor)
    source, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="test-api",
            source_object_id="api-source",
            responsibility_key="execute",
            title="Source-controlled task",
            unit_id=str(unit.pk),
            assignee_id=actor.pk,
            domain="estrategia",
            snapshot={"participant_ids": [actor.pk]},
        )
    )
    client.force_login(actor)

    comment_response = client.post(
        f"/api/v1/tasks/{manual.pk}/comments/",
        {"body": "Comment with attachment"},
        content_type="application/json",
    )
    assert comment_response.status_code == 201
    comment_id = comment_response.json()["id"]
    attachment_response = client.post(
        f"/api/v1/tasks/{manual.pk}/attachments/",
        {
            "comment": comment_id,
            "file": SimpleUploadedFile("api.txt", b"api file\n"),
        },
    )
    assert attachment_response.status_code == 201
    detail = client.get(f"/api/v1/tasks/{manual.pk}/").json()
    assert detail["comments"][0]["attachments"][0]["original_name"] == "api.txt"

    patch_response = client.patch(
        f"/api/v1/tasks/{source.pk}/",
        {"title": "Overwrite attempt"},
        content_type="application/json",
    )
    assert patch_response.status_code == 400


@pytest.mark.django_db
def test_dead_job_becomes_an_authorized_operation_task_visible_only_in_operation_tab(
    client,
    user_factory,
):
    admin = user_factory(role=Role.ADMIN)
    operator = user_factory(role=None)
    operation_role = AccessRole.objects.create(code="JOB_OPERATOR_VIEW", name="Queue operator")
    operation_role.capabilities.add(
        Capability.objects.get(pk="operation.jobs.read"),
        Capability.objects.get(pk="operation.jobs.execute"),
    )
    operator.role_assignments.create(role=operation_role)
    grant_work_management(operator)
    unauthorized = user_factory(role=Role.VIEWER)
    job = BackgroundJob.objects.create(
        job_type="integration.permanent_failure",
        status=JobStatus.DEAD,
        attempts=3,
        max_attempts=3,
        last_error="Permanent test failure.",
        finished_at=timezone.now(),
    )
    task = Task.objects.get(
        origin=TaskOrigin.OPERATION,
        source_type="operation",
        source_object_id=str(job.pk),
    )
    assert task.required_capability_id == "operation.jobs.execute"

    client.force_login(operator)
    operation = client.get(reverse("management:task-list"), {"tab": "operation"})
    assert task in operation.context["page"].object_list
    for tab in ["mine", "pools", "following", "managed"]:
        response = client.get(reverse("management:task-list"), {"tab": tab})
        assert task not in response.context["page"].object_list
    client.force_login(unauthorized)
    response = client.get(reverse("management:task-list"), {"tab": "operation"})
    assert task not in response.context["page"].object_list
    client.force_login(admin)
    response = client.get(reverse("management:task-list"), {"tab": "operation"})
    assert response.status_code == 200
    assert task not in response.context["page"].object_list


@pytest.mark.django_db
def test_dead_integration_job_task_follows_job_detail_access_and_redacts_error(user_factory):
    from work.permissions import can_view_task, task_queryset_for_user

    reader = user_factory(role=None)
    queue_role = AccessRole.objects.create(code="JOB_QUEUE_ONLY", name="Queue reader")
    queue_role.capabilities.add(Capability.objects.get(pk="operation.jobs.read"))
    reader.role_assignments.create(role=queue_role)
    grant_work_management(reader)
    job = BackgroundJob.objects.create(
        job_type="glpi.sync_connection",
        status=JobStatus.DEAD,
        payload={"connection_id": "00000000-0000-0000-0000-000000000001"},
        last_error="GLPI refused Bearer SYNTHETIC_TOKEN",
    )
    reconcile_operational_tasks()
    task = Task.objects.get(source_type="operation", source_object_id=str(job.pk))
    assert "SYNTHETIC_TOKEN" not in task.description
    assert not can_view_task(reader, task)
    assert not task_queryset_for_user(reader).filter(pk=task.pk).exists()


@pytest.mark.django_db
def test_task_reassignment_delegates_to_publication_reassignment(unit, user_factory):
    from core.models import AuditEvent
    from governance.models import Contract, Supplier
    from governance.services.publication import prepare_draft, submit_for_review
    from work.reconciliation import reconcile_responsibilities
    from work.services import assign_task

    editor = user_factory(role=Role.EDITOR, unit=unit)
    reviewer = user_factory(role=Role.PUBLISHER, unit=unit)
    replacement = user_factory(role=Role.PUBLISHER, unit=unit)
    outsider = user_factory(role=None)
    actor = user_factory(role=None)
    reader_role = AccessRole.objects.create(code="TASK_PUBLICATION_READER", name="Publication reader")
    reader_role.capabilities.add(Capability.objects.get(pk="publication.content.read"))
    actor.role_assignments.create(role=reader_role, unit=unit)
    grant_work_management(actor)
    supplier = Supplier.objects.create(legal_name="Task reassignment supplier")
    contract = Contract.objects.create(
        number="TASK-PUB", year=2026, object="Object", supplier=supplier, unit=unit
    )
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, reviewer)
    assert reconcile_responsibilities({reviewer.pk})["failures"] == 0
    task = Task.objects.get(source_type="governance", source_object_id=str(publication.pk))
    with pytest.raises(ValidationError):
        assign_task(actor=actor, task=task, assignee=outsider)
    publication.refresh_from_db()
    assert publication.reviewer == reviewer

    admin_role = AccessRole.objects.create(code="TASK_PUBLICATION_ADMIN", name="Publication administrator")
    admin_role.capabilities.add(
        *Capability.objects.filter(code__in={"publication.content.read", "publication.content.reassign"})
    )
    actor.role_assignments.create(role=admin_role, unit=unit)
    with pytest.raises(ValidationError):
        assign_task(actor=actor, task=task, assignee=outsider)
    assign_task(actor=actor, task=task, assignee=replacement)
    publication.refresh_from_db()
    assert publication.reviewer == replacement
    assert AuditEvent.objects.filter(action="WORKFLOW_REASSIGN", object_id=str(publication.pk)).exists()


@pytest.mark.django_db
def test_assign_task_to_self_creates_no_notification(unit, user_factory):
    from work.services import assign_task

    admin = user_factory(role=None)
    someone = user_factory(role=None)
    grant_work_management(admin, unit=unit)
    grant_work_management(someone, unit=unit)
    task = create_task(actor=admin, unit=unit, title="Self-assigned task", assignee=someone)

    assign_task(actor=admin, task=task, assignee=admin)

    assert not Notification.objects.filter(recipient=admin).exists()


@pytest.mark.django_db
def test_responsibility_source_survives_presentation_changes(unit, user_factory, monkeypatch):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind
    from governance.services.responsibilities import collect_open_responsibilities
    from work.reconciliation import reconcile_responsibilities
    from work.services import assign_task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    admin = user_factory(role=Role.ADMIN)
    grant_work_management(admin)
    admin.role_assignments.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="SOURCE-METADATA",
        title="Change in preparation",
        description="Validate the source identity",
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    task = Task.objects.get(source_type="governance", source_object_id=str(change.pk))
    source_key = task.source_key

    def renamed_presentation(user, **kwargs):
        context = collect_open_responsibilities(user, **kwargs)
        for item in context["tasks"]:
            item["title"] = "A new title without module identification"
            item["url"] = "/manage/a-new-address/"
        return context

    monkeypatch.setattr("work.reconciliation.collect_open_responsibilities", renamed_presentation)
    result = reconcile_responsibilities({owner.pk})
    assert result["failures"] == 0
    task.refresh_from_db()
    assert task.source_key == source_key
    assert task.source_snapshot["model_label"] == "governance.changeassessment"
    assert task.source_snapshot["assignment_field"] == "owner"
    # Owners have no source reassignment service; the central list must not bypass the module.
    with pytest.raises(ValidationError):
        assign_task(actor=admin, task=task, assignee=replacement)
    change.refresh_from_db()
    assert change.owner == owner


@pytest.mark.django_db
def test_responsibility_task_describes_the_source_and_keeps_its_status_apart(client, unit, user_factory):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="SOURCE-DESCRIPTION",
        title="Change with a description",
        description="Replace the edge firewall",
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    task = Task.objects.get(source_type="governance", source_object_id=str(change.pk))
    assert task.description == "Replace the edge firewall"

    client.force_login(owner)
    content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "Status at source" in content and "Assess impact and submit" in content
    assert "Deadline" not in content
    # Once the task closes, the snapshot no longer tells the source's status.
    Task.objects.filter(pk=task.pk).update(status=TaskStatus.DONE)
    content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "Status at source" not in content


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
def test_responsibility_task_shows_the_source_status_in_the_reader_language(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    task = _change_task(owner, unit, description="Replace the edge firewall")
    client.force_login(owner)
    content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "Avaliar impacto e enviar" in content
    assert "Evaluate impact and send" not in content


def _change_task(owner, unit, *, description):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind

    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference=f"SYNC-{description or 'BLANK'}"[:40],
        title="Change under synchronization",
        description=description,
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    return Task.objects.get(source_type="governance", source_object_id=str(change.pk))


@pytest.mark.django_db
def test_responsibility_task_without_source_description_does_not_repeat_the_status(unit, user_factory):
    task = _change_task(user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), unit, description="")

    assert task.description == ""
    assert task.source_snapshot["state"]


@pytest.mark.django_db
def test_source_completed_task_hides_time_checklist_and_attachments(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    task = _change_task(owner, unit, description="Replace the edge firewall")
    client.force_login(owner)

    content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()

    assert "Open at source" in content
    for hidden in ("Log time", "Checklist", "Private attachments", "Start/resume"):
        assert hidden not in content


@pytest.mark.django_db
def test_a_real_source_status_change_is_recorded_once(unit, user_factory):
    from work.models import TaskActivity

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    def spec(state):
        return SourceTaskSpec(
            source_type="compliance",
            source_object_id="status-source",
            responsibility_key="execute",
            title="Assessment to perform",
            unit_id=str(unit.pk),
            assignee_id=owner.pk,
            domain="conformidade",
            snapshot={"domain_key": "conformidade", "state": state},
        )

    task, _ = upsert_source_task(spec("Draft"))
    assert upsert_source_task(spec("Submitted"))[1] == "updated"
    assert upsert_source_task(spec("Submitted"))[1] == "unchanged"

    assert TaskActivity.objects.filter(task=task, event_type="SOURCE_UPDATED").count() == 1


@pytest.mark.django_db
def test_resynchronizing_in_another_language_adds_no_activity(unit, user_factory):
    from django.utils import translation

    from work.models import TaskActivity
    from work.reconciliation import reconcile_responsibilities

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    task = _change_task(owner, unit, description="Replace the edge firewall")
    for language in ("pt-br", "es", "en"):
        with translation.override(language):
            assert reconcile_responsibilities({owner.pk})["failures"] == 0

    assert not TaskActivity.objects.filter(task=task, event_type="SOURCE_UPDATED").exists()


def test_every_grc_pending_type_has_adapter():
    from governance.services.grc_work import PENDING
    from work.adapters import get_adapter

    assert all(get_adapter(source_type) for source_type in PENDING)


@pytest.mark.django_db
def test_mentions_match_sentence_end_and_report_unnotified_handles(client, unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="ana.lima")
    grant_work_management(actor, unit=unit)
    peer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="carla.dias")
    grant_work_management(peer, unit=unit)
    # A username with the final dot must not capture the sentence-ending mention.
    grant_work_management(
        user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="carla.dias."), unit=unit
    )
    user_factory(username="olga.fora")
    task = create_task(actor=actor, title="Mentioned task", unit=unit, assignee=actor)

    client.force_login(actor)
    response = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": "Please review, @carla.dias. Also @olga.fora and @nobody.here, @nobody.here. See @..."},
        follow=True,
    )

    assert Notification.objects.filter(recipient=peer, title="You were mentioned in a task").count() == 1
    assert (
        not Notification.objects.filter(title="You were mentioned in a task").exclude(recipient=peer).exists()
    )
    warnings = [str(message) for message in response.context["messages"] if message.level_tag == "warning"]
    assert warnings == ["Not notified (unknown user or no access to this task): @nobody.here, @olga.fora"]


@pytest.mark.django_db
def test_new_task_assignee_picker_lists_people_eligible_for_the_chosen_unit(
    client, unit, other_unit, user_factory
):
    from work.forms import TaskForm

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="ana.lima")
    grant_work_management(actor, unit=unit)
    peer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="carla.dias")
    grant_work_management(peer, unit=unit)
    peer.first_name, peer.last_name = "Carla", "Dias"
    peer.save()
    elsewhere = user_factory(role=None, username="other.unit")
    grant_work_management(elsewhere, unit=other_unit)
    outsider = user_factory(role=None, username="no.roles")

    field = TaskForm(actor=actor, initial={"unit": unit}).fields["assignee"]
    assert peer in field.queryset and actor in field.queryset
    assert elsewhere not in field.queryset and outsider not in field.queryset
    assert field.label_from_instance(peer) == "Carla Dias (carla.dias)"

    # A submitted assignee is checked against the submitted unit.
    form = TaskForm({"title": "T", "unit": str(unit.pk), "assignee": str(elsewhere.pk)}, actor=actor)
    assert not form.is_valid()
    assert form.errors["assignee"] == ["The person responsible cannot access tasks in this unit."]

    # Changing the unit in the form fetches the matching people.
    client.force_login(actor)
    url = reverse("management:task-assignee-options")
    page = client.get(reverse("management:task-create")).content.decode()
    assert f'hx-get="{url}"' in page and 'hx-target="#id_assignee"' in page
    response = client.get(url, {"unit": str(unit.pk), "assignee": str(peer.pk)})
    assert f'<option value="{peer.pk}" selected>Carla Dias (carla.dias)</option>' in response.content.decode()
    assert f'value="{elsewhere.pk}"' not in response.content.decode()
    # Without task creation rights there, another unit's people cannot be listed.
    assert client.get(url, {"unit": str(other_unit.pk)}).status_code == 403
