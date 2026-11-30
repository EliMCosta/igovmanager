from __future__ import annotations

import io
import json
import logging
import tarfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import override_settings
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from core.audit import audit_actor_id, redact
from core.logging import JsonFormatter
from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent, BackgroundJob, OrganizationUnit
from core.telemetry import SafeSpanExporter, job_context, validate_configuration
from core.worker_health import check_heartbeat, write_heartbeat
from deploy.operations import Operations, atomic_json, checksum, validate_bundle
from deploy.restore_media import publish, stage, validate


def test_health_bypasses_authentication_database_and_ssl_redirect(client):
    with (
        override_settings(SECURE_SSL_REDIRECT=True),
        patch("core.health.connection.cursor", side_effect=DatabaseError("secret database detail")),
    ):
        response = client.get("/account/live/")
        assert response.status_code == 200
        for url in ("/account/ready/", "/account/health/"):
            response = client.get(url)
            assert response.status_code == 503
            assert response.json() == {"status": "unavailable"}
            assert response["Cache-Control"] == "no-store"
        assert client.post("/account/live/").status_code == 405


def test_structured_logs_exclude_free_form_secrets_and_exception_messages():
    record = logging.LogRecord(
        "httpx",
        logging.ERROR,
        __file__,
        10,
        "secret=%s",
        ("private-document-content",),
        (ValueError, ValueError("hidden password"), None),
    )
    result = JsonFormatter().format(record)
    assert "private-document-content" not in result
    assert "hidden password" not in result
    assert json.loads(result)["exception_type"] == "ValueError"


def test_span_exporter_drops_sensitive_attributes_names_and_events():
    sink = Mock()
    sink.export.return_value = SpanExportResult.SUCCESS
    provider = TracerProvider(resource=Resource.create({}))
    provider.add_span_processor(SimpleSpanProcessor(SafeSpanExporter(sink)))
    with provider.get_tracer("opentelemetry.instrumentation.psycopg").start_as_current_span(
        "SELECT private_data"
    ) as span:
        span.set_attribute("db.statement", "SELECT secret")
        span.set_attribute("url.full", "https://example.org/?token=secret")
        span.set_attribute("http.request.method", "GET")
        span.add_event("exception", {"exception.message": "private-document"})
    exported = sink.export.call_args.args[0][0]
    assert exported.name == "database.query"
    assert dict(exported.attributes) == {"http.request.method": "GET"}
    assert not exported.events
    provider.shutdown()


def test_telemetry_rejects_insecure_or_invalid_configuration(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://backend.example")
    with pytest.raises(ImproperlyConfigured, match="HTTPS"):
        validate_configuration()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://backend.example")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "1.5")
    with pytest.raises(ImproperlyConfigured, match="ratio"):
        validate_configuration()
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.1")
    validate_configuration()


def test_worker_heartbeat_detects_dead_or_stale_worker(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat.json"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(path))
    assert not check_heartbeat()
    write_heartbeat()
    assert check_heartbeat()
    data = json.loads(path.read_text())
    data["timestamp"] = 1
    path.write_text(json.dumps(data))
    assert not check_heartbeat()


@pytest.mark.django_db
def test_normal_and_bulk_writes_rollback_when_audit_fails():
    unit = OrganizationUnit.objects.create(code="ATOMIC", name="Before")
    with patch.object(AuditEvent, "append", side_effect=RuntimeError("audit unavailable")):
        with pytest.raises(RuntimeError):
            unit.name = "After"
            unit.save()
        unit.refresh_from_db()
        assert unit.name == "Before"
        with pytest.raises(RuntimeError):
            OrganizationUnit.objects.filter(pk=unit.pk).update(name="Bulk")
        unit.refresh_from_db()
        assert unit.name == "Before"
        with pytest.raises(RuntimeError):
            OrganizationUnit.objects.bulk_create([OrganizationUnit(code="ROLLBACK", name="Test")])
        assert not OrganizationUnit.objects.filter(code="ROLLBACK").exists()


@pytest.mark.django_db
def test_bulk_updates_users_and_redaction_are_audited():
    user = get_user_model().objects.create_user(username="audit-user", password="secret")
    get_user_model().objects.filter(pk=user.pk).update(is_staff=True)
    event = AuditEvent.objects.filter(
        object_type="auth.user", object_id=str(user.pk), action="UPDATE"
    ).latest("id")
    assert event.before["is_staff"] is False
    assert event.after["is_staff"] is True
    assert "secret" not in json.dumps(event.after)
    assert redact({"nested": [{"Authorization": "secret", "body": {"content": "private"}}]})["nested"][0][
        "body"
    ]["content"].startswith("<protected:")
    assert verify_chain()["status"] == "ok"


@pytest.mark.django_db
def test_audit_checkpoint_detects_wrong_hash_or_missing_tail():
    event = AuditEvent.append(action="TEST", object_type="test")
    assert verify_chain(expected_id=event.pk, expected_hash=event.entry_hash)["head_id"] == event.pk
    with pytest.raises(CommandError, match="mismatch"):
        verify_chain(expected_id=event.pk, expected_hash="0" * 64)
    with pytest.raises(CommandError, match="missing"):
        verify_chain(expected_id=event.pk + 1, expected_hash="0" * 64)


@pytest.mark.django_db
def test_job_context_is_separate_and_restores_actor(user_factory):
    actor = user_factory()
    token = audit_actor_id.set(actor.pk)
    try:
        with patch(
            "core.telemetry.capture_context",
            return_value={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-01"},
        ):
            job, created = BackgroundJob.enqueue("test.context", {"data": 1})
        assert created and job.actor_id == actor.pk
        assert job.payload == {"data": 1}
        assert job.trace_context["traceparent"]
    finally:
        audit_actor_id.reset(token)
    with job_context(job):
        OrganizationUnit.objects.create(code="WORKER-AUDIT", name="Worker")
    event = AuditEvent.objects.filter(object_type="core.organizationunit").latest("id")
    assert event.actor_id == actor.pk and event.source == "WORKER"
    assert audit_actor_id.get() is None


@pytest.mark.django_db
def test_job_span_continues_the_enqueuing_request_trace():
    provider = TracerProvider(resource=Resource.create({}))
    sink = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(sink))
    tracer = provider.get_tracer("test.request")
    try:
        with tracer.start_as_current_span("request") as request_span:
            job, _ = BackgroundJob.enqueue("test.propagation", {"private": "payload"})
            parent = request_span.get_span_context()
        with patch("core.telemetry.trace.get_tracer", return_value=tracer), job_context(job) as job_span:
            assert job_span.get_span_context().trace_id == parent.trace_id
        exported = sink.get_finished_spans()[-1]
        assert exported.parent.span_id == parent.span_id
        assert "private" not in job.trace_context
    finally:
        provider.shutdown()


def test_media_staging_does_not_replace_existing_files(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    (root / "old").write_text("original")
    archive = tmp_path / "media.tar"
    with tarfile.open(archive, "w") as tar:
        info = tarfile.TarInfo("new")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"new"))
    staged = stage(archive, root)
    assert (root / "old").read_text() == "original"
    assert (staged / "new").read_text() == "new"
    publish(staged, root)
    assert not (root / "old").exists()
    assert (root / "new").read_text() == "new"


def test_media_insufficient_space_fails_before_staging(tmp_path):
    archive = tmp_path / "media.tar"
    with tarfile.open(archive, "w"):
        pass
    with (
        patch("deploy.restore_media.shutil.disk_usage", return_value=Mock(free=0)),
        pytest.raises(ValueError, match="Insufficient"),
    ):
        validate(archive, tmp_path)


def bundle(tmp_path):
    for name in ("database.dump", "private-media.tar", "configuration.tar"):
        (tmp_path / name).write_bytes(b"data")
    manifest = {
        "format": "govtic-backup-v3",
        "image": "registry/govtic@sha256:" + "a" * 64,
        "checksums": {
            name: checksum(tmp_path / name)
            for name in ("database.dump", "private-media.tar", "configuration.tar")
        },
    }
    atomic_json(tmp_path / "MANIFEST.json", manifest)
    return manifest


def test_backup_checksums_reject_corruption_and_unsafe_member_set(tmp_path):
    bundle(tmp_path)
    assert validate_bundle(tmp_path)["format"] == "govtic-backup-v3"
    (tmp_path / "database.dump").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        validate_bundle(tmp_path)


def test_s3_media_bundle_omits_media_archive_only_when_declared(tmp_path):
    manifest = bundle(tmp_path)
    (tmp_path / "private-media.tar").unlink()
    with pytest.raises(ValueError, match="unexpected backup members"):
        validate_bundle(tmp_path)
    del manifest["checksums"]["private-media.tar"]
    atomic_json(tmp_path / "MANIFEST.json", {**manifest, "media_storage": "s3"})
    assert validate_bundle(tmp_path)["media_storage"] == "s3"


def test_maintenance_lock_rejects_concurrent_operation(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=isolated-test\n")
    env_file.chmod(0o600)
    first = Operations(env_file)
    second = Operations(env_file)
    with first.lock(), pytest.raises(RuntimeError, match="Another"):
        with second.lock():
            pass


def test_restore_requires_exact_project_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.delenv("CONFIRM_RESTORE", raising=False)
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=recovery\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    with pytest.raises(ValueError, match="exact target"):
        ops.restore("a" * 64)


@pytest.mark.parametrize("failure", ["validate", "database", "publish"])
def test_restore_failure_never_restarts_inconsistent_data(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=recovery\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    ops.env["CONFIRM_RESTORE"] = "recovery"
    data = tmp_path / "data"
    data.mkdir()
    manifest = bundle(data)
    manifest.update(
        postgres_version=150000, database_bytes=1, migrations=[], audit={"head_id": 0, "head_hash": ""}
    )
    ops.image = manifest["image"]
    ops.load = Mock(return_value=(data, manifest))
    ops.run = Mock(return_value=b"[]")
    ops.psql = Mock(return_value="150000")
    ops.compose = Mock(return_value=b"999999999")
    ops.stop = Mock()
    ops.start = Mock()
    ops.restore_database = Mock()

    def app(*args, **kwargs):
        if failure == "validate" and "--validate" in args:
            raise ValueError("Unsafe media")
        if failure == "publish" and "--publish" in args:
            raise OSError("Media write failed")
        return b"/app/private-media/.restore-test"

    ops.app = Mock(side_effect=app)
    if failure == "database":
        ops.restore_database.side_effect = RuntimeError("Database restore failed")
    with pytest.raises((ValueError, RuntimeError, OSError)):
        ops.restore(str(data))
    ops.start.assert_not_called()
    assert ops.stop.call_count == (0 if failure == "validate" else 1)
    if failure == "publish":
        ops.restore_database.assert_called_once()


def test_failed_restore_keeps_the_images_a_retried_rollback_needs(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=recovery\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    ops.env["CONFIRM_RESTORE"] = "recovery"
    data = tmp_path / "data"
    data.mkdir()
    manifest = bundle(data)
    manifest.update(postgres_version=150000, database_bytes=1, media_storage="s3")
    ops.media_storage = "s3"
    ops.image = manifest["image"]
    atomic_json(
        ops.state,
        {
            "status": "upgrade_in_progress",
            "previous_image": ops.image,
            "candidate_image": "c",
            "set": str(data),
        },
    )
    ops.load = Mock(return_value=(data, manifest))
    ops.run = Mock(return_value=b"[]")
    ops.psql = Mock(return_value="150000")
    ops.compose = Mock(return_value=b"999999999")
    ops.stop = Mock()
    ops.restore_database = Mock(side_effect=RuntimeError("Database restore failed"))
    with pytest.raises(RuntimeError):
        ops.restore(str(data))
    state = json.loads(ops.state.read_text())
    assert state["status"] == "restore_in_progress"
    assert (state["previous_image"], state["candidate_image"]) == (ops.image, "c")


def test_failed_upgrade_keeps_recovery_point_and_does_not_start_services(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=upgrade-test\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    previous = "registry/govtic@sha256:" + "a" * 64
    candidate = "registry/govtic@sha256:" + "b" * 64
    ops.image = previous
    ops.run = Mock()
    ops.psql = Mock(return_value="")
    ops.backup = Mock(return_value="/backups/rollback/set")
    ops.start = Mock()

    def app(*args, **kwargs):
        if "migrate" in args:
            raise RuntimeError("Failed candidate migration")

    ops.app = Mock(side_effect=app)
    with pytest.raises(RuntimeError, match="candidate migration"):
        ops.upgrade(candidate)
    ops.backup.assert_called_once_with(resume=False, rollback=True)
    ops.start.assert_not_called()
    state = json.loads(ops.state.read_text())
    assert state["previous_image"] == previous
    assert state["set"] == "/backups/rollback/set"
    assert "GOVTIC_IMAGE" not in env_file.read_text()


def test_upgrade_refuses_database_from_before_migration_consolidation(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=upgrade-test\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    ops.image = "registry/govtic@sha256:" + "a" * 64
    ops.run = Mock()
    ops.psql = Mock(return_value="1")
    ops.backup = Mock()
    ops.app = Mock()
    with pytest.raises(ValueError, match="Fresh install required"):
        ops.upgrade("registry/govtic@sha256:" + "b" * 64)
    ops.backup.assert_not_called()
    ops.app.assert_not_called()


def backup_operations(tmp_path, monkeypatch, project, *, fail_dump=False):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text(f"COMPOSE_PROJECT_NAME={project}\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    ops.image = "registry/govtic@sha256:" + "a" * 64
    ops.preflight = Mock()
    ops.running = Mock(return_value=["web"])
    ops.inspect = Mock(return_value=None)
    ops.configuration = lambda destination: destination.write_bytes(b"configuration")
    ops.stop = Mock()
    ops.start = Mock()
    ops.app = Mock(return_value=b'{"head_id": 0, "head_hash": ""}')
    ops.psql = lambda query: "[]" if "json_agg" in query else "150000"

    def compose(*args, **kwargs):
        if fail_dump and "pg_dump" in args:
            raise RuntimeError("Dump failed")
        if "media-init" in args:
            return b""
        kwargs["output"].write(b"captured data")

    ops.compose = Mock(side_effect=compose)
    return ops


def test_failed_capture_resumes_services_and_leaves_no_set(tmp_path, monkeypatch):
    ops = backup_operations(tmp_path, monkeypatch, "capture-test", fail_dump=True)
    with pytest.raises(RuntimeError, match="Dump failed"):
        ops.backup()
    ops.start.assert_called_once_with(["web"])
    assert not (ops.directory / "capture-test-backup-status.json").exists()
    assert list(ops.directory.iterdir()) == []


def test_backup_publishes_sealed_sets_and_keeps_rollback_points(tmp_path, monkeypatch):
    ops = backup_operations(tmp_path, monkeypatch, "publish-test")
    rollback = ops.backup(rollback=True)
    # Rollback captures must not reset the scheduled-backup freshness status file.
    assert not (ops.directory / "publish-test-backup-status.json").exists()
    published = [ops.backup() for _ in range(3)]
    sets = sorted((ops.directory / "sets").iterdir())
    assert [str(path) for path in sets] == published[1:]
    for path in sets:
        validate_bundle(path)
    assert [str(path) for path in (ops.directory / "rollback").iterdir()] == [rollback]
    assert not list(ops.directory.glob(".partial-*"))
    status = json.loads((ops.directory / "publish-test-backup-status.json").read_text())
    assert status["set"] == published[-1]
    # A subsequent rollback capture preserves the existing scheduled-backup status.
    ops.backup(rollback=True)
    status_after_rollback = json.loads((ops.directory / "publish-test-backup-status.json").read_text())
    assert status_after_rollback == status
    dump = next(call.args for call in ops.compose.call_args_list if "pg_dump" in call.args)
    assert "-Z0" in dump
    archive = next(index for index, call in enumerate(ops.compose.call_args_list) if "tar" in call.args)
    assert ops.compose.call_args_list[archive - 1].args == ("run", "--rm", "--no-deps", "-T", "media-init")


def test_monitor_skips_disk_ratio_for_stopped_containers_but_reports_zero_for_running_df_failure(
    tmp_path, monkeypatch
):
    from deploy import monitor

    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "mon-backups"))
    env_file = tmp_path / "mon.env"
    env_file.write_text(
        "COMPOSE_PROJECT_NAME=monproj\n"
        "OTEL_SDK_DISABLED=false\n"
        "GOVTIC_PUBLIC_URL=https://portal.example.gov.br\n"
        "GOVTIC_IMAGE=registry.example/govtic@sha256:" + "b" * 64 + "\n"
    )
    env_file.chmod(0o600)
    monkeypatch.setenv("GOVTIC_ENV_FILE", str(env_file))

    recorded: dict[str, float] = {}

    class FakeGauge:
        def __init__(self, name):
            self.name = name

        def set(self, value, attrs=None):
            if self.name == "govtic.volume.free_ratio" and attrs:
                recorded[attrs["volume.name"]] = value

    class FakeMeter:
        def create_gauge(self, name, **_kwargs):
            return FakeGauge(name)

    class DummyClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, _url):
            return Mock(status_code=200, json=lambda: {"status": "ok"})

    def fake_compose(self, *args, **_kwargs):
        service = args[2]
        if service == "postgres":
            return b"Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 1000 200 800 20% /var/lib/postgresql/data\n"
        raise RuntimeError(f"{service} exec failed")

    def fake_inspect(self, service):
        # web is stopped (maintenance); proxy is running but df failed.
        return {"State": {"Running": service == "proxy"}}

    import os

    saved_env = os.environ.copy()
    try:
        with (
            patch("deploy.monitor.initialize"),
            patch("deploy.monitor.shutdown"),
            patch("deploy.monitor.metrics.get_meter", return_value=FakeMeter()),
            patch("deploy.monitor.httpx.Client", DummyClient),
            patch("deploy.monitor.socket.create_connection", side_effect=OSError("offline")),
            patch.object(Operations, "compose", fake_compose),
            patch.object(Operations, "inspect", fake_inspect),
        ):
            monitor.main()
    finally:
        os.environ.clear()
        os.environ.update(saved_env)

    assert "backups" in recorded
    assert recorded["data"] == pytest.approx(0.8)
    assert "private-media" not in recorded
    assert "staticfiles" not in recorded
    assert recorded["govtic"] == 0


@pytest.mark.parametrize("actual_image", ["selected-image", "stale-image"])
def test_start_recreates_containers_and_verifies_selected_image_before_ingress(
    tmp_path, monkeypatch, actual_image
):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=image-test\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    ops.env["GOVTIC_IMAGE"] = "registry/govtic@sha256:" + "a" * 64

    def assert_legacy_configuration(*args):
        assert "--profile" in ops.compose_command() and "legacy" in ops.compose_command()
        assert ops.env["POSTGRES_POOL_HOST"] == "postgres"
        assert ops.env["POSTGRES_POOL_PORT"] == "5432"
        assert ops.env["PGBOUNCER_ENABLED"] == "false"

    ops.compose = Mock(side_effect=assert_legacy_configuration)
    ops.wait_healthy = Mock()
    ops.run = Mock(return_value=b'[{"Id": "selected-image"}]')
    ops.inspect = Mock(return_value={"Image": actual_image})
    if actual_image == "stale-image":
        with pytest.raises(RuntimeError, match="selected immutable image"):
            ops.start(["web", "worker", "proxy"])
        assert ops.compose.call_count == 1
    else:
        ops.start(["web", "worker", "proxy"])
        assert [call.args[-1] for call in ops.compose.call_args_list] == ["web", "worker", "proxy"]
    for call in ops.compose.call_args_list:
        assert "--force-recreate" in call.args and "--no-deps" in call.args


@pytest.mark.parametrize(
    ("engine", "compose", "log_driver"),
    [("podman", ["podman-compose"], None), ("docker", ["docker", "compose"], "json-file")],
)
def test_operations_drive_podman_or_docker(tmp_path, monkeypatch, engine, compose, log_driver):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("LOG_DRIVER", raising=False)
    env_file = tmp_path / "env"
    env_file.write_text(f"COMPOSE_PROJECT_NAME=engine-test\nCONTAINER_ENGINE={engine}\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)
    assert ops.compose_command()[: len(compose)] == compose
    assert ops.env.get("LOG_DRIVER") == log_driver
    ops.run = Mock(return_value=b"")
    assert ops.inspect("web") is None
    command = ops.run.call_args.args[0]
    assert command[0] == engine
    assert "label=com.docker.compose.project=engine-test" in command
    assert "label=com.docker.compose.service=web" in command


@pytest.mark.parametrize("action", ["backup", "drill"])
def test_scheduled_backups_and_drills_are_off_by_default(tmp_path, monkeypatch, action):
    from deploy import operations

    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("BACKUP_ENABLED", raising=False)
    env_file = tmp_path / "env"
    env_file.write_text("COMPOSE_PROJECT_NAME=backup-test\n")
    env_file.chmod(0o600)
    monkeypatch.setattr("sys.argv", ["operations", "--env-file", str(env_file), action])
    with patch.object(Operations, "backup") as backup, patch.object(Operations, "drill") as drill:
        with pytest.raises(ValueError, match="BACKUP_ENABLED"):
            operations.main()
    backup.assert_not_called()
    drill.assert_not_called()
