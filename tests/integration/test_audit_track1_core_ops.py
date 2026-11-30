from __future__ import annotations

import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import socket
import ssl
import tarfile
import threading
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from django.conf import settings
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from core.auth_throttle import (
    _keys,
    clear_authentication_throttle,
    record_authentication_failure,
)
from core.jobs import handlers, job_handler
from core.management.commands.runworker import Command as RunWorkerCommand
from core.models import AuditEvent, AuthenticationThrottle, BackgroundJob, JobStatus
from core.outbound import normalized_origin, resolve_destination
from core.telemetry import job_context
from deploy import monitor
from deploy import operations as deploy_ops
from deploy.operations import (
    ROOT,
    MaintenanceLockedError,
    Operations,
    atomic_json,
    checksum,
)
from deploy.restore_media import publish, stage, validate
from governance.models import Supplier, SupplierStatus
from governance.services.releases import approve_release, start_execution
from integrations.glpi import (
    GLPIError,
    LegacyGLPIClient,
    V11GLPIClient,
    validate_external_id,
)
from integrations.jobs import _connection_sync_guard, process_webhook, sync_connection
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    GLPIWebhookSubscription,
    SyncDirection,
    SyncState,
    WebhookEvent,
    WebhookState,
)
from integrations.release_transport import dispatch_release
from integrations.sync import _create_mapping_for_local, push_unmapped
from tests.support.releases import (
    release_actor as _fixture_release_actor,
)
from tests.support.releases import (
    release_reviewer as _fixture_release_reviewer,
)
from tests.support.releases import (
    release_setup as _fixture_release_setup,
)

release_actor = _fixture_release_actor
release_reviewer = _fixture_release_reviewer
_unplanned_release_setup = _fixture_release_setup


@pytest.fixture
def release_setup(_unplanned_release_setup):
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(_unplanned_release_setup["release"])
    return _unplanned_release_setup


def _load_settings_module(monkeypatch, **env_overrides):
    defaults = {
        "DJANGO_DEBUG": "true",
        "DJANGO_SECRET_KEY": "x" * 64,
        "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1,testserver",
        "CREDENTIAL_ENCRYPTION_KEYS": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        "DJANGO_TEST_SQLITE": "true",
    }
    for key in (
        "RELEASE_CA_BUNDLE",
        "RELEASE_ALLOWED_ORIGINS",
        "RELEASE_ALLOWED_PRIVATE_ORIGINS",
        "BPMS_ALLOWED_ORIGINS",
        "BPMS_ALLOWED_PRIVATE_ORIGINS",
        "AUTH_TRUSTED_PROXY_CIDRS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in {**defaults, **env_overrides}.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("track1_settings_probe", ROOT / "config/settings.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_tar_bytes(entries: list[tuple[str, bytes | None]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in entries:
            info = tarfile.TarInfo(name)
            if payload is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o700
                archive.addfile(info)
            else:
                info.size = len(payload)
                info.mode = 0o600
                archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _make_v3_bundle(directory: Path) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    (directory / "database.dump").write_bytes(b"pgdump")
    (directory / "configuration.tar").write_bytes(_make_tar_bytes([("0/.env", b"SECRET=1\n")]))
    (directory / "private-media.tar").write_bytes(_make_tar_bytes([("docs/evidence.txt", b"confidential")]))
    manifest = {
        "format": "govtic-backup-v3",
        "created_at": datetime.now(UTC).isoformat(),
        "image": "registry.example/govtic@sha256:" + "a" * 64,
        "postgres_version": 160000,
        "database_bytes": 1024,
        "migrations": [],
        "audit": {"head_id": 0, "head_hash": ""},
        "project": "govtic",
        "media_storage": "filesystem",
        "services": ["web", "worker", "proxy"],
        "checksums": {
            name: checksum(directory / name)
            for name in ("database.dump", "configuration.tar", "private-media.tar")
        },
    }
    atomic_json(directory / "MANIFEST.json", manifest)
    for member in directory.iterdir():
        os.chmod(member, 0o600)
    return manifest


def test_t03_forms_urlfield_assume_https_transitional_warning_silenced(monkeypatch):
    import warnings

    import django
    from django import forms
    from django.utils.deprecation import RemovedInDjango60Warning

    monkeypatch.setattr(django, "VERSION", (5, 2, 0, "final", 0))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RemovedInDjango60Warning)
        loaded_v5 = _load_settings_module(monkeypatch)
        assert loaded_v5.FORMS_URLFIELD_ASSUME_HTTPS is True
        assert forms.URLField().clean("example.com") == "https://example.com"
    assert not [w for w in caught if issubclass(w.category, RemovedInDjango60Warning)]

    monkeypatch.setattr(django, "VERSION", (6, 0, 0, "final", 0))
    loaded_v6 = _load_settings_module(monkeypatch)
    assert not hasattr(loaded_v6, "FORMS_URLFIELD_ASSUME_HTTPS")


@pytest.mark.django_db
def test_c01_glpi_external_id_validation_and_api_root_guard(client):
    assert validate_external_id("10") == "10"
    assert validate_external_id(" 42 ") == "42"
    assert validate_external_id("9" * 120) == "9" * 120
    for invalid in (
        10,
        True,
        None,
        "",
        "   ",
        "9" * 121,
        "../User/2",
        "10/ITILFollowup",
        "10?force=1",
        "١٢٣",
    ):
        with pytest.raises(ValidationError):
            validate_external_id(invalid)  # type: ignore[arg-type]

    connection = GLPIConnection.objects.create(
        name="GLPI C01",
        base_url="https://glpi.example/subpath/",
        version=GLPIVersion.V11,
        client_id="client",
        client_secret="secret",
        oauth_username="robot",
        oauth_password="password",
        app_token="app",
        user_token="user",
        webhook_secret="webhook-secret",
    )
    subscription = GLPIWebhookSubscription.objects.create(connection=connection, item_type="Computer")
    url = reverse("integrations:glpi-subscription-webhook", args=[connection.pk, subscription.pk])
    timestamp = str(int(datetime.now(tz=UTC).timestamp()))

    for bad_payload in (
        {"event": "item_update", "item": {"id": "../User/2"}},
        {"event": "item_update", "item": {"id": "9" * 121}},
        {"event": "item_update", "item": {"id": True}},
        {"event": "item_update", "item": {}},
    ):
        body = json.dumps(bad_payload).encode()
        sig = hmac.new(subscription.secret.encode(), body + timestamp.encode(), hashlib.sha256).hexdigest()
        response = client.post(
            url,
            body,
            content_type="application/json",
            HTTP_X_GLPI_TIMESTAMP=timestamp,
            HTTP_X_GLPI_SIGNATURE=sig,
        )
        assert response.status_code == 400
    assert not WebhookEvent.objects.exists()

    malicious_event = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="traversal-attempt",
        payload={"itemtype": "Computer", "id": "../../Administration/User/2"},
    )
    with patch("integrations.jobs.client_for") as factory:
        with pytest.raises(ValidationError):
            process_webhook({"event_id": malicious_event.pk})
    factory.assert_not_called()
    malicious_event.refresh_from_db()
    assert malicious_event.state == WebhookState.FAILED

    legacy = LegacyGLPIClient(connection)
    modern = V11GLPIClient(connection)
    for glpi_client in (legacy, modern):
        with pytest.raises(ValidationError):
            glpi_client.get("Computer", "../User/2")
        with pytest.raises(ValidationError):
            glpi_client.update("Computer", "../User/2", {"name": "x"})
        with pytest.raises(ValidationError):
            glpi_client.delete("Computer", "../User/2")

    with (
        patch.object(legacy, "_session_token") as legacy_token,
        patch.object(modern, "_access_token") as modern_token,
        patch("integrations.glpi._bounded_request") as net_call,
    ):
        for escaped in (
            "../api.php/token",
            "Computer/../../User/2",
            "Computer%2f..%2fUser/2",
            "Computer/1?debug=1",
            "https://evil.example/steal",
        ):
            with pytest.raises(GLPIError):
                legacy._send("GET", escaped)
            with pytest.raises(GLPIError):
                modern._send("GET", escaped)
        legacy_token.assert_not_called()
        modern_token.assert_not_called()
        net_call.assert_not_called()


@pytest.mark.parametrize("split_workers", [False, True], ids=["legacy", "split"])
def test_c02_load_preserves_0700_0600_and_restore_streams_media_over_stdin(
    tmp_path, monkeypatch, split_workers
):
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
    env_file = tmp_path / "prod.env"
    env_file.write_text("COMPOSE_PROJECT_NAME=c02proj\n")
    env_file.chmod(0o600)
    ops = Operations(env_file)

    bundle_dir = tmp_path / "staged-recovery"
    manifest = _make_v3_bundle(bundle_dir)
    if split_workers:
        app, name = deploy_ops.SPLIT_WORKER_MIGRATION
        manifest["migrations"] = [{"app": app, "name": name}]
        manifest["services"] = list(Operations.APP_SERVICES)
        atomic_json(bundle_dir / "MANIFEST.json", manifest)
        (bundle_dir / "MANIFEST.json").chmod(0o600)
    loaded_dir, loaded_manifest = ops.load(str(bundle_dir))
    assert loaded_dir == bundle_dir.resolve()
    assert loaded_manifest["image"] == manifest["image"]
    assert (bundle_dir.stat().st_mode & 0o777) == 0o700
    for member in bundle_dir.iterdir():
        assert (member.stat().st_mode & 0o777) == 0o600

    media_root = tmp_path / "media"
    media_root.mkdir()
    (media_root / "stale.txt").write_text("old")
    archive_bytes = (bundle_dir / "private-media.tar").read_bytes()
    validate(Path("-"), media_root, stream=io.BytesIO(archive_bytes))
    staged = stage(Path("-"), media_root, stream=io.BytesIO(archive_bytes))
    assert (staged / "docs/evidence.txt").read_bytes() == b"confidential"
    assert ((staged / "docs/evidence.txt").stat().st_mode & 0o777) == 0o640
    publish(staged, media_root)
    assert not (media_root / "stale.txt").exists()
    assert (media_root / "docs/evidence.txt").read_bytes() == b"confidential"

    for bad_entries, match in (
        ([("../escape.txt", b"x")], "Invalid path"),
        ([("a/b", b"file"), ("a/b/c", b"nested")], "collision"),
        ([("a/b/c", b"nested"), ("a/b", b"file")], "collision"),
    ):
        bad_bytes = _make_tar_bytes(bad_entries)
        with pytest.raises(ValueError, match=match):
            stage(Path("-"), media_root, stream=io.BytesIO(bad_bytes))
        assert not list(media_root.glob(".restore-*"))

    ops.env["CONFIRM_RESTORE"] = "c02proj"
    ops.image = manifest["image"]
    ops.run = Mock(return_value=b"[]")
    ops.psql = Mock(side_effect=["160000", json.dumps(manifest["migrations"])])
    ops.compose = Mock(return_value=b"999999999")
    ops.stop = Mock()
    ops.start = Mock()
    ops.clear_cache = Mock()
    ops.restore_database = Mock()
    streamed_calls = []

    def fake_app(*args, **kwargs):
        if "deploy/restore_media.py" in args and args[1] in {"--validate", "--stage"}:
            assert args[2] == "-"
            assert "mounts" not in kwargs
            data = kwargs["stdin"].read()
            assert data == archive_bytes
            streamed_calls.append(args[1])
            if args[1] == "--stage":
                return b"/app/private-media/.restore-xyz"
        return b""

    ops.app = Mock(side_effect=fake_app)
    ops.restore(str(bundle_dir))
    assert streamed_calls == ["--validate", "--stage"]
    ops.compose.assert_any_call("run", "--rm", "--no-deps", "-T", "media-init")
    expected_services = Operations.APP_SERVICES if split_workers else Operations.LEGACY_APP_SERVICES
    ops.start.assert_called_once_with(list(expected_services))


@pytest.mark.django_db
def test_c03_release_ca_bundle_tls_verify_bounded_stream_and_monitor_ssl(
    tmp_path, monkeypatch, release_setup
):
    assert "RELEASE_CA_BUNDLE: ${RELEASE_CA_BUNDLE:-}" in (ROOT / "compose.yml").read_text()
    with pytest.raises(ImproperlyConfigured, match="RELEASE_CA_BUNDLE"):
        _load_settings_module(monkeypatch, RELEASE_CA_BUNDLE=str(tmp_path / "missing-ca.pem"))

    ca_file = tmp_path / "custom-ca.pem"
    ca_file.write_text("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n")
    loaded = _load_settings_module(monkeypatch, RELEASE_CA_BUNDLE=f"  {ca_file}  ")
    assert loaded.RELEASE_CA_BUNDLE == str(ca_file)

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    sentinel_ctx = ssl.create_default_context()
    captured_verify = []

    real_client = httpx.Client

    def tracking_client(*args, **kwargs):
        captured_verify.append((kwargs.get("verify"), kwargs.get("trust_env")))
        return real_client(*args, **kwargs)

    oversized = httpx.Response(200, content=b"x" * (1024 * 1024 + 16))
    with (
        override_settings(RELEASE_CA_BUNDLE=str(ca_file)),
        patch(
            "integrations.release_transport.ssl.create_default_context", return_value=sentinel_ctx
        ) as mk_ctx,
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("integrations.release_transport.httpx.Client", side_effect=tracking_client),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=oversized),
    ):
        dispatch_release({"execution_id": str(op.pk)})

    mk_ctx.assert_called_once_with(cafile=str(ca_file))
    assert captured_verify == [(sentinel_ctx, False)]
    op.refresh_from_db()
    assert op.state == "VERIFYING"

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
    mon_ctx = ssl.create_default_context()
    mon_client_kwargs = {}

    class DummyClient:
        def __init__(self, **kwargs):
            mon_client_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            return Mock(status_code=200, json=lambda: {"status": "ok"})

    saved_env = os.environ.copy()
    try:
        with (
            patch("deploy.monitor.initialize"),
            patch("deploy.monitor.shutdown"),
            patch("deploy.monitor.ssl.create_default_context", return_value=mon_ctx),
            patch("deploy.monitor.httpx.Client", DummyClient),
            patch("deploy.monitor.socket.create_connection", side_effect=OSError("offline")),
            patch.object(Operations, "compose", side_effect=RuntimeError("no container")),
        ):
            monitor.main()
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    assert mon_client_kwargs["verify"] is mon_ctx
    assert mon_client_kwargs["trust_env"] is False


@pytest.mark.django_db
def test_c04_runworker_closes_old_connections_around_loop_succeed_and_fail(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(tmp_path / "hb.json"))

    @job_handler("test.track1.ok")
    def _ok_handler(payload):
        return {"ok": True}

    @job_handler("test.track1.boom")
    def _boom_handler(payload):
        raise RuntimeError("handler exploded")

    try:
        job_ok, _ = BackgroundJob.enqueue("test.track1.ok", {}, priority=1000)
        with (
            patch("core.management.commands.runworker.schedule_periodic_jobs"),
            patch("core.management.commands.runworker.close_old_connections") as close_conns,
        ):
            RunWorkerCommand().run_loop({"once": True})
        job_ok.refresh_from_db()
        assert job_ok.status == JobStatus.SUCCEEDED
        assert close_conns.call_count >= 2

        job_fail, _ = BackgroundJob.enqueue("test.track1.boom", {}, priority=1000)
        with (
            patch("core.management.commands.runworker.schedule_periodic_jobs"),
            patch("core.management.commands.runworker.close_old_connections") as close_conns_fail,
        ):
            RunWorkerCommand().run_loop({"once": True})
        job_fail.refresh_from_db()
        assert job_fail.status in {JobStatus.PENDING, JobStatus.RETRY, JobStatus.DEAD}
        assert "handler exploded" in job_fail.last_error
        assert close_conns_fail.call_count >= 2
    finally:
        handlers.pop("test.track1.ok", None)
        handlers.pop("test.track1.boom", None)


def test_c05_maintenance_lock_contention_preserves_healthy_status_files_and_supports_timeout(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    monkeypatch.setenv("BACKUP_DIR", str(backup_dir))
    env_file = tmp_path / "ops.env"
    env_file.write_text("COMPOSE_PROJECT_NAME=c05proj\nBACKUP_ENABLED=true\n")
    env_file.chmod(0o600)

    for suffix in ("backup", "audit", "drill"):
        atomic_json(
            backup_dir / f"c05proj-{suffix}-status.json",
            {"status": "ok", "timestamp": 1700000000.0},
        )

    holder = Operations(env_file)
    with holder.lock():
        for action, suffix in (("backup", "backup"), ("verify-audit", "audit"), ("drill", "drill")):
            monkeypatch.setattr(
                "sys.argv",
                ["operations.py", "--env-file", str(env_file), "--lock-timeout", "0", action],
            )
            with pytest.raises(MaintenanceLockedError, match="Another"):
                deploy_ops.main()
            saved = json.loads((backup_dir / f"c05proj-{suffix}-status.json").read_text())
            assert saved["status"] == "ok"

    released = threading.Event()

    def hold_briefly():
        with holder.lock():
            released.set()
            time.sleep(0.15)

    worker = threading.Thread(target=hold_briefly)
    worker.start()
    released.wait(timeout=2)
    waiter = Operations(env_file)
    with waiter.lock(timeout=2.0):
        pass
    worker.join(timeout=2)

    # Blank GOVTIC_MAINTENANCE_LOCK_TIMEOUT="" falls back to 0.0 instead of raising ValueError.
    env_blank = tmp_path / "blank-timeout.env"
    env_blank.write_text(
        "COMPOSE_PROJECT_NAME=c05blank\nBACKUP_ENABLED=true\nGOVTIC_MAINTENANCE_LOCK_TIMEOUT=\n"
    )
    env_blank.chmod(0o600)
    blank_holder = Operations(env_blank)
    with blank_holder.lock():
        monkeypatch.setattr("sys.argv", ["operations.py", "--env-file", str(env_blank), "backup"])
        with pytest.raises(MaintenanceLockedError, match="Another"):
            deploy_ops.main()


@pytest.mark.django_db
def test_c06_dispatch_release_resolves_dns_outside_lock_retries_gaierror_and_fixes_typo(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    s["stage"].refresh_from_db()
    initial_stage_state = s["stage"].state
    op = start_execution(actor=s["actor"], stage=s["stage"])

    real_lock_releases = __import__(
        "integrations.release_transport", fromlist=["lock_releases"]
    ).lock_releases
    lock_calls = []

    def count_lock():
        lock_calls.append("lock")
        real_lock_releases()

    def transient_dns(*args, **kwargs):
        # Only the first preflight lock_releases() has run and exited before DNS starts.
        assert len(lock_calls) == 1
        op.refresh_from_db()
        assert op.state == "QUEUED"
        raise socket.gaierror(-3, "Temporary failure in name resolution")

    with (
        override_settings(RELEASE_ALLOWED_ORIGINS={"https://executor.example"}),
        patch("integrations.release_transport.lock_releases", side_effect=count_lock),
        patch("core.outbound.socket.getaddrinfo", side_effect=transient_dns),
    ):
        with pytest.raises(socket.gaierror):
            dispatch_release({"execution_id": str(op.pk)})

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op.state == "QUEUED"
    assert s["stage"].state != "BLOCKED"
    assert len(lock_calls) == 1

    # Disabled executor uses corrected "Executor disabled." message (while still QUEUED).
    s["executor"].enabled = False
    s["executor"].save()
    with override_settings(RELEASE_ALLOWED_ORIGINS={"https://executor.example"}):
        dispatch_release({"execution_id": str(op.pk)})
    op.refresh_from_db()
    assert op.state == "CANCELLED"
    assert "Executor disabled." in op.error
    assert "Executioner" not in op.error

    # Re-enable and verify policy rejection (metadata IP) cancels a newly queued operation cleanly.
    s["executor"].enabled = True
    s["executor"].save()
    s["stage"].state = initial_stage_state
    s["stage"].blocker = ""
    s["stage"].blocker_i18n = {}
    s["stage"].save()
    op2 = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        override_settings(RELEASE_ALLOWED_ORIGINS={"https://executor.example"}),
        patch(
            "core.outbound.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        ),
    ):
        result = dispatch_release({"execution_id": str(op2.pk)})
    op2.refresh_from_db()
    assert result["state"] == "CANCELLED"
    assert op2.state == "CANCELLED"

    # Corrupt CA bundle fails before committing RUNNING (cancels cleanly instead of stranding RUNNING).
    s["stage"].state = initial_stage_state
    s["stage"].blocker = ""
    s["stage"].blocker_i18n = {}
    s["stage"].save()
    op3 = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        override_settings(RELEASE_ALLOWED_ORIGINS={"https://executor.example"}),
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch(
            "integrations.release_transport.ssl.create_default_context",
            side_effect=ssl.SSLError("PEM lib"),
        ),
    ):
        result3 = dispatch_release({"execution_id": str(op3.pk)})
    op3.refresh_from_db()
    assert result3["state"] == "CANCELLED"
    assert op3.state == "CANCELLED"

    # Final exhausted worker attempt on permanent DNS failure cancels QUEUED execution instead of wedging stage.
    s["stage"].state = initial_stage_state
    s["stage"].blocker = ""
    s["stage"].blocker_i18n = {}
    s["stage"].save()
    op4 = start_execution(actor=s["actor"], stage=s["stage"])
    dispatch_job = BackgroundJob.objects.get(unique_key=f"release-dispatch:{op4.pk}")
    dispatch_job.attempts = dispatch_job.max_attempts
    dispatch_job.status = JobStatus.RUNNING
    dispatch_job.save(update_fields=["attempts", "status", "updated_at"])
    with (
        override_settings(RELEASE_ALLOWED_ORIGINS={"https://executor.example"}),
        patch(
            "core.outbound.socket.getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")
        ),
        job_context(dispatch_job),
        pytest.raises(socket.gaierror),
    ):
        dispatch_release({"execution_id": str(op4.pk)})
    op4.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op4.state == "CANCELLED"
    assert s["stage"].state == "BLOCKED"


@pytest.mark.django_db
def test_c07_glpi_legacy_deadline_cache_eviction_sync_lock_and_webhook_mapping_race():
    connection = GLPIConnection.objects.create(
        name="GLPI C07",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        direction=SyncDirection.BIDIRECTIONAL,
        app_token="app",
        user_token="user",
    )
    legacy = LegacyGLPIClient(connection)
    with patch.object(legacy, "_raw_list", return_value=[{"id": 1, "is_deleted": 0}]):
        with pytest.raises(GLPIError, match="deadline"):
            legacy._all_raw("Computer", deadline=time.monotonic() - 0.01)

    with patch.object(
        legacy,
        "_all_raw",
        side_effect=[[{"id": 1, "is_deleted": 0}], [{"id": 2, "is_deleted": 1}]],
    ):
        items = legacy.list("Computer", start=0, limit=200)
        assert len(items) == 2
        assert legacy._item_lists == {}

    # Exact 200-item batch keeps cached list for the terminating start=200 slice without re-fetching HTTP pages.
    with patch.object(
        legacy,
        "_all_raw",
        side_effect=[[{"id": idx, "is_deleted": 0} for idx in range(1, 201)], []],
    ) as all_raw_200:
        first_slice = legacy.list("Computer", start=0, limit=200)
        assert len(first_slice) == 200
        assert ("Computer", None) in legacy._item_lists
        terminal_slice = legacy.list("Computer", start=200, limit=200)
        assert terminal_slice == []
        assert legacy._item_lists == {}
        assert all_raw_200.call_count == 2

    # Per-connection sync guard blocks overlapping runs without touching connection.last_error.
    connection.last_error = "keep-intact"
    connection.save(update_fields=["last_error", "updated_at"])
    with _connection_sync_guard(connection.pk):
        with pytest.raises(GLPIError, match="already running"):
            sync_connection({"connection_id": str(connection.pk)})
    connection.refresh_from_db()
    assert connection.last_error == "keep-intact"

    # Expired worker lease aborts push_unmapped before creating remote records.
    supplier = Supplier.objects.create(
        legal_name="Lease Guard Supplier",
        tax_id="12345678000195",
        tax_country="BR",
        status=SupplierStatus.ACTIVE,
    )
    expired_job = BackgroundJob.objects.create(
        job_type="glpi.sync_connection",
        payload={"connection_id": str(connection.pk)},
        status=JobStatus.RUNNING,
        attempts=1,
        locked_at=timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 5),
        locked_by="worker-stale",
    )
    remote = Mock()
    with job_context(expired_job), pytest.raises(GLPIError, match="lease"):
        push_unmapped(connection, remote)
    remote.create.assert_not_called()

    # Concurrent webhook creates SYNCED mapping while client.create is in flight: preserve SYNCED!
    race_client = Mock()

    def create_and_simulate_webhook(item_type, payload):
        ExternalMapping.objects.create(
            connection=connection,
            entity_type=ExternalEntityType.SUPPLIER,
            external_type="Supplier",
            external_id="777",
            local_id=supplier.pk,
            state=SyncState.SYNCED,
            baseline_local={"legal_name": supplier.legal_name},
            baseline_external={"legal_name": supplier.legal_name},
        )
        return {"id": 777}

    race_client.create.side_effect = create_and_simulate_webhook
    mapping = _create_mapping_for_local(
        connection, race_client, ExternalEntityType.SUPPLIER, "Supplier", supplier
    )
    mapping.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert mapping.last_error == ""
    race_client.get.assert_not_called()

    # Pre-existing mapping bound to a DIFFERENT local supplier raises GLPIError instead of silently claiming success.
    other_supplier = Supplier.objects.create(
        legal_name="Other Supplier",
        tax_id="98765432000198",
        tax_country="BR",
        status=SupplierStatus.ACTIVE,
    )
    unmapped_supplier = Supplier.objects.create(
        legal_name="Unmapped Supplier",
        tax_id="11222333000181",
        tax_country="BR",
        status=SupplierStatus.ACTIVE,
    )
    ExternalMapping.objects.create(
        connection=connection,
        entity_type=ExternalEntityType.SUPPLIER,
        external_type="Supplier",
        external_id="888",
        local_id=other_supplier.pk,
        state=SyncState.SYNCED,
    )
    collision_client = Mock()
    collision_client.create.return_value = {"id": 888}
    with pytest.raises(GLPIError, match="already linked"):
        _create_mapping_for_local(
            connection, collision_client, ExternalEntityType.SUPPLIER, "Supplier", unmapped_supplier
        )

    # Lease loss during sync_connection aborts without overwriting connection.last_error.
    connection.last_error = "preserve-on-lease-loss"
    connection.save(update_fields=["last_error", "updated_at"])
    with job_context(expired_job), pytest.raises(GLPIError, match="lease"):
        sync_connection({"connection_id": str(connection.pk)})
    connection.refresh_from_db()
    assert connection.last_error == "preserve-on-lease-loss"


@pytest.mark.django_db
def test_c08_auth_signals_record_trusted_proxy_client_ip(user_factory):
    from django.contrib.sessions.backends.base import SessionBase

    user = user_factory(username="c08-user")
    rf = RequestFactory()
    with override_settings(AUTH_TRUSTED_PROXY_CIDRS=["10.89.240.0/24"]):
        req = rf.post(
            "/account/login/",
            REMOTE_ADDR="10.89.240.5",
            HTTP_X_REAL_IP="198.51.100.77",
            HTTP_USER_AGENT="AuditBrowser/1.0",
        )
        req.session = SessionBase()
        user_logged_in.send(sender=user.__class__, request=req, user=user)
        login_event = AuditEvent.objects.filter(action="AUTH_LOGIN", actor_id=user.pk).latest("id")
        assert login_event.metadata["remote_address"] == "198.51.100.77"

        req_unknown = rf.post("/account/login/", REMOTE_ADDR="", HTTP_X_REAL_IP="198.51.100.77")
        req_unknown.session = SessionBase()
        user_login_failed.send(
            sender=user.__class__, credentials={"username": "c08-user"}, request=req_unknown
        )
        fail_event = AuditEvent.objects.filter(action="AUTH_LOGIN_FAILED").latest("id")
        assert fail_event.metadata["remote_address"] == ""


def test_c09_outbound_idna_ipv4_mapped_stripped_settings_and_production_check(monkeypatch):
    for bad_url in (
        "https://a..b.example/path",
        f"https://{'a' * 64}.example/path",
    ):
        with pytest.raises(ValidationError, match="Invalid HTTPS hostname"):
            normalized_origin(bad_url)

    origin = "https://mapped.example"
    for mapped_ip in (
        "::ffff:224.0.0.1",
        "::ffff:0.0.0.0",
        "::ffff:169.254.169.254",
        "::ffff:240.0.0.1",
    ):
        with (
            patch(
                "core.outbound.socket.getaddrinfo",
                return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (mapped_ip, 443, 0, 0))],
            ),
            pytest.raises(ValidationError),
        ):
            resolve_destination(origin, allowed={origin}, private={origin})

    loaded = _load_settings_module(
        monkeypatch,
        RELEASE_ALLOWED_ORIGINS=" https://rel-a.gov.br/ , https://rel-b.gov.br ",
        RELEASE_ALLOWED_PRIVATE_ORIGINS=" https://rel-priv.gov.br/ ",
        BPMS_ALLOWED_ORIGINS=" https://bpms.gov.br/ ",
        BPMS_ALLOWED_PRIVATE_ORIGINS=" https://bpms-priv.gov.br/ ",
        AUTH_TRUSTED_PROXY_CIDRS=" 10.89.240.0/24 , 172.16.0.0/12 ",
    )
    assert loaded.RELEASE_ALLOWED_ORIGINS == {"https://rel-a.gov.br", "https://rel-b.gov.br"}
    assert loaded.RELEASE_ALLOWED_PRIVATE_ORIGINS == {"https://rel-priv.gov.br"}
    assert loaded.BPMS_ALLOWED_ORIGINS == {"https://bpms.gov.br"}
    assert loaded.BPMS_ALLOWED_PRIVATE_ORIGINS == {"https://bpms-priv.gov.br"}
    assert loaded.AUTH_TRUSTED_PROXY_CIDRS == ["10.89.240.0/24", "172.16.0.0/12"]

    with (
        override_settings(
            DEBUG=False,
            SECRET_KEY="s" * 64,
            ALLOWED_HOSTS=["gov.example.br"],
            CSRF_TRUSTED_ORIGINS=["https://gov.example.br"],
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
            SECURE_SSL_REDIRECT=True,
            SECURE_HSTS_SECONDS=31536000,
            AUTH_TRUSTED_PROXY_CIDRS=["10.89.240.0/24"],
            RELEASE_ALLOWED_ORIGINS={"http://insecure-executor.example"},
        ),
        pytest.raises(CommandError, match="RELEASE_ALLOWED_ORIGINS"),
    ):
        call_command("production_check", "--offline")


@pytest.mark.parametrize("app_stop_fails", [False, True])
def test_c10_drill_stops_postgres_container_in_finally_keeping_volumes(tmp_path, monkeypatch, app_stop_fails):
    prod_backups = tmp_path / "prod-backups"
    drill_backups = tmp_path / "drill-backups"
    bundle_dir = prod_backups / "sets" / "20261112T000000000000Z-abcdef"
    _make_v3_bundle(bundle_dir)

    drill_env = tmp_path / "drill.env"
    drill_env.write_text(
        f"COMPOSE_PROJECT_NAME=govtic-drill\nBACKUP_DIR={drill_backups}\nGOVTIC_SUBNET=10.89.241.0/24\n"
    )
    drill_env.chmod(0o600)

    prod_env = tmp_path / "prod.env"
    prod_env.write_text(
        f"COMPOSE_PROJECT_NAME=govtic\n"
        f"BACKUP_DIR={prod_backups}\n"
        f"BACKUP_ENABLED=true\n"
        f"GOVTIC_SUBNET=10.89.240.0/24\n"
        f"GOVTIC_DRILL_ENV_FILE={drill_env}\n"
    )
    prod_env.chmod(0o600)

    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.delenv("GOVTIC_SUBNET", raising=False)

    drill_config = json.dumps(
        {
            "networks": {"default": {"internal": True}},
            "volumes": {
                "postgres_data": {"name": "govtic-drill_postgres_data"},
                "private_media": {"name": "govtic-drill_private_media"},
                "static_data": {"name": "govtic-drill_static_data"},
                "nginx_cache": {"name": "govtic-drill_nginx_cache"},
            },
            "services": {
                "web": {
                    "volumes": ["private_media:/app/private-media", "static_data:/app/staticfiles"],
                    "ports": ["127.0.0.1:18443:8443"],
                },
                "postgres": {"volumes": ["postgres_data:/var/lib/postgresql/data"]},
            },
        }
    ).encode()

    target_compose_calls = []
    stop_app = ("stop", "proxy", "worker-realtime", "worker-heavy", "scheduler", "web", "pgbouncer")

    def fake_compose(self, *args, **kwargs):
        if self.project == "govtic-drill":
            target_compose_calls.append(args)
            if args == ("config",):
                return drill_config
            if app_stop_fails and args == stop_app:
                raise RuntimeError("Application stop failed")
        return b""

    with (
        patch.object(Operations, "compose", fake_compose),
        patch.object(Operations, "wait_healthy"),
        patch.object(Operations, "restore"),
        patch.object(Operations, "inspect", return_value=None),
        patch.object(Operations, "app", return_value=b""),
        pytest.raises(RuntimeError, match="Application stop failed") if app_stop_fails else nullcontext(),
    ):
        ops = Operations(prod_env)
        ops.drill()

    assert target_compose_calls[-2:] == [stop_app, ("stop", "postgres")]
    assert not any("down" in call for call in target_compose_calls)


def test_c11_nginx_tls_and_proxy_locations_hsts_cache_key_and_redirect_hardening():
    tls_conf = (ROOT / "nginx/tls.conf").read_text()
    default_conf = (ROOT / "nginx/default.conf").read_text()
    acceptance_conf = (ROOT / "deploy/acceptance/nginx.conf").read_text()
    locations_conf = (ROOT / "nginx/proxy_locations.inc").read_text()
    canonical_tls_hsts = (
        'add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;'
    )
    gated_location_hsts = "add_header Strict-Transport-Security $govtic_hsts always;"

    # Port 8080 open redirect removed and hardened (strips :port before forwarding Host to Django).
    assert "return 308 https://$host$request_uri;" not in tls_conf
    assert "map $http_host $govtic_redirect_host" in tls_conf
    assert "$govtic_bare_host;" in tls_conf
    assert "map $request_uri $govtic_redirect_uri" in tls_conf
    assert 'if ($govtic_redirect_host = "")' in tls_conf
    assert 'if ($govtic_redirect_uri = "")' in tls_conf
    assert "proxy_set_header X-Forwarded-Proto http;" in tls_conf
    # ...and Django must then always redirect, whatever the base Compose default says.
    assert 'DJANGO_SECURE_SSL_REDIRECT: "true"' in (ROOT / "compose.tls.yml").read_text()

    # default.conf, tls.conf, and deploy/acceptance/nginx.conf all map $govtic_forwarded_proto -> $govtic_hsts.
    for conf_text in (tls_conf, default_conf, acceptance_conf):
        assert "map $govtic_forwarded_proto $govtic_hsts" in conf_text
        assert 'https "max-age=31536000; includeSubDomains; preload";' in conf_text

    # Canonical HSTS + deduplication on TLS server block and gated HSTS on all add_header locations.
    assert "proxy_hide_header Strict-Transport-Security;" in tls_conf
    assert canonical_tls_hsts in tls_conf
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains"' not in tls_conf

    # Every location in proxy_locations.inc that sets add_header must also set gated HSTS once,
    # and any proxied location with add_header must also hide upstream Strict-Transport-Security.
    location_blocks = re.findall(r"location\s+[^{]+\{([^}]*)\}", locations_conf, flags=re.S)
    assert len(location_blocks) == 15
    for block in location_blocks:
        if "add_header " in block:
            assert block.count("Strict-Transport-Security") == (2 if "proxy_pass " in block else 1)
            assert gated_location_hsts in block
            if "proxy_pass " in block:
                assert "proxy_hide_header Strict-Transport-Security;" in block

    # Home location (= /) cache key includes $host and restricts cache methods to GET HEAD.
    home_match = re.search(r"location\s*=\s*/\s*\{([^}]*)\}", locations_conf, flags=re.S)
    assert home_match is not None
    home_body = home_match.group(1)
    assert 'proxy_cache_key "internal-home-v1:$scheme$request_method$host$request_uri";' in home_body
    assert "proxy_cache_methods GET HEAD;" in home_body


@pytest.mark.django_db
def test_c12_auth_throttle_reaches_480s_and_900s_backoff_tiers(monkeypatch):
    rf = RequestFactory()
    base = datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)
    clock = {"now": base}
    monkeypatch.setattr("core.auth_throttle.timezone.now", lambda: clock["now"])

    req = rf.post("/account/login/", REMOTE_ADDR="198.51.100.200")
    clear_authentication_throttle(req, "c12-victim")
    account_key = _keys(req, "c12-victim")[0][0]

    def current_block_seconds() -> int:
        rec = AuthenticationThrottle.objects.get(key=account_key)
        if not rec.blocked_until or rec.blocked_until <= clock["now"]:
            return 0
        return int((rec.blocked_until - clock["now"]).total_seconds())

    # Attempts 1..4: below threshold (5).
    for _ in range(4):
        record_authentication_failure(req, "c12-victim")
        assert current_block_seconds() == 0

    # Attempts 5..9 right after each lockout expires must escalate: 60 -> 120 -> 240 -> 480 -> 900.
    expected_tiers = [60, 120, 240, 480, 900]
    observed_tiers = []
    for _expected in expected_tiers:
        record_authentication_failure(req, "c12-victim")
        wait = current_block_seconds()
        observed_tiers.append(wait)
        clock["now"] = clock["now"] + timedelta(seconds=wait + 1)
    assert observed_tiers == expected_tiers

    # After a quiet period >= 300s past the 900s lockout expiry, counter resets cleanly.
    clock["now"] = clock["now"] + timedelta(seconds=301)
    record_authentication_failure(req, "c12-victim")
    assert current_block_seconds() == 0


def test_c13_relative_paths_resolved_against_caller_cwd_and_root_compose_files(tmp_path, monkeypatch):
    caller_dir = tmp_path / "caller-dir"
    other_cwd = tmp_path / "other-cwd"
    caller_dir.mkdir()
    other_cwd.mkdir()

    env_file = caller_dir / "rel.env"
    env_file.write_text(
        f"COMPOSE_PROJECT_NAME=c13proj\n"
        f"COMPOSE_FILE=compose.yml:compose.tls.yml\n"
        f"BACKUP_DIR={tmp_path / 'backups'}\n"
    )
    env_file.chmod(0o600)
    rel_bundle = caller_dir / "rel-bundle"
    _make_v3_bundle(rel_bundle)

    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("GOVTIC_CALLER_CWD", str(caller_dir))
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("BACKUP_DIR", raising=False)

    ops = Operations("./rel.env")
    assert ops.env_file == env_file.resolve()
    assert ops.files == [(ROOT / "compose.yml").resolve(), (ROOT / "compose.tls.yml").resolve()]
    loaded_bundle, _ = ops.load("./rel-bundle")
    assert loaded_bundle == rel_bundle.resolve()

    for script_name in ("backup.sh", "restore.sh", "upgrade.sh", "rollback.sh", "bootstrap.sh"):
        script = (ROOT / "deploy" / script_name).read_text()
        assert 'export GOVTIC_CALLER_CWD="${GOVTIC_CALLER_CWD:-$PWD}"' in script
        assert script.index("GOVTIC_CALLER_CWD") < script.index('cd "$(dirname "$0")/.."')
