from __future__ import annotations

from datetime import UTC, timedelta

import pytest
from django.utils import timezone

from core.models import (
    AuditEvent,
    BackgroundJob,
    JobStatus,
    Role,
)
from integrations.models import GLPIConnection, GLPIVersion
from tests.support.jobs import grant_job_operation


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
    claimed.fail(RuntimeError("temporary"))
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
        expired.fail(RuntimeError("Failure of an expired attempt"))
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
def test_job_views_sanitize_payload_result_and_error(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_job_operation(admin)
    connection = GLPIConnection.objects.create(
        name="Sensitive GLPI",
        base_url="https://glpi.example.test",
        version=GLPIVersion.V10,
        app_token="secret-connection",
        user_token="secret-user",
    )
    job = BackgroundJob.objects.create(
        job_type="integration.sensitive",
        payload={
            "connection_id": str(connection.pk),
            "credentials": {"client_secret": "secret-payload"},
        },
        result={"access_token": "secret-result", "processed": 3},
        status=JobStatus.DEAD,
        last_error="Authorization: Bearer secret-error; app token secret-connection",
    )
    client.force_login(admin)

    response = client.get(f"/manage/operation/queue/{job.pk}/")

    assert response.status_code == 200
    body = response.content.decode()
    assert body.count("[protected]") >= 3
    assert "secret-payload" not in body
    assert "secret-result" not in body
    assert "secret-error" not in body
    assert "secret-connection" not in body

    list_response = client.get("/manage/operation/queue/")

    assert list_response.status_code == 200
    list_body = list_response.content.decode()
    assert "[protected]" in list_body
    assert "secret-error" not in list_body
    assert "secret-connection" not in list_body


@pytest.mark.django_db
def test_job_views_mask_process_message_payloads_correlation_keys_and_http_answers(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    grant_job_operation(admin)
    jobs = [
        BackgroundJob.objects.create(job_type="bpms.signal", payload=payload, status=JobStatus.SUCCEEDED)
        for payload in (
            {"kind": "message", "name": "paid", "payload": {"taxpayer": "TAXPAYER-4411"}},
            {"kind": "http", "status": 200, "body": "ANSWER-9021"},
            # An internal send: its correlation key becomes the reference of an instance it may start.
            {"kind": "send", "name": "paid", "correlation": "CASE-3307", "payload": {}},
        )
    ]
    client.force_login(admin)
    masked = [
        {"kind": "message", "name": "paid", "payload": "[protected]"},
        {"kind": "http", "status": 200, "body": "[protected]"},
        {"kind": "send", "name": "paid", "correlation": "[protected]", "payload": "[protected]"},
    ]  # the rest of the job stays readable
    for job, expected in zip(jobs, masked, strict=True):
        response = client.get(f"/manage/operation/queue/{job.pk}/")
        assert response.context["sanitized_payload"] == expected
        page = response.content.decode()
        assert not any(value in page for value in ("TAXPAYER-4411", "ANSWER-9021", "CASE-3307"))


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

    response = client.post(f"/manage/operation/queue/{job.pk}/retry/", {"reason": ""})

    assert response.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.DEAD
    assert not AuditEvent.objects.filter(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk)).exists()


@pytest.mark.django_db
def test_admin_follows_integration_jobs_without_the_rest_of_the_queue(client, user_factory):
    from django.urls import reverse

    admin = user_factory(role=Role.ADMIN)
    BackgroundJob.objects.create(
        job_type="glpi.sync_connection", status=JobStatus.DEAD, last_error="GLPI down"
    )
    BackgroundJob.objects.create(job_type="export.generate", status=JobStatus.DEAD)
    client.force_login(admin)

    response = client.get(reverse("management:job-list"))

    assert response.status_code == 200
    assert [job.job_type for job in response.context["page"]] == ["glpi.sync_connection"]
    # Opening the job still needs the synchronized data grant.
    assert reverse("management:job-detail", args=[response.context["page"][0].pk]) not in (
        response.content.decode()
    )
    integrations = client.get(reverse("management:integration-list")).content.decode()
    assert f"{reverse('management:job-list')}?q=glpi." in integrations
    for name in ("import-list", "export-list", "audit-list"):
        assert client.get(reverse(f"management:{name}")).status_code == 403


@pytest.mark.django_db
def test_renewal_alerts_skip_a_disabled_contracts_module(unit, user_factory):
    from decimal import Decimal

    from core.models import ModuleConfiguration, Notification
    from governance.jobs import renewal_alerts
    from governance.models import Contract, ContractAssignment, ContractInstrument, Supplier

    ModuleConfiguration.objects.create(disabled_keys=["contracts-register"])
    supplier = Supplier.objects.create(legal_name="S")
    contract = Contract.objects.create(number="9", year=2026, object="Subject", supplier=supplier, unit=unit)
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=20),
        value=Decimal("1000"),
    )
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    ContractAssignment.objects.create(contract=contract, role="MANAGER", name="M", user=manager)

    assert renewal_alerts({}) == {"skipped": "contracts disabled"}
    assert not Notification.objects.filter(recipient=manager).exists()


@pytest.mark.django_db
def test_daily_jobs_follow_the_organization_day_and_the_date_starts_midnight(settings):
    """S09-17: the day of the daily keys and the 00:00 of bpms.date_starts are the organization's."""
    from datetime import datetime
    from unittest.mock import patch

    from core.models import GovernanceSettings
    from core.scheduler import schedule_periodic_jobs

    settings.TIME_ZONE = "UTC"
    GovernanceSettings.objects.update_or_create(pk=1, defaults={"time_zone": "America/Sao_Paulo"})
    # 02:00 UTC is still the previous evening in the organization's UTC-3.
    with patch("django.utils.timezone.now", return_value=datetime(2026, 3, 10, 2, 0, tzinfo=UTC)):
        schedule_periodic_jobs()
    for job_type in ("bpms.date_starts", "contract.renewal_alerts", "work.reconcile"):
        assert BackgroundJob.objects.get(job_type=job_type).unique_key.endswith(":2026-03-09")
    assert BackgroundJob.objects.get(job_type="bpms.date_starts").run_at == datetime(
        2026, 3, 9, 3, 0, tzinfo=UTC
    )


@pytest.mark.django_db
def test_scheduler_uses_dedicated_advisory_lock_without_colliding_with_sod(monkeypatch):
    from unittest.mock import MagicMock

    from core import scheduler, sod
    from core.models import SCHEDULER_LOCK

    assert SCHEDULER_LOCK == 734_821_062
    assert SCHEDULER_LOCK != 734_821_049

    scheduler_cursor = MagicMock()
    scheduler_cursor.fetchone.return_value = (False,)
    scheduler_conn = MagicMock(vendor="postgresql")
    scheduler_conn.cursor.return_value.__enter__.return_value = scheduler_cursor
    monkeypatch.setattr(scheduler, "connection", scheduler_conn)

    assert scheduler._schedule_periodic_jobs() == 0
    scheduler_cursor.execute.assert_called_once_with("SELECT pg_try_advisory_xact_lock(%s)", [SCHEDULER_LOCK])

    sod_cursor = MagicMock()
    sod_conn = MagicMock(vendor="postgresql")
    sod_conn.cursor.return_value.__enter__.return_value = sod_cursor
    monkeypatch.setattr(sod, "connection", sod_conn)

    sod.lock_access_changes()
    sod_cursor.execute.assert_called_once_with("SELECT pg_advisory_xact_lock(%s)", [734_821_049])


@pytest.mark.django_db
def test_requeue_and_audit_append_handle_omitted_and_empty_request_id(user_factory):
    from django.core.exceptions import ValidationError

    actor = user_factory(role=Role.ADMIN)
    job = BackgroundJob.objects.create(
        job_type="example.requeue",
        status=JobStatus.DEAD,
        attempts=3,
        max_attempts=3,
        finished_at=timezone.now(),
    )

    job.requeue(actor=actor, reason="Retry with omitted request_id")
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    first_event = AuditEvent.objects.filter(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk)).latest("id")
    assert first_event.request_id is None

    job.status = JobStatus.DEAD
    job.save(update_fields=["status"])
    job.requeue(actor=actor, reason="Retry with empty request_id", request_id="")
    second_event = AuditEvent.objects.filter(action="BACKGROUND_JOB_RETRY", object_id=str(job.pk)).latest(
        "id"
    )
    assert second_event.request_id is None

    empty_event = AuditEvent.append(
        action="MANUAL_CHECK",
        object_type="core.backgroundjob",
        object_id=str(job.pk),
        actor=actor,
        request_id="",
    )
    assert empty_event.request_id is None

    with pytest.raises(ValidationError):
        AuditEvent.append(
            action="MANUAL_CHECK",
            object_type="core.backgroundjob",
            object_id=str(job.pk),
            actor=actor,
            request_id="not-a-uuid",
        )


@pytest.mark.django_db(transaction=True)
def test_audit_append_and_requeue_normalize_uuid_formats_and_preserve_chain(user_factory):
    import uuid

    from core.management.commands.verify_audit import verify_chain

    actor = user_factory(role=Role.ADMIN)
    job = BackgroundJob.objects.create(
        job_type="example.uuid-variants",
        status=JobStatus.DEAD,
        attempts=2,
        max_attempts=2,
        finished_at=timezone.now(),
    )

    variants = [
        "CABDF48B-BDE8-4579-BBFB-CDD4C579A0A0",
        "c6aec3609ca94c2dad865f5ff48a06b6",
        "{94e59b27-c026-414d-b81d-44464c063b27}",
        "urn:uuid:58e233ab-5bf6-4bd8-8c4f-57c91497eb64",
    ]
    for variant in variants:
        event = AuditEvent.append(
            action="UUID_VARIANT_CHECK",
            object_type="core.backgroundjob",
            object_id=str(job.pk),
            actor=actor,
            request_id=variant,
        )
        assert event.request_id == uuid.UUID(variant)

        job.status = JobStatus.DEAD
        job.attempts = 2
        job.save(update_fields=["status", "attempts"])
        job.requeue(actor=actor, reason=f"Variant {variant}", request_id=variant)
        requeue_event = AuditEvent.objects.filter(
            action="BACKGROUND_JOB_RETRY", object_id=str(job.pk)
        ).latest("id")
        assert requeue_event.request_id == uuid.UUID(variant)

    result = verify_chain()
    assert result["status"] == "ok"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("bad_request_id", [123, 0, False, [], "not-a-uuid", "   "])
def test_invalid_request_id_rejected_and_requeue_rolls_back_atomically(user_factory, bad_request_id):
    from django.core.exceptions import ValidationError

    actor = user_factory(role=Role.ADMIN)
    job = BackgroundJob.objects.create(
        job_type="example.atomic-requeue",
        status=JobStatus.DEAD,
        attempts=3,
        max_attempts=3,
        finished_at=timezone.now(),
    )
    events_before = AuditEvent.objects.count()

    with pytest.raises(ValidationError):
        AuditEvent.append(
            action="MANUAL_CHECK",
            object_type="core.backgroundjob",
            object_id=str(job.pk),
            actor=actor,
            request_id=bad_request_id,
        )

    with pytest.raises(ValidationError):
        job.requeue(actor=actor, reason="Bad request id", request_id=bad_request_id)

    job.refresh_from_db()
    assert job.status == JobStatus.DEAD
    assert job.attempts == 3
    assert AuditEvent.objects.count() == events_before


@pytest.mark.django_db(transaction=True)
def test_requeue_rolls_back_status_when_audit_append_fails(user_factory, monkeypatch):
    from django.core.exceptions import ValidationError

    actor = user_factory(role=Role.ADMIN)
    job = BackgroundJob.objects.create(
        job_type="example.atomic-requeue-append-failure",
        status=JobStatus.DEAD,
        attempts=4,
        max_attempts=4,
        finished_at=timezone.now(),
    )

    def failing_append(**kwargs):
        raise ValidationError("Simulated audit append failure")

    monkeypatch.setattr(AuditEvent, "append", classmethod(lambda cls, **kwargs: failing_append(**kwargs)))

    with pytest.raises(ValidationError, match="Simulated audit append failure"):
        job.requeue(actor=actor, reason="Should roll back")

    job.refresh_from_db()
    assert job.status == JobStatus.DEAD
    assert job.attempts == 4
