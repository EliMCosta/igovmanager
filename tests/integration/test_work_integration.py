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
        title="Equipe de duas unidades",
        description="Execução compartilhada",
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    member = add_project_member(actor=admin, project=project, user=representative, unit=other_unit)
    task = create_task(
        actor=admin, project=project, unit=other_unit, assignee=admin, title="Entrega da outra unidade"
    )

    with pytest.raises(ValidationError, match="representante"):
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
        title="Projeto visível no resumo",
        description="Descrição reservada à equipe.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Tarefa interna do projeto",
        assignee=manager,
    )
    institutional = create_project(
        actor=admin,
        code="PRJ-GLOBAL",
        title="Projeto institucional",
        description="Escopo institucional reservado.",
        manager=admin,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )

    client.force_login(unit_viewer)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.status_code == 200
    assert "Descrição reservada" not in response.content.decode()
    assert "Tarefa interna" not in response.content.decode()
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
        title="Projeto com datas consistentes",
        description="Valida o período.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Entrega no fim do período",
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
        title="Projeto com pool funcional",
        description="Pool restrito à equipe.",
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
        title="Atividade funcional do projeto",
        required_role=role,
    )

    with pytest.raises(ValidationError, match="último elegível"):
        remove_project_member(actor=admin, member=membership)
    assignment = worker.role_assignments.get(role=role, unit=unit)
    with pytest.raises(ValidationError, match="sustenta projeto ou tarefa"):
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
        name="Operador de tarefas",
        description="Concede a capacidade exigida pela tarefa de teste.",
    )
    capability = Capability.objects.get(pk="operation.jobs.execute")
    role.capabilities.add(Capability.objects.get(pk="operation.jobs.read"), capability)
    worker = user_factory(role=None)
    assignment = worker.role_assignments.create(role=role)
    remaining_worker = user_factory(role=None)
    remaining_worker.role_assignments.create(role=role)
    create_task(
        actor=admin,
        title="Atividade disponível para mais de um usuário",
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
        title="Projeto com captura controlada",
        description="Valida todas as condições do pool.",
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
        title="Tarefa disponível no pool",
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
        title="Responsabilidade sincronizada",
        description="Executar a primeira etapa.",
        unit_id=str(unit.pk),
        assignee_id=first.pk,
        kind=TaskKind.EXECUTE,
        domain="estrategia",
        snapshot={"domain_key": "estrategia", "participant_ids": [first.pk]},
    )
    task, outcome = upsert_source_task(spec)
    assert outcome == "created"
    transition_task(actor=first, task=task, action="block", justification="Dependência externa")

    review_spec = SourceTaskSpec(
        **{
            **spec.__dict__,
            "assignee_id": second.pk,
            "kind": TaskKind.REVIEW,
            "description": "Executar a revisão.",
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
        title="Responsabilidade funcional",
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
        title="Operação ainda ativa",
        unit_id=None,
        required_capability_id=CapabilityCode.JOBS_RETRY,
        origin=TaskOrigin.OPERATION,
        snapshot={"access_capability": CapabilityCode.JOBS_RETRY},
    )
    task, _ = upsert_source_task(spec)
    monkeypatch.setattr("work.reconciliation._operation_specs", lambda: [spec])

    def fail_upsert(_spec):
        raise ValidationError("Falha simulada.")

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
        title="Preparar relatório periódico",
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
        name="Executor por capacidade",
        description="Sustenta a capacidade requerida pela tarefa.",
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
        title="Tarefa atribuída por capacidade",
        unit=unit,
        assignee=worker,
        required_capability=capability,
    )

    with pytest.raises(ValidationError, match="sustenta projeto ou tarefa"):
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
        title="Projeto com invariantes",
        description="Valida período e encerramento.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=10),
    )

    overrun = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Começa depois do projeto",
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
            title="Vence antes do projeto",
            assignee=manager,
            due_date=today - timedelta(days=1),
        )

    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    task = create_task(
        actor=manager,
        project=project,
        unit=unit,
        title="Entrega válida",
        assignee=manager,
        due_date=today + timedelta(days=5),
    )
    transition_task(actor=manager, task=overrun, action="done")
    transition_task(actor=manager, task=task, action="done")
    transition_project(actor=admin, project=project, target_status=ProjectStatus.COMPLETED)

    with pytest.raises(ValidationError, match="projeto encerrado"):
        transition_task(
            actor=manager,
            task=task,
            action="reopen",
            justification="Reabrir indevidamente.",
        )


@pytest.mark.django_db
def test_deadline_alerts_are_deduplicated_per_due_date(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    today = timezone.localdate()
    task = create_task(
        actor=actor,
        title="Tarefa com alerta de prazo",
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
    assert Notification.objects.filter(recipient=actor, title__contains="três dias").count() == 2


@pytest.mark.django_db
def test_deadline_field_alerts_and_overdue_escalates_to_managers(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(manager, unit=unit)
    grant_work_management(worker, unit=unit)
    today = timezone.localdate()
    create_task(
        actor=manager,
        title="Tarefa com prazo final",
        unit=unit,
        assignee=worker,
        due_date=today + timedelta(days=30),
        deadline=today - timedelta(days=1),
    )

    assert emit_deadline_alerts(today=today) == {"sent": 2}
    assert Notification.objects.filter(recipient=worker, title="Tarefa em atraso").exists()
    assert Notification.objects.filter(recipient=manager, title="Tarefa em atraso").exists()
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
        title="Projeto com bloqueio",
        description="Notifica interessados.",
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
        title="Tarefa bloqueada",
        assignee=worker,
    )
    TaskFollower.objects.create(task=task, user=follower)

    transition_task(actor=worker, task=task, action="block", justification="Acesso indisponível")

    assert Notification.objects.filter(recipient=manager, title="Tarefa bloqueada").count() == 1
    assert Notification.objects.filter(recipient=follower, title="Tarefa bloqueada").count() == 1


@pytest.mark.django_db
def test_transition_outcomes_and_pool_return_notify_followers_not_actor(unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    worker = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(manager, unit=unit)
    grant_work_management(worker, unit=unit)
    follower = user_factory(role=Role.VIEWER, unit=unit)
    role = worker.role_assignments.get(role=Role.SERVICE_ARCHITECT).role

    task = create_task(actor=manager, unit=unit, title="Tarefa avulsa com desfechos", assignee=worker)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    assert TaskFollower.objects.filter(task=task, user=manager).exists()
    self_assigned = create_task(actor=worker, unit=unit, title="Tarefa própria", assignee=worker)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=self_assigned)
    assert not TaskFollower.objects.filter(task=self_assigned, user=worker).exists()
    TaskFollower.objects.create(task=task, user=follower)

    transition_task(actor=worker, task=task, action="start")
    transition_task(actor=worker, task=task, action="done")
    assert Notification.objects.filter(recipient=follower, title="Tarefa concluída").count() == 1
    assert not Notification.objects.filter(recipient=worker, title="Tarefa concluída").exists()

    transition_task(actor=manager, task=task, action="reopen", justification="Retrabalho necessário")
    assert Notification.objects.filter(recipient=follower, title="Tarefa reaberta").count() == 1

    transition_task(actor=worker, task=task, action="cancel", justification="Sem necessidade")
    assert Notification.objects.filter(recipient=follower, title="Tarefa cancelada").count() == 1

    pool_task = create_task(actor=manager, unit=unit, title="Tarefa do pool", required_role=role)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=pool_task)
    configure_pool_policy(actor=manager, unit=unit, required_role=role, self_claim_enabled=True)
    claim_task(actor=worker, task=pool_task)
    TaskFollower.objects.create(task=pool_task, user=follower)
    return_task_to_pool(actor=worker, task=pool_task, justification="Sem disponibilidade.")
    assert Notification.objects.filter(recipient=follower, title="Tarefa devolvida à fila").count() == 1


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
        title="Tarefa com anexo privado",
        unit=unit,
        assignee=actor,
    )
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=task)
    comment = add_comment(actor=actor, task=task, body="Arquivo de apoio.")
    content = b"conteudo seguro em UTF-8\n"
    attachment = add_attachment(
        actor=actor,
        task=task,
        comment=comment,
        upload=SimpleUploadedFile("apoio.txt", content, content_type="text/plain"),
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
    with pytest.raises(ValidationError, match="imutáveis"):
        remove_attachment(actor=actor, attachment=attachment)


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
    manual = create_task(actor=actor, title="Tarefa via API", unit=unit, assignee=actor)
    source, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="test-api",
            source_object_id="api-source",
            responsibility_key="execute",
            title="Tarefa controlada na origem",
            unit_id=str(unit.pk),
            assignee_id=actor.pk,
            domain="estrategia",
            snapshot={"participant_ids": [actor.pk]},
        )
    )
    client.force_login(actor)

    comment_response = client.post(
        f"/api/v1/tasks/{manual.pk}/comments/",
        {"body": "Comentário com anexo"},
        content_type="application/json",
    )
    assert comment_response.status_code == 201
    comment_id = comment_response.json()["id"]
    attachment_response = client.post(
        f"/api/v1/tasks/{manual.pk}/attachments/",
        {
            "comment": comment_id,
            "file": SimpleUploadedFile("api.txt", b"arquivo da api\n"),
        },
    )
    assert attachment_response.status_code == 201
    detail = client.get(f"/api/v1/tasks/{manual.pk}/").json()
    assert detail["comments"][0]["attachments"][0]["original_name"] == "api.txt"

    patch_response = client.patch(
        f"/api/v1/tasks/{source.pk}/",
        {"title": "Tentativa de sobrescrever"},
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
    operation_role = AccessRole.objects.create(code="JOB_OPERATOR_VIEW", name="Operador de filas")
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
        last_error="Falha definitiva de teste.",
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
    task = create_task(actor=admin, unit=unit, title="Tarefa autoatribuída", assignee=someone)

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
        title="Mudança em preparação",
        description="Validar a identidade da origem",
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
            item["title"] = "Um novo título sem identificação do módulo"
            item["url"] = "/manage/um-novo-endereco/"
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


def test_every_grc_pending_type_has_adapter():
    from governance.services.grc_work import PENDING
    from work.adapters import get_adapter

    assert all(get_adapter(source_type) for source_type in PENDING)
