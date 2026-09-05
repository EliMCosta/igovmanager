from unittest.mock import Mock

import pytest
from django.utils import timezone

from core.models import BackgroundJob, JobStatus, Role
from integrations.glpi import GLPIError
from integrations.models import GLPIConnection, GLPIVersion, WebhookEvent, WebhookState

pytestmark = pytest.mark.django_db


@pytest.fixture
def glpi_connection():
    return GLPIConnection.objects.create(
        name="Review", base_url="https://glpi.example", version=GLPIVersion.V10
    )


def test_sync_records_client_initialization_failure(glpi_connection, monkeypatch):
    from integrations import jobs

    monkeypatch.setattr(jobs, "client_for", Mock(side_effect=GLPIError("Credencial recusada")))
    with pytest.raises(GLPIError, match="Credencial"):
        jobs.sync_connection({"connection_id": str(glpi_connection.pk)})
    glpi_connection.refresh_from_db()
    assert glpi_connection.last_error == "Credencial recusada"
    assert glpi_connection.last_sync_at is None


def test_webhook_records_client_initialization_failure(glpi_connection, monkeypatch):
    from integrations import jobs

    event = WebhookEvent.objects.create(
        connection=glpi_connection,
        delivery_id="review",
        payload={"itemtype": "Ticket", "id": 12},
    )
    monkeypatch.setattr(jobs, "client_for", Mock(side_effect=GLPIError("Credencial recusada")))
    with pytest.raises(GLPIError, match="Credencial"):
        jobs.process_webhook({"event_id": str(event.pk)})
    event.refresh_from_db()
    assert event.state == WebhookState.FAILED
    assert event.error == "Credencial recusada"
    assert event.processed_at is not None


def test_sync_pagination_failure_is_recorded_and_client_closed(glpi_connection, monkeypatch):
    from integrations import jobs

    client = Mock()
    client.list.return_value = [{"id": n} for n in range(1, 201)]
    monkeypatch.setattr(jobs, "client_for", lambda _: client)
    monkeypatch.setattr(jobs, "sync_external_item", Mock())
    with pytest.raises(GLPIError, match="não avançou"):
        jobs.sync_connection({"connection_id": str(glpi_connection.pk)})
    glpi_connection.refresh_from_db()
    assert "não avançou" in glpi_connection.last_error
    client.close.assert_called_once()


def test_work_handlers_reconcile_and_deduplicate_deadline_notifications(user_factory):
    from core.models import Notification
    from work.jobs import reconcile_work, work_deadline_alerts
    from work.services import create_task

    owner = user_factory(role=Role.VIEWER)
    task = create_task(actor=owner, assignee=owner, title="Entrega de hoje", due_date=timezone.localdate())
    assert reconcile_work({})["failures"] == 0
    assert work_deadline_alerts({}) == {"sent": 1}
    assert work_deadline_alerts({}) == {"sent": 0}
    notification = Notification.objects.get(title="Prazo de tarefa vence hoje")
    assert str(task.pk) in notification.link
    assert BackgroundJob.objects.filter(unique_key=f"email:{notification.dedup_key}").count() == 1


def test_worker_persists_failure_and_retries_successfully(monkeypatch):
    from core.management.commands.runworker import Command

    handler = Mock(side_effect=[RuntimeError("indisponível"), {"processed": 1}])
    monkeypatch.setattr("core.management.commands.runworker.schedule_periodic_jobs", lambda: None)
    monkeypatch.setattr("core.management.commands.runworker.load_handlers", lambda: None)
    monkeypatch.setattr("core.management.commands.runworker.handlers", {"review.retry": handler})
    job, _ = BackgroundJob.enqueue("review.retry", {"id": 1})
    Command().handle(once=True)
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    assert "indisponível" in job.last_error
    job.run_at = timezone.now()
    job.save()
    Command().handle(once=True)
    job.refresh_from_db()
    assert job.status == JobStatus.SUCCEEDED
    assert job.result == {"processed": 1}
    assert job.attempts == 2
