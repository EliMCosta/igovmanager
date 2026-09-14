from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    JobStatus,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from integrations.models import GLPIConnection, GLPIVersion


def grant_job_operation(user) -> None:
    role = AccessRole.objects.create(code=f"JOB_OPERATOR_{user.pk}", name="Operador da fila")
    role.capabilities.add(
        Capability.objects.get(pk="operation.jobs.read"),
        Capability.objects.get(pk="operation.jobs.execute"),
    )
    RoleAssignment.objects.create(user=user, role=role, unit=None)


@pytest.mark.django_db
def test_job_idempotency_claim_retry_and_recovery(settings):
    first, created = BackgroundJob.enqueue("example", {"value": 1}, unique_key="same")
    second, duplicate_created = BackgroundJob.enqueue("example", {"value": 2}, unique_key="same")
    assert created is True
    assert duplicate_created is False
    assert first.pk == second.pk
    claimed = BackgroundJob.claim("worker-a")
    assert claimed.pk == first.pk
    assert claimed.status == JobStatus.RUNNING
    claimed.fail(RuntimeError("temporário"))
    claimed.refresh_from_db()
    assert claimed.status == JobStatus.RETRY
    claimed.status = JobStatus.RUNNING
    claimed.locked_at = timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    claimed.save()
    assert BackgroundJob.recover_stale() == 1
    claimed.refresh_from_db()
    assert claimed.status == JobStatus.RETRY


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_expired_worker_cannot_overwrite_new_attempt(settings, outcome):
    BackgroundJob.enqueue("example")
    expired = BackgroundJob.claim("worker-a")
    old_lock = timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    BackgroundJob.objects.filter(pk=expired.pk).update(locked_at=old_lock)
    expired.locked_at = old_lock
    assert BackgroundJob.recover_stale() == 1
    replacement = BackgroundJob.claim("worker-b")
    assert replacement.pk == expired.pk
    if outcome == "success":
        expired.succeed({"obsolete": True})
    else:
        expired.fail(RuntimeError("Falha de uma tentativa expirada"))
    replacement.refresh_from_db()
    assert replacement.status == JobStatus.RUNNING
    assert replacement.locked_by == "worker-b"
    assert replacement.result == {}
    replacement.succeed({"processed": 1})
    replacement.refresh_from_db()
    assert replacement.status == JobStatus.SUCCEEDED
    assert replacement.result == {"processed": 1}
    assert replacement.last_error == ""


@pytest.mark.django_db
def test_stale_recovery_exhausts_retry_budget(settings):
    job = BackgroundJob.objects.create(job_type="example", max_attempts=1)
    job = BackgroundJob.claim("worker-a")
    BackgroundJob.objects.filter(pk=job.pk).update(
        locked_at=timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 1)
    )
    assert BackgroundJob.recover_stale() == 1
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD
    assert job.finished_at is not None
    assert BackgroundJob.claim("worker-b") is None


@pytest.mark.django_db
def test_audit_chain_is_append_only_at_model_boundary():
    unit = OrganizationUnit.objects.create(code="AUD", name="Auditoria")
    first = AuditEvent.objects.order_by("id").first()
    unit.name = "Auditoria e Controle"
    unit.save()
    second = AuditEvent.objects.order_by("id").last()
    assert first is not None
    assert second.previous_hash == first.entry_hash
    second.action = "TAMPERED"
    with pytest.raises(ValidationError):
        second.save()
    with pytest.raises(ValidationError):
        second.delete()


@pytest.mark.django_db
def test_job_operator_can_retry_dead_job_and_action_is_audited(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_job_operation(admin)
    job = BackgroundJob.objects.create(
        job_type="example.dead",
        status=JobStatus.DEAD,
        attempts=8,
        max_attempts=8,
        finished_at=timezone.now(),
        last_error="falha",
    )
    client.force_login(admin)
    response = client.post(
        f"/management/queue/{job.pk}/retry/",
        {"reason": "Falha transitória corrigida na origem."},
    )
    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    assert job.attempts == 0
    assert job.finished_at is None
    event = AuditEvent.objects.get(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk), actor=admin)
    assert event.metadata["reason"] == "Falha transitória corrigida na origem."


@pytest.mark.django_db
def test_job_views_sanitize_payload_result_and_error(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_job_operation(admin)
    connection = GLPIConnection.objects.create(
        name="GLPI sensível",
        base_url="https://glpi.example.test",
        version=GLPIVersion.V10,
        app_token="segredo-conexao",
        user_token="segredo-usuario",
    )
    job = BackgroundJob.objects.create(
        job_type="integration.sensitive",
        payload={
            "connection_id": str(connection.pk),
            "credentials": {"client_secret": "segredo-payload"},
        },
        result={"access_token": "segredo-resultado", "processed": 3},
        status=JobStatus.DEAD,
        last_error="Authorization: Bearer segredo-erro; app token segredo-conexao",
    )
    client.force_login(admin)

    response = client.get(f"/management/queue/{job.pk}/")

    assert response.status_code == 200
    body = response.content.decode()
    assert body.count("[protected]") >= 3
    assert "segredo-payload" not in body
    assert "segredo-resultado" not in body
    assert "segredo-erro" not in body
    assert "segredo-conexao" not in body

    list_response = client.get("/management/queue/")

    assert list_response.status_code == 200
    list_body = list_response.content.decode()
    assert "[protected]" in list_body
    assert "segredo-erro" not in list_body
    assert "segredo-conexao" not in list_body


@pytest.mark.django_db
def test_dead_job_retry_requires_justification(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_job_operation(admin)
    job = BackgroundJob.objects.create(
        job_type="example.dead-without-reason",
        status=JobStatus.DEAD,
        attempts=8,
        max_attempts=8,
        finished_at=timezone.now(),
    )
    client.force_login(admin)

    response = client.post(f"/management/queue/{job.pk}/retry/", {"reason": ""})

    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD
    assert not AuditEvent.objects.filter(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk)).exists()
