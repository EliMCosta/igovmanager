from copy import deepcopy
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction

from core.audit import audit_actor_id
from core.models import TASK_GRAPH_LOCK, AccessRole, BackgroundJob, Capability, RoleAssignment
from governance.models import Supplier
from integrations import sync
from integrations.glpi import GLPIError
from integrations.models import ExternalMapping, GLPIConnection
from integrations.services import request_mapping_reconciliation

pytestmark = pytest.mark.django_db(transaction=True)


class Peer:
    def __init__(self):
        self.item = {"id": 7, "name": "Remote", "registration_number": "11222333000181", "comment": ""}
        self.puts = 0
        self.gets = 0
        self.during_get = lambda: None

    def unlocked(self):
        assert not connection.in_atomic_block
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT objid FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory' "
                    "AND classid=0 AND objid IN (%s,734821047) AND granted",
                    [TASK_GRAPH_LOCK],
                )
                assert not cursor.fetchall()

    def update(self, _kind, _pk, payload):
        self.unlocked()
        self.puts += 1
        self.item.update(payload)

    def get(self, _kind, _pk):
        self.unlocked()
        self.gets += 1
        self.during_get()
        return deepcopy(self.item)


@pytest.fixture
def conflict():
    glpi = GLPIConnection.objects.create(
        name="Recovery peer",
        base_url="https://glpi.example/",
        version="10",
        supplier_tax_country="BR",
        direction="BIDIRECTIONAL",
    )
    initial = {"id": 7, "name": "Initial", "registration_number": "11222333000181"}
    mapping = sync.sync_external_item(glpi, None, "SUPPLIER", "Supplier", initial)
    local = Supplier.objects.get(pk=mapping.local_id)
    local.legal_name = "Local choice"
    local.save()
    mapping = sync.sync_external_item(glpi, None, "SUPPLIER", "Supplier", {**initial, "name": "Remote"})
    assert mapping.state == "CONFLICT"
    return mapping, local, Peer()


def test_local_send_uses_short_transactions_and_duplicate_job_admission_is_stable(conflict):
    mapping, local, peer = conflict
    job = request_mapping_reconciliation(mapping, choice="local")
    assert request_mapping_reconciliation(mapping, choice="local").pk == job.pk
    with pytest.raises(ValidationError, match="already pending"):
        request_mapping_reconciliation(mapping, choice="external")
    assert BackgroundJob.objects.filter(job_type="glpi.reconcile_mapping").count() == 1
    result = sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    assert result.state == "SYNCED"
    assert result.reconciliation["phase"] == "completed"
    assert (peer.puts, peer.gets) == (1, 1)
    # Crash between business commit and job.succeed is an idempotent retry.
    assert (
        sync.reconcile_mapping(result, "local", peer, resolution_id=job.payload["resolution_id"]).state
        == "SYNCED"
    )
    assert (peer.puts, peer.gets) == (1, 1)
    local.refresh_from_db()
    assert local.legal_name == "Local choice"


@pytest.mark.parametrize("point", ["before_put", "after_put", "readback", "final_commit"])
def test_uncertain_attempt_is_read_back_without_repeating_put(conflict, point):
    mapping, _local, peer = conflict
    job = request_mapping_reconciliation(mapping, choice="local")
    original_put, original_get, original_synced = peer.update, peer.get, sync._mark_synced

    def put(*args):
        if point == "after_put":
            original_put(*args)
        raise GLPIError("Synthetic PUT timeout")

    def get(*args):
        raise GLPIError("Synthetic GET timeout")

    def final_commit(*args):
        original_synced(*args)
        raise RuntimeError("Synthetic failure after final writes, before commit")

    with (
        patch.object(peer, "update", put if point in {"before_put", "after_put"} else original_put),
        patch.object(peer, "get", get if point == "readback" else original_get),
        patch.object(sync, "_mark_synced", final_commit if point == "final_commit" else original_synced),
    ):
        with pytest.raises((GLPIError, RuntimeError)):
            sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    mapping.refresh_from_db()
    assert mapping.state == "CONFLICT"
    assert mapping.reconciliation["phase"] == "sending"
    puts = peer.puts
    result = sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    assert peer.puts == puts  # even a timeout before PUT is treated as uncertain
    assert result.state == ("CONFLICT" if point == "before_put" else "SYNCED")
    if point == "before_put":
        assert result.reconciliation["phase"] == "review"
        assert request_mapping_reconciliation(result, choice="external").pk != job.pk


@pytest.mark.parametrize("sent", [False, True], ids=["prepared", "sending"])
@pytest.mark.parametrize("legacy", [False, True], ids=["current-job", "legacy-job"])
def test_read_only_change_releases_pending_local_decision_for_review(conflict, sent, legacy):
    from core.telemetry import job_context
    from integrations.jobs import reconcile_mapping_job

    mapping, local, peer = conflict
    baseline = deepcopy(mapping.baseline_local)
    job = request_mapping_reconciliation(mapping, choice="local")
    if sent:
        with patch.object(peer, "get", side_effect=GLPIError("Uncertain readback")):
            with pytest.raises(GLPIError):
                sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    glpi = GLPIConnection.objects.get(pk=mapping.connection_id)
    glpi.direction = "READ_ONLY"
    glpi.save(update_fields=["direction", "updated_at"])
    payload = {key: value for key, value in job.payload.items() if not legacy or key != "resolution_id"}
    network_calls = (peer.puts, peer.gets)

    with patch("integrations.jobs.client_for", return_value=peer), patch("integrations.jobs.close_client"):
        claimed = BackgroundJob.claim("read-only-recovery")
        assert claimed.pk == job.pk
        with job_context(claimed):
            assert reconcile_mapping_job(payload)["state"] == "CONFLICT"
            mapping.refresh_from_db()
            assert mapping.reconciliation["phase"] == "review"
            assert "changed" in mapping.conflict["reason"]
            assert mapping.baseline_local == baseline
            # A retry after the review was committed must neither send nor block again.
            assert reconcile_mapping_job(payload)["state"] == "CONFLICT"
            claimed.succeed()
        assert (peer.puts, peer.gets) == network_calls
        local.refresh_from_db()
        assert local.legal_name == "Local choice"
        with pytest.raises(ValidationError, match="Read-only"):
            request_mapping_reconciliation(mapping, choice="local")

        replacement = request_mapping_reconciliation(mapping, choice="external")
        assert replacement.pk != job.pk
        claimed = BackgroundJob.claim("read-only-external")
        assert claimed.pk == replacement.pk
        with job_context(claimed):
            assert reconcile_mapping_job(claimed.payload)["state"] == "SYNCED"
            claimed.succeed()
    local.refresh_from_db()
    assert local.legal_name == "Remote"
    assert (peer.puts, peer.gets) == network_calls


def test_read_only_connection_cannot_prepare_a_new_local_send(conflict):
    mapping, _local, peer = conflict
    glpi = GLPIConnection.objects.get(pk=mapping.connection_id)
    glpi.direction = "READ_ONLY"
    glpi.save(update_fields=["direction", "updated_at"])
    with pytest.raises(ValidationError, match="bidirectional"):
        sync.reconcile_mapping(mapping, "local", peer)
    mapping.refresh_from_db()
    assert mapping.reconciliation == {}
    assert mapping.state == "CONFLICT"
    assert (peer.puts, peer.gets) == (0, 0)


@pytest.mark.parametrize("change", ["local", "disabled", "endpoint", "credentials"])
def test_concurrent_source_or_connection_change_requires_new_decision(conflict, change):
    mapping, local, peer = conflict
    baseline = deepcopy(mapping.baseline_local)
    previous_reason = mapping.conflict["reason"]

    def edit():
        if change == "local":
            local.legal_name = "Concurrent edit"
            local.save()
        else:
            glpi = GLPIConnection.objects.get(pk=mapping.connection_id)
            field, value = {
                "disabled": ("enabled", False),
                "endpoint": ("base_url", "https://other.example/"),
                "credentials": ("user_token", "different test credential"),
            }[change]
            setattr(glpi, field, value)
            glpi.save(update_fields=[field, "updated_at"])

    peer.during_get = edit
    result = sync.reconcile_mapping(mapping, "local", peer)
    assert result.state == "CONFLICT" and result.reconciliation["phase"] == "review"
    assert "changed" in result.conflict["reason"]
    assert result.conflict["reason"] != previous_reason
    assert result.baseline_local == baseline
    local.refresh_from_db()
    assert local.legal_name == ("Concurrent edit" if change == "local" else "Local choice")


def test_revoked_actor_cannot_finalize_an_external_send(conflict, user_factory):
    mapping, _local, peer = conflict
    actor = user_factory()
    role = AccessRole.objects.create(code="GLPI_RECOVERY", name="Recovery operator")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["operation.synced-data.read", "operation.synced-data.execute"])
    )
    RoleAssignment.objects.create(user=actor, role=role)
    token = audit_actor_id.set(actor.pk)
    try:
        job = request_mapping_reconciliation(mapping, choice="local")
        peer.during_get = lambda: type(actor).objects.filter(pk=actor.pk).update(is_active=False)
        with pytest.raises(PermissionDenied):
            sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
        mapping.refresh_from_db()
        assert mapping.state == "CONFLICT" and mapping.reconciliation["phase"] == "sending"
        peer.during_get = lambda: None
        type(actor).objects.filter(pk=actor.pk).update(is_active=True)
        assert (
            sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"]).state
            == "SYNCED"
        )
        assert peer.puts == 1
    finally:
        audit_actor_id.reset(token)


def test_network_reconciliation_refuses_an_enclosing_transaction(conflict):
    mapping, _local, peer = conflict
    with pytest.raises(RuntimeError, match="outside an enclosing transaction"), transaction.atomic():
        sync.reconcile_mapping(mapping, "local", peer)
    assert peer.puts == 0


def test_old_queued_decision_cannot_execute_a_new_conflict(conflict):
    mapping, _local, peer = conflict
    old = request_mapping_reconciliation(mapping, choice="local")
    peer.during_get = lambda: Supplier.objects.filter(pk=mapping.local_id).update(legal_name="New edit")
    updated = sync.reconcile_mapping(mapping, "local", peer, resolution_id=old.payload["resolution_id"])
    new = request_mapping_reconciliation(updated, choice="external")
    assert new.pk != old.pk
    with pytest.raises(ValidationError, match="no longer current"):
        sync.reconcile_mapping(updated, "local", peer, resolution_id=old.payload["resolution_id"])


@pytest.mark.postgres
def test_same_mapping_has_one_sender_while_unrelated_writers_remain_free(conflict):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from core.models import AuditEvent

    mapping, _local, peer = conflict
    entered, release = Event(), Event()

    def wait():
        entered.set()
        assert release.wait(10)

    peer.during_get = wait

    def resolve():
        try:
            return sync.reconcile_mapping(ExternalMapping.objects.get(pk=mapping.pk), "local", peer).state
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(resolve)
        try:
            assert entered.wait(10)
            with pytest.raises(GLPIError, match="already being reconciled"):
                sync.reconcile_mapping(mapping, "local", Peer())
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout='2s'")
            # These actual transactions must complete while the peer is paused.
            AuditEvent.append(action="GLPI_UNRELATED_CONCURRENT", object_type="core.backgroundjob")
            with transaction.atomic():
                ExternalMapping.objects.select_for_update().get(pk=mapping.pk)
        finally:
            release.set()
        assert future.result(timeout=10) == "SYNCED"
    assert peer.puts == 1


@pytest.mark.postgres
def test_lost_dispatch_session_recovers_with_readback_only(conflict):
    mapping, _local, peer = conflict
    peer.during_get = connection.close
    with pytest.raises(GLPIError, match="session was lost"):
        sync.reconcile_mapping(mapping, "local", peer)
    peer.during_get = lambda: None
    mapping.refresh_from_db()
    assert mapping.reconciliation["phase"] == "sending"
    assert sync.reconcile_mapping(mapping, "local", peer).state == "SYNCED"
    assert peer.puts == 1


def test_expired_worker_cannot_finalize_but_new_attempt_recovers_without_put(conflict):
    from datetime import timedelta

    from django.conf import settings
    from django.utils import timezone

    from core.telemetry import job_context

    mapping, _local, peer = conflict
    job = request_mapping_reconciliation(mapping, choice="local")
    BackgroundJob.objects.filter(pk=job.pk).update(
        status="RUNNING",
        attempts=1,
        locked_by="old-worker",
        locked_at=timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 10),
    )
    job.refresh_from_db()
    peer.during_get = BackgroundJob.recover_stale
    with job_context(job), pytest.raises(GLPIError, match="attempt expired"):
        sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    mapping.refresh_from_db()
    assert mapping.state == "CONFLICT" and mapping.reconciliation["phase"] == "sending"
    peer.during_get = lambda: None
    current = BackgroundJob.claim("new-worker")
    assert current.pk == job.pk
    with job_context(current):
        result = sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
        current.succeed({"state": result.state})
    assert result.state == "SYNCED" and peer.puts == 1


@pytest.mark.postgres
def test_killed_sender_after_put_recovers_durable_decision_without_resending(conflict):
    import json
    import subprocess
    import sys
    import time
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    mapping, _local, _peer = conflict
    hit, release = Event(), Event()
    item, puts = {"id": 7}, []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            item.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            puts.append(True)
            self.respond({"ok": True})

        def do_GET(self):
            hit.set()
            release.wait(10)
            self.respond(item)

        def respond(self, value):
            body = json.dumps(value).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # expected when the sender is killed during readback

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class HTTPPeer:
        def call(self, method, payload=None):
            client = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                client.request(method, "/Supplier/7", json.dumps(payload) if payload else None)
                response = client.getresponse()
                assert response.status == 200
                return json.loads(response.read())
            finally:
                client.close()

        def update(self, kind, pk, payload):
            return self.call("PUT", payload)

        def get(self, kind, pk):
            return self.call("GET")

    # A fresh interpreter, not an inherited Django connection or thread state.
    child = """
import sys, json, django
from http.client import HTTPConnection
from django.conf import settings
settings.DATABASES['default']['NAME'] = sys.argv[2]
django.setup()
from django.db import connection
from integrations import sync
from integrations.models import ExternalMapping
class Peer:
    def call(self, method, payload=None):
        client=HTTPConnection('127.0.0.1', int(sys.argv[3]), timeout=15)
        client.request(method, '/Supplier/7', json.dumps(payload) if payload else None)
        response=client.getresponse()
        result=json.loads(response.read()); client.close(); return result
    def update(self, kind, pk, payload): return self.call('PUT', payload)
    def get(self, kind, pk): return self.call('GET')
with connection.cursor() as cursor:
    cursor.execute('SELECT pg_backend_pid()')
    print(cursor.fetchone()[0], flush=True)
sync.reconcile_mapping(ExternalMapping.objects.get(pk=sys.argv[1]), 'local', Peer())
"""
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            child,
            str(mapping.pk),
            connection.settings_dict["NAME"],
            str(server.server_port),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert hit.wait(15), "Sender did not reach readback after PUT"
        backend_pid = int(process.stdout.readline().strip())
        assert hit.wait(10), "Sender did not reach readback after PUT"
        process.kill()
        assert process.wait(timeout=10) == -9
        deadline = time.monotonic() + 5
        while True:
            with connection.cursor() as cursor:
                cursor.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pid=%s)", [backend_pid])
                live = cursor.fetchone()[0]
            if not live:
                break
            assert time.monotonic() < deadline
            time.sleep(0.02)
        mapping.refresh_from_db()
        assert mapping.reconciliation["phase"] == "sending" and mapping.state == "CONFLICT"
        release.set()
        assert sync.reconcile_mapping(mapping, "local", HTTPPeer()).state == "SYNCED"
        assert len(puts) == 1
    finally:
        release.set()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
        process.stdout.close()


@pytest.mark.postgres
def test_recovery_holding_job_row_cannot_deadlock_finalization(conflict):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import DatabaseError, connections
    from django.utils import timezone

    from core.telemetry import job_context
    from integrations import reconciliation
    from work.project_services import lock_graph

    mapping, _local, peer = conflict
    job = request_mapping_reconciliation(mapping, choice="local")
    BackgroundJob.objects.filter(pk=job.pk).update(
        status="RUNNING", attempts=1, locked_by="worker", locked_at=timezone.now()
    )
    job.refresh_from_db()
    start, row_locked = Event(), Event()
    original = reconciliation._check_attempt
    calls = []

    def recovery():
        conn = connections["default"]
        try:
            assert start.wait(10)
            with transaction.atomic():
                current = BackgroundJob.objects.select_for_update().get(pk=job.pk)
                row_locked.set()
                lock_graph()  # the finalizer holds it: this is the previous inversion
                current.status = "RETRY"
                current.save(update_fields=["status", "updated_at"])
        finally:
            conn.close()

    def check():
        calls.append(True)
        if len(calls) == 2:
            start.set()
            assert row_locked.wait(10)
        original()

    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(recovery)
        try:
            with job_context(job), patch.object(reconciliation, "_check_attempt", check):
                with pytest.raises(DatabaseError, match="could not obtain lock"):
                    sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
        finally:
            start.set()
        waiting.result(timeout=10)
    mapping.refresh_from_db()
    assert mapping.state == "CONFLICT" and mapping.reconciliation["phase"] == "sending"
    current = BackgroundJob.claim("recovered-worker")
    assert current.pk == job.pk
    with job_context(current):
        assert (
            sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"]).state
            == "SYNCED"
        )
    assert peer.puts == 1


def test_private_intent_does_not_rebuild_inbox_and_legacy_job_retry_is_idempotent(conflict):
    from integrations.jobs import reconcile_mapping_job
    from integrations.serializers import ExternalMappingSerializer
    from work import reconciliation

    mapping, _local, peer = conflict
    with patch.object(
        reconciliation, "reconcile_operational_tasks", wraps=reconciliation.reconcile_operational_tasks
    ) as inbox:
        request_mapping_reconciliation(mapping, choice="local")
        assert not inbox.called
        result = sync.reconcile_mapping(mapping, "local", peer)
        assert inbox.call_count == 1
    assert "reconciliation" not in ExternalMappingSerializer(result).data
    puts, gets = peer.puts, peer.gets
    with patch("integrations.jobs.client_for", return_value=peer), patch("integrations.jobs.close_client"):
        assert reconcile_mapping_job({"mapping_id": str(mapping.pk), "choice": "local"})["state"] == "SYNCED"
    assert (peer.puts, peer.gets) == (puts, gets)


def test_another_writer_changing_mapping_state_is_not_overwritten_after_http(conflict):
    mapping, _local, peer = conflict
    baseline = deepcopy(mapping.baseline_local)

    def changed():
        current = ExternalMapping.objects.get(pk=mapping.pk)
        current.state = "ERROR"
        current.last_error = "Independent synchronization failure"
        current.save(update_fields=["state", "last_error", "updated_at"])

    peer.during_get = changed
    result = sync.reconcile_mapping(mapping, "local", peer)
    assert result.state == "ERROR"
    assert result.last_error == "Independent synchronization failure"
    assert result.baseline_local == baseline
    assert result.reconciliation["phase"] == "review"


@pytest.mark.parametrize("sent", [False, True])
def test_revoked_requester_can_be_replaced_by_an_authorized_operator(conflict, user_factory, sent):
    mapping, local, peer = conflict
    first, second = user_factory(), user_factory()
    role = AccessRole.objects.create(code="GLPI_TRANSFER", name="Recovery operators")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["operation.synced-data.read", "operation.synced-data.execute"])
    )
    for actor in (first, second):
        RoleAssignment.objects.create(user=actor, role=role)
    token = audit_actor_id.set(first.pk)
    try:
        old_job = request_mapping_reconciliation(mapping, choice="local")
        if sent:
            with (
                patch.object(peer, "get", side_effect=GLPIError("Uncertain readback")),
                pytest.raises(GLPIError),
            ):
                sync.reconcile_mapping(mapping, "local", peer, resolution_id=old_job.payload["resolution_id"])
    finally:
        audit_actor_id.reset(token)
    RoleAssignment.objects.filter(user=first, role=role).delete()
    token = audit_actor_id.set(second.pk)
    try:
        choice = "local" if sent else "external"
        if sent:
            with pytest.raises(ValidationError, match="already pending"):
                request_mapping_reconciliation(mapping, choice="external")
        # Losing the enqueue transaction must also undo the takeover and its audit.
        with pytest.raises(RuntimeError), transaction.atomic():
            request_mapping_reconciliation(mapping, choice=choice)
            raise RuntimeError("Abort takeover")
        mapping.refresh_from_db()
        assert mapping.reconciliation["id"] == old_job.payload["resolution_id"]
        new_job = request_mapping_reconciliation(mapping, choice=choice)
        assert new_job.pk != old_job.pk
        mapping.refresh_from_db()
        assert mapping.reconciliation["actor_id"] == second.pk
        assert mapping.reconciliation["previous_id"] == old_job.payload["resolution_id"]
        assert mapping.reconciliation["phase"] == ("sending" if sent else "prepared")
        result = sync.reconcile_mapping(mapping, choice, peer, resolution_id=new_job.payload["resolution_id"])
        assert result.state == "SYNCED"
        assert peer.puts == (1 if sent else 0)
        local.refresh_from_db()
        assert local.legal_name == ("Local choice" if sent else "Remote")
    finally:
        audit_actor_id.reset(token)
    from integrations.jobs import reconcile_mapping_job

    token = audit_actor_id.set(first.pk)
    try:
        with patch("integrations.jobs.client_for") as client:
            assert reconcile_mapping_job(old_job.payload)["superseded"]
            assert reconcile_mapping_job({"mapping_id": str(mapping.pk), "choice": "local"})["superseded"]
            client.assert_not_called()
    finally:
        audit_actor_id.reset(token)


def test_uncertain_send_with_later_local_edit_reads_back_before_replacing_conflict(conflict):
    mapping, local, peer = conflict
    job = request_mapping_reconciliation(mapping, choice="local")
    with patch.object(peer, "get", side_effect=GLPIError("Uncertain readback")), pytest.raises(GLPIError):
        sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    local.legal_name = "Edit while awaiting recovery"
    local.save()
    with patch.object(peer, "get", wraps=peer.get) as readback:
        result = sync.reconcile_mapping(mapping, "local", peer, resolution_id=job.payload["resolution_id"])
    assert readback.call_count == 1
    assert peer.puts == 1
    assert result.state == "CONFLICT" and result.reconciliation["phase"] == "review"
    assert result.conflict["local"]["legal_name"] == "Edit while awaiting recovery"
    assert result.conflict["external"]["legal_name"] == "Local choice"


@pytest.mark.postgres
def test_revocation_and_takeover_during_http_fences_the_old_worker(conflict, user_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections
    from django.utils import timezone

    from core.telemetry import job_context
    from integrations.jobs import reconcile_mapping_job

    mapping, _local, peer = conflict
    first, second = user_factory(), user_factory()
    role = AccessRole.objects.create(code="GLPI_LIVE_TRANSFER", name="Concurrent recovery operators")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["operation.synced-data.read", "operation.synced-data.execute"])
    )
    for actor in (first, second):
        RoleAssignment.objects.create(user=actor, role=role)
    token = audit_actor_id.set(first.pk)
    try:
        old = request_mapping_reconciliation(mapping, choice="local")
    finally:
        audit_actor_id.reset(token)
    BackgroundJob.objects.filter(pk=old.pk).update(
        status="RUNNING", attempts=1, locked_by="old-worker", locked_at=timezone.now()
    )
    old.refresh_from_db()
    entered, release = Event(), Event()

    def wait():
        entered.set()
        assert release.wait(15)

    peer.during_get = wait

    def worker():
        try:
            with job_context(old):
                result = reconcile_mapping_job(old.payload)
                old.succeed(result)
                return result
        finally:
            connections["default"].close()

    with patch("integrations.jobs.client_for", return_value=peer), patch("integrations.jobs.close_client"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(worker)
            try:
                assert entered.wait(15)
                RoleAssignment.objects.filter(user=first, role=role).delete()
                token = audit_actor_id.set(second.pk)
                try:
                    new = request_mapping_reconciliation(mapping, choice="local")
                    assert new.pk != old.pk
                finally:
                    audit_actor_id.reset(token)
            finally:
                release.set()
            assert running.result(timeout=15)["superseded"]
        old.refresh_from_db()
        assert old.status == "SUCCEEDED" and old.result["superseded"]
        peer.during_get = lambda: None
        claimed = BackgroundJob.claim("successor")
        assert claimed.pk == new.pk
        with job_context(claimed):
            result = reconcile_mapping_job(claimed.payload)
            claimed.succeed(result)
        assert result["state"] == "SYNCED" and "superseded" not in result
    assert peer.puts == 1
