from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import AuditEvent, BackgroundJob, JobStatus, OrganizationUnit, Role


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
def test_global_admin_can_retry_dead_job_and_action_is_audited(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    job = BackgroundJob.objects.create(
        job_type="example.dead",
        status=JobStatus.DEAD,
        attempts=8,
        max_attempts=8,
        finished_at=timezone.now(),
        last_error="falha",
    )
    client.force_login(admin)
    response = client.post(f"/gestao/fila/{job.pk}/repetir/")
    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    assert job.attempts == 0
    assert job.finished_at is None
    assert AuditEvent.objects.filter(
        action="BACKGROUND_JOB_RETRY", object_id=str(job.pk), actor=admin
    ).exists()
