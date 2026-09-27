from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from core.models import BackgroundJob, JobStatus, Role
from governance.services import bpm
from integrations.glpi import GLPIError
from integrations.models import GLPIConnection, GLPIVersion, WebhookEvent, WebhookState
from integrations.release_transport import dispatch_release
from tests.support import bpm as bpm_fixtures
from tests.support import releases as release_fixtures
from tests.support.work import grant_work_management as grant_work_management

actors = bpm_fixtures.actors
process = bpm_fixtures.process
start = bpm_fixtures.start
release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup
release_callback = release_fixtures.callback
release_dispatch = release_fixtures.dispatch
make_change = release_fixtures.make_change
make_policy = release_fixtures.make_policy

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


def test_connection_api_records_client_initialization_failure(
    client, user_factory, glpi_connection, monkeypatch
):
    monkeypatch.setattr(
        "integrations.services.client_for", Mock(side_effect=GLPIError("Credencial recusada"))
    )
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.post(f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/test/")
    assert response.status_code == 400
    glpi_connection.refresh_from_db()
    assert glpi_connection.last_error == "Credencial recusada"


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
    with pytest.raises(GLPIError, match="did not advance"):
        jobs.sync_connection({"connection_id": str(glpi_connection.pk)})
    glpi_connection.refresh_from_db()
    assert "did not advance" in glpi_connection.last_error
    client.close.assert_called_once()


def test_sync_contains_one_bad_record_and_keeps_the_rest(glpi_connection, monkeypatch):
    from integrations import jobs
    from integrations.models import ExternalMapping, SyncState

    client = Mock()
    client.list.side_effect = lambda item_type, **_: [{"id": 1}, {"id": 2}] if item_type == "Computer" else []
    monkeypatch.setattr(jobs, "client_for", lambda _: client)
    monkeypatch.setattr(jobs, "push_unmapped", lambda *args, **kwargs: 0)

    def sync(connection, client, entity_type, item_type, item):
        if item["id"] == 1:
            raise ValueError("period outside the agreement")

    monkeypatch.setattr(jobs, "sync_external_item", sync)
    result = jobs.sync_connection({"connection_id": str(glpi_connection.pk)})
    assert result["processed"] == 1 and result["failed"] == 1
    mapping = ExternalMapping.objects.get(connection=glpi_connection, external_id="1")
    assert mapping.state == SyncState.ERROR and "agreement" in mapping.last_error
    glpi_connection.refresh_from_db()
    assert glpi_connection.last_sync_at and glpi_connection.last_error

    monkeypatch.setattr(jobs, "sync_external_item", Mock(side_effect=ValueError("broken")))
    with pytest.raises(GLPIError):
        jobs.sync_connection({"connection_id": str(glpi_connection.pk)})


def test_work_handlers_reconcile_and_deduplicate_deadline_notifications(user_factory):
    from core.models import Notification
    from work.jobs import reconcile_work, work_deadline_alerts
    from work.services import create_task

    owner = user_factory(role=Role.VIEWER)
    grant_work_management(owner)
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


def test_release_scheduling_failure_keeps_daily_jobs_and_worker_running(monkeypatch):
    from core.management.commands.runworker import Command

    handler = Mock(return_value={})
    monkeypatch.setattr(
        "governance.services.releases.schedule_releases", Mock(side_effect=RuntimeError("bug"))
    )
    monkeypatch.setattr("core.management.commands.runworker.load_handlers", lambda: None)
    monkeypatch.setattr("core.management.commands.runworker.handlers", {"review.retry": handler})
    job, _ = BackgroundJob.enqueue("review.retry", {"id": 1}, priority=1)
    Command().handle(once=True)
    assert BackgroundJob.objects.filter(job_type="work.reconcile").exists()
    job.refresh_from_db()
    assert job.status == JobStatus.SUCCEEDED

    monkeypatch.setattr(
        "core.management.commands.runworker.schedule_periodic_jobs", Mock(side_effect=RuntimeError("bug"))
    )
    job, _ = BackgroundJob.enqueue("review.retry", {"id": 2}, priority=1)
    Command().handle(once=True)
    job.refresh_from_db()
    assert job.status == JobStatus.SUCCEEDED


def test_worker_survives_database_failure_while_recording_handler_error(monkeypatch):
    from django.db import OperationalError

    from core.management.commands import runworker

    broken_job = Mock(
        spec=BackgroundJob,
        id=1,
        pk=1,
        job_type="review.retry",
        payload={},
        trace_context={},
        actor_id=None,
        request_id=None,
        attempts=1,
    )
    broken_job.fail.side_effect = OperationalError("Banco indisponível")
    next_job = Mock(
        spec=BackgroundJob,
        id=2,
        pk=2,
        job_type="review.retry",
        payload={},
        trace_context={},
        actor_id=None,
        request_id=None,
        attempts=1,
    )
    handler = Mock(side_effect=[RuntimeError("Falha de integração"), {"processed": 1}])
    monkeypatch.setattr(runworker, "load_handlers", lambda: None)
    monkeypatch.setattr(runworker, "schedule_periodic_jobs", lambda: None)
    monkeypatch.setattr(runworker, "handlers", {"review.retry": handler})
    monkeypatch.setattr(BackgroundJob, "recover_stale", Mock())
    monkeypatch.setattr(BackgroundJob, "claim", Mock(side_effect=[broken_job, next_job]))
    close_connections = Mock()
    monkeypatch.setattr(runworker, "close_old_connections", close_connections)
    stop = {}
    monkeypatch.setattr(runworker.signal, "signal", lambda sig, callback: stop.update(callback=callback))
    next_job.succeed.side_effect = lambda result: stop["callback"]()

    runworker.Command().handle(once=False)

    close_connections.assert_called_once_with()
    next_job.succeed.assert_called_once_with({"processed": 1})


def test_email_without_confirmed_delivery_is_failed_and_can_be_retried(user_factory, monkeypatch):
    from core.models import EmailState, Notification
    from governance import jobs

    recipient = user_factory()
    recipient.email = "recipient@example.org"
    recipient.save(update_fields=["email"])
    notification = Notification.objects.create(
        recipient=recipient, dedup_key="email-delivery", title="Aviso", message="Mensagem"
    )
    send = Mock(side_effect=[0, 1])
    monkeypatch.setattr(jobs, "send_mail", send)
    payload = {"notification_id": str(notification.pk)}
    with pytest.raises(RuntimeError, match="did not confirm"):
        jobs.send_notification_email(payload)
    notification.refresh_from_db()
    assert notification.email_state == EmailState.FAILED
    assert notification.email_error

    assert jobs.send_notification_email(payload) == {"sent": 1}
    notification.refresh_from_db()
    assert notification.email_state == EmailState.SENT
    assert notification.email_error == ""
    assert jobs.send_notification_email(payload) == {"already_sent": True}
    assert send.call_count == 2


def test_email_links_resolve_against_public_url(user_factory, mailoutbox, settings):
    from core.models import Notification
    from governance import jobs

    settings.GOVTIC_PUBLIC_URL = "https://govtic.example"
    recipient = user_factory()
    recipient.email = "recipient@example.org"
    recipient.save(update_fields=["email"])
    for key, link in [("relative", "/manage/operation/queue/"), ("absolute", "https://other.example/x")]:
        notification = Notification.objects.create(
            recipient=recipient, dedup_key=f"email-link-{key}", title="Aviso", message="Mensagem", link=link
        )
        jobs.send_notification_email({"notification_id": str(notification.pk)})
    assert "\n\nhttps://govtic.example/manage/operation/queue/\n\n" in mailoutbox[0].body
    assert "\n\nhttps://other.example/x\n\n" in mailoutbox[1].body
    assert mailoutbox[0].body.endswith("\nhttps://govtic.example/manage/notifications/")


def test_email_subject_gets_organization_prefix_and_body_gets_footer(user_factory, mailoutbox, settings):
    from core.localization import organization_settings
    from core.models import Notification
    from governance import jobs

    settings.GOVTIC_PUBLIC_URL = "https://govtic.example"
    profile = organization_settings()
    # organization_name is required by full_clean(); bypass it to cover the
    # defensive "unset" fallback in send_notification_email.
    type(profile).objects.filter(pk=profile.pk).update(organization_name="")
    recipient = user_factory()
    recipient.email = "recipient@example.org"
    recipient.save(update_fields=["email"])
    notification = Notification.objects.create(
        recipient=recipient, dedup_key="email-footer", title="Aviso", message="Mensagem"
    )

    jobs.send_notification_email({"notification_id": str(notification.pk)})

    sent = mailoutbox[0]
    assert sent.subject == "[GovTIC] Aviso"
    assert "Você recebeu esta mensagem por causa do seu papel em GovTIC." in sent.body
    assert sent.body.endswith("\nhttps://govtic.example/manage/notifications/")


def test_email_subject_prefix_uses_configured_organization_name(user_factory, mailoutbox, settings):
    from core.localization import organization_settings
    from core.models import Notification
    from governance import jobs

    settings.GOVTIC_PUBLIC_URL = "https://govtic.example"
    profile = organization_settings()
    profile.organization_name = "Prefeitura Exemplo"
    profile.save(update_fields=["organization_name"])
    recipient = user_factory()
    recipient.email = "recipient@example.org"
    recipient.save(update_fields=["email"])
    notification = Notification.objects.create(
        recipient=recipient, dedup_key="email-footer-org-name", title="Aviso", message="Mensagem"
    )

    jobs.send_notification_email({"notification_id": str(notification.pk)})

    sent = mailoutbox[0]
    assert sent.subject == "[Prefeitura Exemplo] Aviso"
    assert "Você recebeu esta mensagem por causa do seu papel em Prefeitura Exemplo." in sent.body


def test_email_queued_before_user_deactivation_is_skipped(user_factory, monkeypatch):
    from core.models import EmailState, Notification
    from governance import jobs

    recipient = user_factory()
    recipient.email = "former-user@example.org"
    recipient.save(update_fields=["email"])
    notification = Notification.objects.create(
        recipient=recipient, dedup_key="inactive-email", title="Aviso", message="Mensagem"
    )
    recipient.is_active = False
    recipient.save(update_fields=["is_active"])
    send = Mock()
    monkeypatch.setattr(jobs, "send_mail", send)

    assert jobs.send_notification_email({"notification_id": str(notification.pk)}) == {"skipped": True}
    notification.refresh_from_db()
    assert notification.email_state == EmailState.SKIPPED
    send.assert_not_called()


def test_reconcile_closes_stale_tasks_even_when_another_key_fails(monkeypatch):
    from work import reconciliation
    from work.jobs import reconcile_work
    from work.models import Task

    def dead(name):
        return BackgroundJob.objects.create(job_type=name, status=JobStatus.DEAD, last_error="boom")

    kept, resolved = dead("demo.kept"), dead("demo.resolved")
    reconciliation.reconcile_operational_tasks()
    tasks = {task.source_object_id: task for task in Task.objects.filter(source_type="operation")}
    BackgroundJob.objects.filter(pk=resolved.pk).update(status=JobStatus.SUCCEEDED)
    real_upsert = reconciliation.upsert_source_task

    def flaky(spec):
        if spec.source_object_id == str(kept.pk):
            raise RuntimeError("source unavailable")
        return real_upsert(spec)

    monkeypatch.setattr(reconciliation, "upsert_source_task", flaky)
    result = reconcile_work({})
    assert result["failures"] == 1 and result["closed"] >= 1
    assert Task.objects.get(pk=tasks[str(resolved.pk)].pk).is_terminal
    assert not Task.objects.get(pk=tasks[str(kept.pk)].pk).is_terminal


def test_source_save_survives_sync_failure_and_queues_a_retry(monkeypatch):
    from work import reconciliation

    monkeypatch.setattr(reconciliation, "upsert_source_task", Mock(side_effect=RuntimeError("down")))
    job = BackgroundJob.objects.create(job_type="demo.failed", status=JobStatus.DEAD, last_error="boom")
    assert BackgroundJob.objects.filter(pk=job.pk, status=JobStatus.DEAD).exists()
    assert BackgroundJob.objects.filter(
        job_type="work.reconcile", unique_key__startswith="work-reconcile:retry:"
    ).exists()


def _failed_deploy_under_rollback_policy(s, unit):
    from governance.services.releases import approve_release, start_execution
    from governance.services.service_management import authorize_standard

    policy = make_policy(s, unit, mode="AUTOMATIC", automatic_rollback=True)
    change = make_change(
        s,
        unit,
        operational_class="STANDARD",
        policy=policy,
        precondition_evidence="Backup",
        test_evidence="OK",
    )
    s["stage"].change = change
    s["stage"].save()
    authorize_standard(actor=s["actor"], change=change)
    approve_release(actor=s["actor"], release=s["release"])
    deployment = release_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    release_callback(deployment, status="FAILED", failed=s["service"].target_key)
    return policy, deployment


def test_policy_rollback_job_reverses_failed_deployment(release_setup, unit):
    from core.jobs import handlers, load_handlers
    from governance.release_models import ReleaseEvent
    from integrations.release_models import ReleaseExecution

    s = release_setup
    policy, deployment = _failed_deploy_under_rollback_policy(s, unit)
    job = BackgroundJob.objects.get(job_type="service_management.rollback")
    assert job.payload == {"execution_id": str(deployment.pk)}
    load_handlers()
    result = handlers[job.job_type](job.payload)
    rollback = ReleaseExecution.objects.get(pk=result["execution_id"])
    assert (rollback.action, rollback.state, rollback.requested_by) == ("ROLLBACK", "QUEUED", s["actor"])
    assert rollback.bindings["automatic_policy"] == str(policy.pk)
    assert ReleaseEvent.objects.filter(stage=s["stage"], action="ROLLBACK", actor=s["actor"]).exists()
    # A redelivered job does not start a second rollback.
    assert handlers[job.job_type](job.payload) == {"state": "RUNNING"}
    release_callback(release_dispatch(rollback))
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"


def test_revoked_policy_refuses_queued_and_new_automatic_rollbacks(release_setup, unit):
    from django.core.exceptions import ValidationError

    from core.models import AuditEvent
    from governance.jobs import service_management_rollback
    from governance.services.service_management import revoke_policy
    from integrations.release_models import ReleaseExecution

    s = release_setup
    policy, deployment = _failed_deploy_under_rollback_policy(s, unit)
    rollback = ReleaseExecution.objects.get(
        pk=service_management_rollback({"execution_id": str(deployment.pk)})["execution_id"]
    )
    revoke_policy(actor=s["reviewer"], record=policy, notes="Suspensa")
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request") as post,
    ):
        dispatch_release({"execution_id": str(rollback.pk)})
    post.assert_not_called()
    rollback.refresh_from_db()
    s["stage"].refresh_from_db()
    assert rollback.state == "CANCELLED"
    assert rollback.error and rollback.error == s["stage"].blocker
    assert s["stage"].state == "FAILED"
    assert AuditEvent.objects.filter(action="RELEASE_BLOCKED", object_id=str(s["release"].pk)).exists()
    with pytest.raises(ValidationError):
        service_management_rollback({"execution_id": str(deployment.pk)})
    assert not s["stage"].executions.filter(action="ROLLBACK").exclude(pk=rollback.pk).exists()


def test_scheduler_enqueues_each_periodic_key_once_with_a_registered_handler():
    from datetime import timedelta

    from core.jobs import handlers, load_handlers
    from core.scheduler import schedule_periodic_jobs

    GLPIConnection.objects.create(name="Agenda", base_url="https://glpi.example", version=GLPIVersion.V10)
    first = schedule_periodic_jobs()
    assert schedule_periodic_jobs() == 0
    job_types = list(BackgroundJob.objects.values_list("job_type", flat=True))
    assert first == len(job_types) == len(set(job_types))
    load_handlers()
    # schedule_releases enqueues release.dispatch through start_execution.
    assert set(job_types) | {"release.dispatch"} <= set(handlers)

    tomorrow = timezone.now() + timedelta(days=1)
    with patch("django.utils.timezone.now", return_value=tomorrow):
        # The GLPI sync is still pending and the OKR reminder is weekly.
        assert schedule_periodic_jobs() == first - 2 + (timezone.localdate().weekday() == 0)


def test_failed_export_records_error_refuses_download_and_recovers_on_retry(
    client, user_factory, monkeypatch
):
    from django.urls import reverse

    from core.management.commands import runworker
    from governance.models import ExportFormat, ExportStatus
    from governance.services.exports import request_export

    user = user_factory(role=Role.CONTRACT_MANAGER)
    export, job = request_export(actor=user, format=ExportFormat.PDF)
    monkeypatch.setattr(runworker, "schedule_periodic_jobs", lambda: None)
    monkeypatch.setattr(
        "governance.services.exports._pdf", Mock(side_effect=RuntimeError("Falha ao renderizar"))
    )
    runworker.Command().handle(once=True)
    export.refresh_from_db()
    job.refresh_from_db()
    assert (export.status, export.error, export.content) == (ExportStatus.FAILED, "Falha ao renderizar", None)
    assert job.status == JobStatus.RETRY
    client.force_login(user)
    download = reverse("management:export-download", args=[export.pk])
    assert client.get(download).status_code == 404

    monkeypatch.setattr("governance.services.exports._pdf", lambda rows, scope_label="": b"%PDF-stub")
    BackgroundJob.objects.filter(pk=job.pk).update(run_at=timezone.now())
    runworker.Command().handle(once=True)
    export.refresh_from_db()
    assert (export.status, export.error) == (ExportStatus.READY, "")
    response = client.get(download)
    assert response.status_code == 200
    assert response.content == b"%PDF-stub"


def test_derived_model_revision_keeps_element_context(actors, process):
    from django.core.exceptions import ValidationError

    from core.models import AuditEvent

    author = actors[0]
    cycle = start(author, process)
    source = cycle.revisions.get()
    row = bpm.refer(author, cycle, kind="task", reason="Implementação", create=True)
    bpm.link_element(author, source, "Task_1", row)
    with pytest.raises(ValidationError):
        bpm.create_revision(author, cycle, "TO_BE")
    assert cycle.revisions.count() == 1

    source.refresh_from_db()
    derived = bpm.create_revision(author, cycle, "AS_IS", parent=source)
    assert (derived.parent, derived.xml, derived.digest) == (source, source.xml, source.digest)
    assert list(derived.element_references.values_list("element_id", "delivery")) == [("Task_1", row.pk)]
    assert AuditEvent.objects.filter(
        action="WORKFLOW_BPM_MODEL_CREATED", object_id=str(cycle.pk), metadata__revision=str(derived.pk)
    ).exists()


def test_unlink_element_requires_current_version_and_frees_the_element(actors, process):
    from django.core.exceptions import ValidationError

    from core.models import AuditEvent

    author = actors[0]
    cycle = start(author, process)
    revision = cycle.revisions.get()
    row = bpm.refer(author, cycle, kind="task", reason="Implementação", create=True)
    reference = bpm.link_element(author, revision, "Task_1", row)
    revision.refresh_from_db()
    with pytest.raises(ValidationError):
        bpm.unlink_element(author, revision, reference.pk, revision.version - 1)
    assert revision.element_references.exists()

    bpm.unlink_element(author, revision, reference.pk, revision.version)
    revision.refresh_from_db()
    assert not revision.element_references.exists()
    assert AuditEvent.objects.filter(
        action="WORKFLOW_BPM_ELEMENT_UNLINKED",
        object_id=str(revision.pk),
        metadata__reference=str(reference.pk),
    ).exists()
    # Without the context link the activity can leave the diagram.
    bpm.save_revision(
        author, revision, xml=revision.xml.replace("Task_1", "Task_2"), version=revision.version
    )
