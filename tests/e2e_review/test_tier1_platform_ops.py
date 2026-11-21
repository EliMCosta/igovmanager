"""Tier 1 (Category-Partition Happy Path) opaque-box E2E tests for Features #1–#5."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pyotp
import pytest
import yaml
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from config.settings import env_bool
from core.access_control import granular_codes_for_capability
from core.encryption import decrypt
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    Role,
    RoleAssignment,
    TotpEnrollmentAuthorization,
    UserIdentity,
)
from core.outbound import normalized_origin, pinned_request, resolve_destination
from core.scheduler import schedule_periodic_jobs
from core.sessions import ACTIVE, STARTED
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    GLPIWebhookSubscription,
    SyncDirection,
    SyncState,
    WebhookEvent,
)
from integrations.operational_models import OperationalRecord
from integrations.operations import import_record
from tests.e2e_review.conftest import glpi_webhook_headers, mcp_rpc_call, release_signed_headers
from work.models import Project, Task

# =============================================================================
# Feature #1: Platform Config & Entrypoints (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_health_endpoints_return_ok_without_auth(client):
    """F1-T1-01: Anonymous GET/HEAD on /account/live|ready|health/ return 200 and no-store."""
    live = client.get("/account/live/")
    assert live.status_code == 200
    assert live["Cache-Control"] == "no-store"
    assert live.json() == {"status": "ok"}

    for path in ("/account/ready/", "/account/health/"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"
        assert resp.json() == {"status": "ok", "database": "ok"}
        head = client.head(path)
        assert head.status_code == 200
        assert head["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_api_root_schema_and_docs_accessible_to_authenticated_user(client, user_factory):
    """F1-T1-02: Authenticated user can discover /api/v1/, OpenAPI schema, and sidecar Swagger UI."""
    user = user_factory(role=Role.VIEWER, username="f1_api_viewer")
    client.force_login(user)

    root = client.get("/api/v1/")
    assert root.status_code == 200
    root_data = root.json()
    assert "tasks" in root_data
    assert "portfolio/projects" in root_data
    assert client.get("/api/v1/?format=json").status_code == 200

    schema = client.get("/api/v1/schema/?format=json")
    assert schema.status_code == 200
    schema_doc = schema.json()
    assert schema_doc["openapi"].startswith("3.")
    assert "/api/v1/tasks/" in schema_doc["paths"]
    assert "components" in schema_doc

    docs = client.get("/api/v1/docs/")
    assert docs.status_code == 200
    body = docs.content.decode()
    assert "swagger-ui" in body.lower()


@pytest.mark.django_db
def test_api_collection_uses_page_size_50_and_security_headers(client, unit, user_factory):
    """F1-T1-03: Collection endpoints paginate at 50 items and emit security headers."""
    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="f1_pag_mgr")
    for idx in range(51):
        Task.objects.create(title=f"F1 Paginated Task {idx}", unit=unit, assignee=user, created_by=user)

    client.force_login(user)
    resp = client.get("/api/v1/tasks/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] >= 51
    assert len(data["results"]) == 50
    assert data["next"] is not None
    assert data["previous"] is None

    assert resp["X-Frame-Options"] == "DENY"
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert resp["Referrer-Policy"] == "same-origin"
    assert "default-src 'self'" in resp["Content-Security-Policy"]


@pytest.mark.django_db
def test_csrf_endpoint_and_language_preference_update(user_factory):
    """F1-T1-04: /account/csrf/ issues token and POST /account/language/ persists preference."""
    user = user_factory(role=Role.VIEWER, username="f1_lang_user")
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(user)

    csrf_resp = csrf_client.get("/account/csrf/")
    assert csrf_resp.status_code == 200
    token = csrf_resp.json()["token"]
    assert token

    lang_resp = csrf_client.post(
        "/account/language/",
        {"language": "pt-br", "next": "/account/session/"},
        HTTP_X_CSRFTOKEN=token,
    )
    assert lang_resp.status_code == 302
    assert lang_resp["Location"] == "/account/session/"
    assert UserIdentity.objects.get(user=user).preferred_language == "pt-br"
    assert csrf_client.get("/jsi18n/").status_code == 200


@pytest.mark.django_db
def test_django_system_check_and_openapi_schema_validation_pass(monkeypatch):
    """F1-T1-05: Django check, OpenAPI SchemaGenerator, and env_bool parsing succeed cleanly."""
    call_command("check")
    schema = SchemaGenerator().get_schema(request=None, public=True)
    assert schema["info"]["version"] == "1.0.0"
    assert len(schema["paths"]) > 10

    for truthy in ("1", "true", "TRUE", "Yes", "on"):
        monkeypatch.setenv("E2E_BOOL_TEST", truthy)
        assert env_bool("E2E_BOOL_TEST", default=False) is True
    for falsy in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("E2E_BOOL_TEST", falsy)
        assert env_bool("E2E_BOOL_TEST", default=True) is False


# =============================================================================
# Feature #2: Core Identity, RBAC, SoD & Security (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_unit_scope_read_inherits_subtree_write_stays_on_assigned_unit(e2e_unit_tree, user_factory):
    """F2-T1-01: Subtree read inherits downward while writes are restricted to the assigned unit."""
    root = e2e_unit_tree["root"]
    child = e2e_unit_tree["child"]
    sibling = e2e_unit_tree["sibling"]

    parent_mgr = user_factory(role=Role.PROJECT_MANAGER, unit=root, username="f2_parent_mgr")
    child_mgr = user_factory(role=Role.PROJECT_MANAGER, unit=child, username="f2_child_mgr")
    sib_mgr = user_factory(role=Role.PROJECT_MANAGER, unit=sibling, username="f2_sib_mgr")

    start = date.today()
    end = start + timedelta(days=30)
    p_root = Project.objects.create(
        code="E2E-P-ROOT",
        title="Root Unit Project",
        description="Root scope",
        unit=root,
        manager=parent_mgr,
        created_by=parent_mgr,
        planned_start=start,
        planned_end=end,
    )
    p_child = Project.objects.create(
        code="E2E-P-CHILD",
        title="Child Unit Project",
        description="Child scope",
        unit=child,
        manager=child_mgr,
        created_by=child_mgr,
        planned_start=start,
        planned_end=end,
    )
    p_sib = Project.objects.create(
        code="E2E-P-SIB",
        title="Sibling Unit Project",
        description="Sibling scope",
        unit=sibling,
        manager=sib_mgr,
        created_by=sib_mgr,
        planned_start=start,
        planned_end=end,
    )

    parent_client = Client()
    parent_client.force_login(parent_mgr)
    parent_ids = {row["id"] for row in parent_client.get("/api/v1/portfolio/projects/").json()["results"]}
    assert str(p_root.pk) in parent_ids
    assert str(p_child.pk) in parent_ids
    assert str(p_sib.pk) not in parent_ids

    # Parent manager may create in own assigned unit, not in child or sibling unit.
    own_write = parent_client.post(
        "/api/v1/tasks/",
        json.dumps({"title": "Allowed Root Task", "unit": str(root.pk), "assignee": parent_mgr.pk}),
        content_type="application/json",
    )
    assert own_write.status_code == 201
    child_write = parent_client.post(
        "/api/v1/tasks/",
        json.dumps({"title": "Denied Child Task", "unit": str(child.pk), "assignee": child_mgr.pk}),
        content_type="application/json",
    )
    assert child_write.status_code == 403

    child_client = Client()
    child_client.force_login(child_mgr)
    child_ids = {row["id"] for row in child_client.get("/api/v1/portfolio/projects/").json()["results"]}
    assert str(p_child.pk) in child_ids
    assert str(p_root.pk) not in child_ids
    assert str(p_sib.pk) not in child_ids


@pytest.mark.django_db
def test_valid_non_conflicting_role_assignments_and_custom_role_capabilities(client, unit, user_factory):
    """F2-T1-02: Compatible roles coexist, custom AccessRole grants capabilities, built-ins are protected."""
    from governance.models import (
        GovernanceBody,
        PlanningCycle,
        PlanningMode,
        PlanningScope,
        PlanningTemplate,
    )

    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="f2_compat_user")
    RoleAssignment.objects.create(user=user, role_id=Role.CONTRACT_MANAGER, unit=unit)

    chair = user_factory(role=Role.GOVERNANCE_MANAGER, username="f2_compat_chair")
    body = GovernanceBody.objects.create(
        code="E2E-F2-BODY",
        name="E2E Planning Body",
        mandate="Test planning read capability",
        chair=chair,
    )
    cycle = PlanningCycle.objects.create(
        code="E2E-F2-CYCLE",
        title="E2E Custom Role Cycle",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS,
        template=PlanningTemplate.objects.get(code="STANDARD"),
        owner=chair,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=chair,
    )
    cycle.covered_units.add(unit)

    client.force_login(user)
    assert client.get(reverse("management:planning-list")).status_code == 403
    assert client.get(f"/api/v1/management/planning/cycles/{cycle.pk}/").status_code == 404

    custom_role = AccessRole.objects.create(code="E2E_CUSTOM_PLANNER", name="E2E Custom Planner")
    caps = Capability.objects.filter(code__in=["governance.planning.read", "governance.planning.create"])
    assert caps.count() == 2
    custom_role.capabilities.set(caps)
    RoleAssignment.objects.create(user=user, role=custom_role, unit=unit)

    assert user.role_assignments.count() == 3
    assert AccessRole.objects.get(pk=Role.ADMIN).protected is True
    assert AccessRole.objects.get(pk=Role.AUDITOR).protected is True

    assert client.get(reverse("management:planning-list")).status_code == 200
    cycle_api = client.get(f"/api/v1/management/planning/cycles/{cycle.pk}/")
    assert cycle_api.status_code == 200
    assert cycle_api.json()["code"] == "E2E-F2-CYCLE"


@pytest.mark.django_db
def test_login_initializes_session_clocks_and_mutation_renews_idle(client, user_factory):
    """F2-T1-03: Login sets nonpersistent cookie and session clocks; POST mutation renews idle only."""
    user = user_factory(role=Role.VIEWER, username="f2_session_user")
    login_resp = client.post(
        "/account/login/",
        {"username": user.username, "password": "correct-horse-battery-staple"},
    )
    assert login_resp.status_code == 302
    cookie = login_resp.cookies["sessionid"]
    assert cookie["expires"] == ""
    assert cookie["max-age"] == ""

    status_resp = client.get("/account/session/")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert status_data["user"] == str(user.pk)
    assert 0 < status_data["idle"] <= 1800
    assert 0 < status_data["absolute"] <= 28800
    assert status_data["csrf"]

    session = client.session
    now = time.time()
    session[STARTED] = now - 300
    original_started = session[STARTED]
    aged_active = now - 120
    session[ACTIVE] = aged_active
    session.save()

    pref_resp = client.post("/account/preferences/", {"theme": "dark", "density": "compact"})
    assert pref_resp.status_code == 204
    assert UserIdentity.objects.get(user=user).theme == "dark"
    assert UserIdentity.objects.get(user=user).density == "compact"
    assert client.session[STARTED] == original_started
    assert client.session[ACTIVE] > aged_active


@pytest.mark.django_db
def test_superuser_totp_enrollment_and_service_token_api_access(
    client, unit, user_factory, e2e_service_token_factory
):
    """F2-T1-04: Superuser enrolls TOTP via /account/mfa/setup/ and service token calls API without CSRF."""
    su = user_factory(superuser=True, username="f2_totp_admin")
    TotpEnrollmentAuthorization.objects.create(
        user=su,
        expires_at=timezone.now() + timedelta(minutes=15),
    )
    login_resp = client.post(
        "/account/login/",
        {"username": su.username, "password": "correct-horse-battery-staple"},
    )
    assert login_resp.status_code == 302
    assert reverse("totp-setup") in login_resp["Location"]

    setup_page = client.get(reverse("totp-setup"))
    assert setup_page.status_code == 200
    qr_resp = client.get(reverse("totp-setup-qr"))
    assert qr_resp.status_code == 200
    assert qr_resp["Content-Type"] == "image/svg+xml"

    grouped_secret = setup_page.context["grouped_secret"]
    secret = grouped_secret.replace(" ", "")
    code = pyotp.TOTP(secret).now()
    enrolled = client.post(reverse("totp-setup"), {"totp": code})
    assert enrolled.status_code == 302
    assert client.get("/api/v1/settings/users/").status_code == 200

    # Service account token authentication bypasses CSRF on API writes and logs key_id.
    owner = user_factory(role=Role.ADMIN, username="f2_sa_owner")
    sa, token, raw = e2e_service_token_factory(owner, role=Role.PROJECT_MANAGER, unit=unit, allow_write=True)
    assert raw.startswith("gtc_sa_")

    api_client = Client(enforce_csrf_checks=True)
    created = api_client.post(
        "/api/v1/tasks/",
        json.dumps({"title": "Token Created Task", "unit": str(unit.pk), "assignee": sa.user.pk}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert created.status_code == 201
    token.refresh_from_db()
    assert token.last_used_at is not None


@pytest.mark.django_db
def test_encrypted_field_roundtrip_and_approved_https_outbound_resolution():
    """F2-T1-05: EncryptedTextField stores v1: ciphertext in DB and outbound resolves pinned IP."""
    plaintext_secret = "super-secret-app-token-value"
    conn = GLPIConnection.objects.create(
        name="E2E Encrypted GLPI",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token=plaintext_secret,
        user_token="user-tok-123",
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT app_token FROM integrations_glpiconnection WHERE id = %s", [str(conn.pk).replace("-", "")]
        )
        row = cursor.fetchone()
    assert row is not None
    raw_stored = row[0]
    assert raw_stored.startswith("v1:")
    assert plaintext_secret not in raw_stored
    assert decrypt(raw_stored) == plaintext_secret
    conn.refresh_from_db()
    assert conn.app_token == plaintext_secret

    assert normalized_origin("HTTPS://GLPI.EXAMPLE:443/api") == "https://glpi.example"
    with patch(
        "core.outbound.socket.getaddrinfo",
        return_value=[(0, 0, 0, "", ("93.184.216.34", 443))],
    ):
        pinned_ip = resolve_destination(
            "https://glpi.example/apirest.php",
            allowed={"https://glpi.example"},
            private=set(),
        )
    assert pinned_ip == "93.184.216.34"
    pinned_url, headers, extensions = pinned_request("https://glpi.example/apirest.php", pinned_ip)
    assert pinned_url.host == "93.184.216.34"
    assert headers["Host"] == "glpi.example"
    assert extensions["sni_hostname"] == "glpi.example"


# =============================================================================
# Feature #3: Core Audit, Jobs, Scheduler & MCP (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_audit_events_form_verifiable_sha256_chain_and_redact_secrets(user_factory, capsys):
    """F3-T1-01: AuditEvent chains SHA-256 hashes, redacts sensitive keys, and passes verify_audit."""
    actor = user_factory(role=Role.VIEWER, username="f3_audit_actor")
    first = AuditEvent.append(
        action="E2E_FIRST_EVENT",
        object_type="core.user",
        object_id=str(actor.pk),
        actor=actor,
        metadata={"secret": "raw-secret", "password": "pw", "api_key": "k", "safe": "ok"},
    )
    second = AuditEvent.append(
        action="E2E_SECOND_EVENT",
        object_type="core.user",
        object_id=str(actor.pk),
        actor=actor,
        metadata={"note": "follow-up"},
    )
    assert second.previous_hash == first.entry_hash
    assert first.metadata["secret"] == "<protected: omitted>"
    assert first.metadata["password"] == "<protected: omitted>"
    assert first.metadata["api_key"] == "<protected: omitted>"
    assert first.metadata["safe"] == "ok"

    call_command("verify_audit")
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["head_id"] == second.pk
    assert out["head_hash"] == second.entry_hash


@pytest.mark.django_db
def test_background_job_enqueue_unique_key_claim_and_succeed():
    """F3-T1-02: BackgroundJob deduplicates by unique_key, claims with lock, and succeeds cleanly."""
    job, created = BackgroundJob.enqueue(
        "export.generate",
        {"resource": "CONTRACTS"},
        unique_key="e2e-unique-job-1",
    )
    assert created is True
    dup, created_again = BackgroundJob.enqueue(
        "export.generate",
        {"resource": "CONTRACTS"},
        unique_key="e2e-unique-job-1",
    )
    assert created_again is False
    assert dup.pk == job.pk

    claimed = BackgroundJob.claim("e2e-worker-1")
    assert claimed is not None
    assert claimed.pk == job.pk
    assert claimed.status == JobStatus.RUNNING
    assert claimed.attempts == 1
    assert claimed.locked_by == "e2e-worker-1"

    claimed.succeed({"rows": 12})
    claimed.refresh_from_db()
    assert claimed.status == JobStatus.SUCCEEDED
    assert claimed.result == {"rows": 12}
    assert claimed.locked_at is None
    assert claimed.locked_by == ""
    assert claimed.finished_at is not None


@pytest.mark.django_db
def test_operator_requeues_dead_job_with_audited_reason(client, user_factory):
    """F3-T1-03: Operator retries a DEAD job via management endpoint with audited reason."""
    retry_role = AccessRole.objects.create(code="E2E_JOB_RETRY", name="E2E Job Retry")
    retry_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.JOBS_RETRY))
    )
    operator = user_factory(role=retry_role, username="f3_queue_operator")
    job = BackgroundJob.objects.create(
        job_type="export.generate",
        payload={"resource": "CONTRACTS"},
        status=JobStatus.DEAD,
        attempts=8,
        max_attempts=8,
        last_error="Simulated failure",
        finished_at=timezone.now(),
    )
    client.force_login(operator)
    resp = client.post(
        reverse("management:job-retry", args=[job.pk]),
        {"reason": "Downstream recovered"},
    )
    assert resp.status_code == 302
    job.refresh_from_db()
    assert job.status == JobStatus.RETRY
    assert job.attempts == 0
    assert job.finished_at is None

    audit = AuditEvent.objects.filter(
        action="BACKGROUND_JOB_RETRY",
        object_id=str(job.pk),
    ).latest("id")
    assert audit.actor_id == operator.pk
    assert audit.metadata["reason"] == "Downstream recovered"


@pytest.mark.django_db
def test_scheduler_enqueues_periodic_jobs_and_runworker_once_completes(monkeypatch, tmp_path):
    """F3-T1-04: schedule_periodic_jobs() is idempotent and runworker --once executes cleanly."""
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(tmp_path / "worker-heartbeat.json"))

    first_count = schedule_periodic_jobs()
    assert first_count >= 18
    second_count = schedule_periodic_jobs()
    assert second_count == 0

    # Mark periodic jobs future/succeeded except one safe export.purge job so runworker --once handles it.
    BackgroundJob.objects.exclude(job_type="export.purge").update(status=JobStatus.SUCCEEDED)
    call_command("runworker", "--once")
    purge_job = BackgroundJob.objects.get(job_type="export.purge")
    assert purge_job.status == JobStatus.SUCCEEDED
    assert (tmp_path / "worker-heartbeat.json").is_file()


@pytest.mark.django_db
def test_mcp_initialize_list_describe_get_and_oauth_metadata(client, unit, user_factory, e2e_mcp_key_factory):
    """F3-T1-05: OAuth metadata and /mcp JSON-RPC initialize, list, describe, and get work end-to-end."""
    prm = client.get("/.well-known/oauth-protected-resource")
    assert prm.status_code == 200
    assert prm.json()["bearer_methods_supported"] == ["header"]

    asm = client.get("/.well-known/oauth-authorization-server")
    assert asm.status_code == 200
    assert asm.json()["code_challenge_methods_supported"] == ["S256"]

    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="f3_mcp_user")
    Task.objects.create(title="MCP Visible Task", unit=unit, assignee=user, created_by=user)
    _token, raw = e2e_mcp_key_factory(user, allow_write=False)
    assert raw.startswith("gtc_mcp_")

    init_resp = mcp_rpc_call(
        client,
        raw,
        "initialize",
        {"protocolVersion": "2025-11-25"},
        protocol_version="2025-11-25",
    )
    assert init_resp.status_code == 200
    assert init_resp.json()["result"]["protocolVersion"] == "2025-11-25"

    tools_resp = mcp_rpc_call(client, raw, "tools/list", msg_id=2)
    tool_names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
    assert "list_collections" in tool_names
    assert "write" not in tool_names

    collections_resp = mcp_rpc_call(client, raw, "tools/call", {"name": "list_collections"}, msg_id=3)
    coll_text = collections_resp.json()["result"]["content"][0]["text"]
    _status_line, _, coll_json = coll_text.partition("\n")
    collections = json.loads(coll_json)
    assert "tasks" in collections
    assert not any(k.startswith(("settings/", "integrations/")) for k in collections)

    desc_resp = mcp_rpc_call(
        client,
        raw,
        "tools/call",
        {"name": "describe_collection", "arguments": {"collection": "tasks"}},
        msg_id=4,
    )
    assert desc_resp.json()["result"]["isError"] is False

    get_resp = mcp_rpc_call(
        client, raw, "tools/call", {"name": "get", "arguments": {"path": "tasks"}}, msg_id=5
    )
    assert get_resp.json()["result"]["isError"] is False
    assert "MCP Visible Task" in get_resp.json()["result"]["content"][0]["text"]


# =============================================================================
# Feature #4: Integrations (GLPI, Operations, Release Transport) (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_glpi_connection_and_webhook_subscription_api_hide_secrets(client, user_factory):
    """F4-T1-01: GLPI connection & webhook subscription APIs mask secrets on read and return once on rotate."""
    admin = user_factory(role=Role.ADMIN, username="f4_integ_admin")
    client.force_login(admin)

    create_conn = client.post(
        "/api/v1/settings/integrations/glpi/",
        json.dumps(
            {
                "name": "E2E GLPI 10",
                "base_url": "https://glpi.example/",
                "supplier_tax_country": "BR",
                "version": GLPIVersion.V10,
                "app_token": "app-secret-1",
                "user_token": "user-secret-1",
                "webhook_secret": "hook-secret-1",
            }
        ),
        content_type="application/json",
    )
    assert create_conn.status_code == 201
    conn_id = create_conn.json()["id"]

    conn_detail = client.get(f"/api/v1/settings/integrations/glpi/{conn_id}/").json()
    for secret_key in ("app_token", "user_token", "client_secret", "oauth_password", "webhook_secret"):
        assert secret_key not in conn_detail

    create_sub = client.post(
        "/api/v1/settings/integrations/webhook-subscriptions/",
        json.dumps({"connection": conn_id, "item_type": "Ticket", "enabled": True}),
        content_type="application/json",
    )
    assert create_sub.status_code == 201
    assert "no-store" in create_sub["Cache-Control"]
    first_secret = create_sub.json()["secret"]
    assert first_secret
    sub_id = create_sub.json()["id"]

    sub_get = client.get(f"/api/v1/settings/integrations/webhook-subscriptions/{sub_id}/")
    assert sub_get.status_code == 200
    assert "secret" not in sub_get.json()

    rotated = client.post(f"/api/v1/settings/integrations/webhook-subscriptions/{sub_id}/rotate/")
    assert rotated.status_code == 200
    assert "no-store" in rotated["Cache-Control"]
    assert rotated.json()["secret"] != first_secret


@pytest.mark.django_db
def test_glpi_webhook_accepts_signed_payload_and_deduplicates(client):
    """F4-T1-02: Signed GLPI webhook creates 1 event + 1 job and deduplicates identical redeliveries."""
    conn = GLPIConnection.objects.create(
        name="E2E Webhook GLPI",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        webhook_secret="e2e-webhook-secret-value",
    )
    sub = GLPIWebhookSubscription.objects.create(connection=conn, item_type="Computer", enabled=True)

    body = json.dumps({"event": "item_update", "item": {"id": 42}}).encode()
    headers = glpi_webhook_headers(sub.secret, body)
    url = reverse("integrations:glpi-subscription-webhook", args=[conn.pk, sub.pk])

    first = client.post(url, body, content_type="application/json", **headers)
    assert first.status_code == 202
    assert first.json() == {"accepted": True, "duplicate": False}

    second = client.post(url, body, content_type="application/json", **headers)
    assert second.status_code == 202
    assert second.json() == {"accepted": True, "duplicate": True}
    assert WebhookEvent.objects.filter(connection=conn).count() == 1
    assert BackgroundJob.objects.filter(job_type="glpi.process_webhook").count() == 1


@pytest.mark.django_db
def test_external_mapping_conflict_reconciliation_dispatches_job(client, user_factory):
    """F4-T1-03: Reconciling a CONFLICT ExternalMapping dispatches glpi.reconcile_mapping job."""
    role = AccessRole.objects.create(code="E2E_SYNC_MGR", name="E2E Sync Manager")
    role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.SYNCED_DATA_MANAGE))
    )
    user = user_factory(role=role, username="f4_sync_mgr")

    conn = GLPIConnection.objects.create(
        name="E2E Bidir GLPI",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        direction=SyncDirection.BIDIRECTIONAL,
        app_token="app",
        user_token="user",
    )
    mapping = ExternalMapping.objects.create(
        connection=conn,
        entity_type="SUPPLIER",
        external_type="Supplier",
        external_id="101",
        state=SyncState.CONFLICT,
        conflict={"local": {"name": "Local Co"}, "external": {"name": "External Co"}},
    )

    client.force_login(user)
    resp = client.post(
        f"/api/v1/settings/integrations/mappings/{mapping.pk}/reconcile/",
        json.dumps({"choice": "local", "confirmed": True}),
        content_type="application/json",
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    job = BackgroundJob.objects.get(pk=job_id)
    assert job.job_type == "glpi.reconcile_mapping"
    assert job.payload["choice"] == "local"


@pytest.mark.django_db
def test_operational_ingestion_projects_ticket_problem_and_change(unit, user_factory):
    """F4-T1-04: import_record projects Ticket, Problem, and Change into OperationalRecord."""
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username="f4_ops_owner")
    conn = GLPIConnection.objects.create(
        name="E2E Ops GLPI",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        operational_unit=unit,
        operational_owner=owner,
    )
    now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    ticket = import_record(
        conn,
        "Ticket",
        {
            "id": 501,
            "type": "1",
            "name": "Portal latency",
            "status": "2",
            "priority": 4,
            "date": now_iso,
            "date_mod": now_iso,
            "takeintoaccount_delay_stat": 125,
            "solve_delay_stat": 610,
        },
    )
    problem = import_record(
        conn,
        "Problem",
        {"id": 601, "name": "DB pool exhaustion", "status": "1", "date_mod": now_iso},
    )
    change = import_record(
        conn,
        "Change",
        {"id": 701, "name": "Increase connection limit", "status": "3", "date_mod": now_iso},
    )

    assert ticket.kind == "INCIDENT"
    assert ticket.response_minutes == 3
    assert ticket.resolution_minutes == 11
    assert ticket.source_url == "https://glpi.example/front/ticket.form.php?id=501"
    assert problem.kind == "PROBLEM"
    assert change.kind == "CHANGE"
    assert OperationalRecord.objects.filter(connection=conn).count() == 3


@pytest.mark.django_db
def test_release_signed_callback_updates_state_and_artifact_streams_file(client, e2e_release_bundle):
    """F4-T1-05: Signed artifact GET streams bytes and signed SUCCEEDED callback updates stage."""
    execution = e2e_release_bundle["execution"]
    executor = e2e_release_bundle["executor"]
    version = e2e_release_bundle["version"]
    stage = e2e_release_bundle["stage"]

    artifact_url = reverse("release-artifact", args=[execution.pk, version.pk])
    artifact_headers = release_signed_headers(executor.secret, artifact_url.encode())
    artifact_resp = client.get(artifact_url, **artifact_headers)
    assert artifact_resp.status_code == 200
    assert artifact_resp["Content-Type"] == "application/octet-stream"
    assert b"".join(artifact_resp.streaming_content) == e2e_release_bundle["artifact_bytes"]

    callback_payload = {
        "schema_version": execution.payload.get("schema_version", 1),
        "operation_id": str(execution.pk),
        "event_id": "e2e-evt-1",
        "sequence": 1,
        "status": "SUCCEEDED",
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item["version_id"],
                "status": "SUCCEEDED",
                "evidence": "Checksum verified and service healthy",
            }
            for item in execution.payload["items"]
        ],
    }
    callback_body = json.dumps(callback_payload).encode()
    callback_headers = release_signed_headers(executor.secret, callback_body)
    callback_url = reverse("release-callback", args=[execution.pk])
    cb_resp = client.post(callback_url, callback_body, content_type="application/json", **callback_headers)
    assert cb_resp.status_code == 202
    assert cb_resp.json() == {"accepted": True}

    execution.refresh_from_db()
    stage.refresh_from_db()
    assert execution.state == "SUCCEEDED"
    assert stage.state == "DEPLOYED"


# =============================================================================
# Feature #5: Deploy, Nginx, CI & Packaging (5 tests)
# =============================================================================


def test_nginx_default_and_tls_configs_define_all_included_variables_and_headers(repo_root: Path):
    """F5-T1-01: nginx/default.conf & nginx/tls.conf define required zones, maps, and upstream."""
    default_conf = (repo_root / "nginx" / "default.conf").read_text()
    tls_conf = (repo_root / "nginx" / "tls.conf").read_text()
    proxy_inc = (repo_root / "nginx" / "proxy_locations.inc").read_text()

    for conf_text in (default_conf, tls_conf):
        assert "upstream govtic_web" in conf_text
        assert "keys_zone=public_portal:" in conf_text
        assert "zone=api_limit:" in conf_text
        assert "zone=auth_limit:" in conf_text
        assert "zone=public_limit:" in conf_text
        assert "$has_authenticated_session" in conf_text
        assert "$govtic_forwarded_proto" in conf_text
        assert "$govtic_hsts" in conf_text

    assert "proxy_cache_bypass $has_authenticated_session;" in proxy_inc
    assert "location ~ ^/indicators(?:/|$)" in proxy_inc
    assert "return 404;" in proxy_inc


def test_ci_workflow_runs_required_python_and_asset_gates(repo_root: Path):
    """F5-T1-02: CI workflow defines required Python lint/check/schema/pytest and asset gates."""
    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text())
    python_runs = "\n".join(str(step.get("run", "")) for step in ci["jobs"]["python"]["steps"])
    for cmd in (
        "ruff check .",
        "ruff format --check .",
        "makemigrations --check --dry-run",
        "manage.py check",
        "spectacular --validate",
        "pytest",
    ):
        assert cmd in python_runs

    assets_runs = "\n".join(str(step.get("run", "")) for step in ci["jobs"]["assets"]["steps"])
    for cmd in ("npm run build", "git diff --exit-code -- static/", "diagrams:check"):
        assert cmd in assets_runs


def test_pyproject_declares_core_packages_and_release_check_guards_digests(repo_root: Path):
    """F5-T1-03: pyproject.toml packages all 6 apps and release_check.sh requires sha256 digests."""
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text())
    assert pyproject["project"]["requires-python"] == ">=3.13,<3.15"
    assert pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "config",
        "core",
        "work",
        "governance",
        "compliance",
        "integrations",
    ]
    release_sh = (repo_root / "deploy" / "release_check.sh").read_text()
    assert "*@sha256:*" in release_sh
    assert "deploy.operations preflight" in release_sh
    assert "tests/acceptance tests/integration tests/e2e_review --run-browser -m browser" in release_sh


def test_locale_po_catalogs_compile_cleanly_with_msgfmt(repo_root: Path, tmp_path: Path):
    """F5-T1-04: Every tracked locale django.po compiles cleanly with msgfmt --check in tmp_path."""
    msgfmt = shutil.which("msgfmt")
    assert msgfmt is not None, "msgfmt (gettext) must be available to verify .po catalogs"
    po_files = sorted((repo_root / "locale").glob("*/LC_MESSAGES/django.po"))
    assert len(po_files) >= 3
    for po_file in po_files:
        lang = po_file.parts[-3]
        mo_out = tmp_path / f"{lang}.mo"
        proc = subprocess.run(
            [msgfmt, "--check", "-o", str(mo_out), str(po_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{po_file}: {proc.stderr}"
        assert mo_out.is_file() and mo_out.stat().st_size > 0


def test_deploy_operations_cli_and_bundle_validation_work(repo_root: Path, tmp_path: Path):
    """F5-T1-05: deploy.operations CLI --help, validate_bundle, and restore_media work cleanly."""
    from deploy.operations import Operations, checksum, validate_bundle

    help_proc = subprocess.run(
        [sys.executable, "-m", "deploy.operations", "--help"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0
    for action in (
        "preflight",
        "bootstrap",
        "backup",
        "restore",
        "upgrade",
        "rollback",
        "verify-audit",
        "drill",
    ):
        assert re.search(rf"\b{re.escape(action)}\b", help_proc.stdout)

    backup_dir = tmp_path / "backups"
    env_file = tmp_path / "ops.env"
    env_file.write_text(f"COMPOSE_PROJECT_NAME=e2etest\nBACKUP_DIR={backup_dir}\nCONTAINER_ENGINE=podman\n")
    os.chmod(env_file, 0o600)
    ops = Operations(env_file)
    assert ops.project == "e2etest"

    bundle = tmp_path / "bundle-v3"
    bundle.mkdir()
    for member in ("database.dump", "configuration.tar", "private-media.tar"):
        (bundle / member).write_bytes(f"content-{member}".encode())
    manifest = {
        "format": "govtic-backup-v3",
        "media_storage": "filesystem",
        "image": "ghcr.io/example/igovmanager@sha256:" + "a" * 64,
        "created_at": datetime.now(tz=UTC).isoformat(),
        "checksums": {
            member: checksum(bundle / member)
            for member in ("database.dump", "configuration.tar", "private-media.tar")
        },
    }
    (bundle / "MANIFEST.json").write_text(json.dumps(manifest))
    parsed = validate_bundle(bundle)
    assert parsed["format"] == "govtic-backup-v3"

    # Also verify restore_media CLI (--validate, --stage, --publish) in tmp_path.
    src_dir = tmp_path / "media_src"
    src_dir.mkdir()
    (src_dir / "doc.txt").write_text("evidence-content")
    tar_path = tmp_path / "media.tar"
    with tarfile.open(tar_path, "w") as tar:
        tar.add(src_dir / "doc.txt", arcname="evidence/doc.txt")
    media_root = tmp_path / "media_root"
    media_root.mkdir()
    restore_script = str(repo_root / "deploy" / "restore_media.py")
    assert (
        subprocess.run(
            [sys.executable, restore_script, "--validate", str(tar_path), str(media_root)], check=False
        ).returncode
        == 0
    )
    stage_res = subprocess.run(
        [sys.executable, restore_script, "--stage", str(tar_path), str(media_root)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert stage_res.returncode == 0
    staging_path = stage_res.stdout.strip()
    assert (
        subprocess.run(
            [sys.executable, restore_script, "--publish", staging_path, str(media_root)], check=False
        ).returncode
        == 0
    )
    assert (media_root / "evidence" / "doc.txt").read_text() == "evidence-content"
