from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import (
    AuditEvent,
    BackgroundJob,
    JobStatus,
    OrganizationUnit,
    Role,
)
from tests.support.jobs import grant_job_operation


@pytest.mark.django_db
def test_audit_chain_is_append_only_at_model_boundary():
    unit = OrganizationUnit.objects.create(code="AUD", name="Audit")
    # Catalog synchronization can already have audited rows in a migrated DB.
    first = AuditEvent.objects.order_by("id").last()
    assert first.object_id == str(unit.pk) and first.action == "CREATE"
    unit.name = "Audit and Control"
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
        last_error="failure",
    )
    client.force_login(admin)
    response = client.post(
        f"/manage/operation/queue/{job.pk}/retry/",
        {"reason": "Transient failure fixed at the source."},
    )
    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    assert job.attempts == 0
    assert job.finished_at is None
    event = AuditEvent.objects.get(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk), actor=admin)
    assert event.metadata["reason"] == "Transient failure fixed at the source."
