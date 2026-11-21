"""Tier 2 (Boundary Value Analysis, Corner & Negative Cases) opaque-box tests for Features #1–#5."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pyotp
import pytest
import yaml
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, close_old_connections, connection, connections, transaction
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.encryption import decrypt
from core.middleware import NulQueryMiddleware
from core.models import (
    AccessRole,
    AccessToken,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    JobStatus,
    ModuleConfiguration,
    Role,
    RoleAssignment,
    SegregationRule,
    TotpCredential,
    TotpEnrollmentAuthorization,
)
from core.outbound import resolve_destination
from core.scheduler import schedule_periodic_jobs
from core.sessions import ACTIVE, STARTED
from core.sod import lock_access_changes
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
)
from integrations.operational_models import OperationalRecord
from integrations.operations import import_record
from tests.e2e_review.conftest import (
    glpi_webhook_headers,
    mcp_rpc_call,
    pkce_pair,
    release_signed_headers,
)

# =============================================================================
# Feature #1: Platform Config & Entrypoints — BVA & Negative (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_health_rejects_post_and_ready_returns_503_on_db_error(client):
    """F1-T2-01: Health middleware rejects POST with 405 and returns 503 when DB fails."""
    post_resp = client.post("/account/live/")
    assert post_resp.status_code == 405
    assert post_resp.json() == {"status": "method_not_allowed"}

    with patch("core.health.connection.cursor", side_effect=DatabaseError("db down")):
        ready_resp = client.get("/account/ready/")
        assert ready_resp.status_code == 503
        assert ready_resp.json() == {"status": "unavailable"}


@pytest.mark.django_db
def test_nul_byte_in_query_string_returns_400(client, user_factory):
    """F1-T2-02: NulQueryMiddleware rejects %00 and raw NUL bytes in QUERY_STRING with 400."""
    user = user_factory(role=Role.VIEWER, username="f1_nul_user")
    client.force_login(user)

    assert client.get("/api/v1/tasks/?q=bad%00input").status_code == 400
    assert client.get("/?next=%00").status_code == 400

    rf = RequestFactory()
    middleware = NulQueryMiddleware(lambda _req: HttpResponse("ok"))
    raw_nul_req = rf.get("/api/v1/tasks/")
    raw_nul_req.META["QUERY_STRING"] = "q=bad\x00input"
    assert middleware(raw_nul_req).status_code == 400
    clean_req = rf.get("/api/v1/tasks/", {"q": "ok"})
    assert middleware(clean_req).status_code == 200


@pytest.mark.django_db
def test_api_unknown_path_and_unauthenticated_return_structured_error(client, user_factory):
    """F1-T2-03: Unauthenticated and 404 /api/v1/ responses use the structured error envelope."""
    anon = client.get("/api/v1/tasks/")
    assert anon.status_code == 403
    anon_err = anon.json()["error"]
    assert anon_err["status"] == 403
    assert "detail" in anon_err
    assert "request_id" in anon_err

    user = user_factory(role=Role.VIEWER, username="f1_404_user")
    client.force_login(user)
    missing = client.get("/api/v1/nonexistent-collection/")
    assert missing.status_code == 404
    missing_err = missing.json()["error"]
    assert missing_err["status"] == 404
    assert "request_id" in missing_err


@pytest.mark.parametrize(
    ("env_overrides", "expected_fragment"),
    [
        ({"DJANGO_SECRET_KEY": "changeme-dev-only"}, "DJANGO_SECRET_KEY"),
        ({"BPMS_RETENTION_DAYS": "7"}, "BPMS_RETENTION_DAYS"),
        (
            {
                "CREDENTIAL_ENCRYPTION_KEYS": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
                "CREDENTIAL_ENCRYPTION_KEYS_FILE": "/tmp/nonexistent-keyfile",
            },
            "CREDENTIAL_ENCRYPTION_KEYS",
        ),
    ],
)
def test_settings_rejects_placeholder_secret_and_low_bpms_retention(
    repo_root: Path, env_overrides: dict[str, str], expected_fragment: str
):
    """F1-T2-04: config/settings.py fails closed on placeholder SECRET_KEY, retention < 8, or conflicting key env + file sources."""
    from cryptography.fernet import Fernet

    env = {
        **os.environ,
        "DJANGO_DEBUG": "true",
        "DJANGO_TEST_SQLITE": "true",
        "DJANGO_SECRET_KEY": "e2e-valid-test-signing-key-0123456789abcdef-9999",
        "CREDENTIAL_ENCRYPTION_KEYS": Fernet.generate_key().decode("ascii"),
        "DJANGO_SETTINGS_MODULE": "config.settings",
    }
    env.pop("CREDENTIAL_ENCRYPTION_KEYS_FILE", None)
    env.pop("BPMS_RETENTION_DAYS", None)
    env.update(env_overrides)

    proc = subprocess.run(
        [sys.executable, "-c", "import django; django.setup()"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "ImproperlyConfigured" in proc.stderr
    assert expected_fragment in proc.stderr


@pytest.mark.django_db
def test_disabled_module_returns_403_json_on_api_and_html_on_manage(client, unit, user_factory):
    """F1-T2-05: ModuleConfiguration disabled key returns 403 JSON on /api/ and 403 HTML on /manage/."""
    user = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="f1_mod_user")
    cfg, _ = ModuleConfiguration.objects.get_or_create(pk=1)
    cfg.disabled_keys = ["tasks"]
    cfg.save()

    client.force_login(user)
    api_resp = client.get("/api/v1/tasks/")
    assert api_resp.status_code == 403
    assert "detail" in api_resp.json()

    manage_resp = client.get(reverse("management:task-list"))
    assert manage_resp.status_code == 403
    assert "text/html" in manage_resp["Content-Type"]


# =============================================================================
# Feature #2: Core Identity, RBAC, SoD & Security — BVA & Negative (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_sod_rejects_incompatible_roles_and_protects_builtin_roles(client, unit, user_factory):
    """F2-T2-01: SoD rejects incompatible assignments (409 API & ORM), unit-scoped ADMIN, and built-in edits."""
    admin = user_factory(role=Role.ADMIN, username="f2_sod_admin")
    candidate = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="f2_sod_candidate")

    # ORM-level SoD enforcement.
    with pytest.raises(ValidationError):
        RoleAssignment.objects.create(user=candidate, role_id=Role.AUDITOR, unit=unit)

    # API-level 409 SegregationConflict payload.
    client.force_login(admin)
    conflict_resp = client.post(
        "/api/v1/settings/assignments/",
        json.dumps({"user": candidate.pk, "role": Role.AUDITOR, "unit": str(unit.pk)}),
        content_type="application/json",
    )
    assert conflict_resp.status_code == 409
    err_detail = conflict_resp.json()["error"]["detail"]
    assert candidate.username in err_detail["users"]
    assert err_detail["pairs"]

    # Unit-scoped ADMIN is forbidden.
    with pytest.raises(ValidationError):
        RoleAssignment.objects.create(user=candidate, role_id=Role.ADMIN, unit=unit)

    # SegregationRule self-conflict and active user conflict fail.
    with pytest.raises(ValidationError):
        SegregationRule.objects.create(role_a_id=Role.AUDITOR, role_b_id=Role.AUDITOR, reason="Self")

    RoleAssignment.objects.create(user=candidate, role_id=Role.PROJECT_MANAGER, unit=unit)
    with pytest.raises(ValidationError):
        SegregationRule.objects.create(
            role_a_id=Role.COMPLIANCE_MANAGER,
            role_b_id=Role.PROJECT_MANAGER,
            reason="Already held by candidate",
        )

    # Built-in AccessRole protection.
    builtin = AccessRole.objects.get(pk=Role.AUDITOR)
    with pytest.raises(ValidationError):
        builtin.delete()
    builtin.active = False
    with pytest.raises(ValidationError):
        builtin.save()
    builtin.active = True
    builtin.protected = False
    with pytest.raises(ValidationError):
        builtin.save()


@pytest.mark.django_db
def test_unit_cycle_rejected_and_invalid_analysis_scope_returns_400(client, e2e_unit_tree, user_factory):
    """F2-T2-02: OrganizationUnit rejects self-parent & cycles; invalid scope query returns 400."""
    root = e2e_unit_tree["root"]
    child = e2e_unit_tree["child"]

    root.parent = root
    with pytest.raises(ValidationError):
        root.full_clean()

    root.parent = child
    with pytest.raises(ValidationError):
        root.full_clean()

    user = user_factory(role=Role.PROJECT_MANAGER, unit=root, username="f2_scope_user")
    client.force_login(user)
    assert client.get("/api/v1/tasks/?scope_unit=not-a-uuid").status_code == 400
    assert client.get("/api/v1/tasks/?scope_mode=invalid-mode").status_code == 400


@pytest.mark.django_db
def test_session_exact_idle_absolute_expiry_and_background_get_non_renewal(client, user_factory):
    """F2-T2-03: Background GETs do not renew idle clock; exact 1800s idle & 28800s age expire with 401."""
    user = user_factory(role=Role.VIEWER, username="f2_clock_user")

    # Initialize session clocks cleanly via POST login.
    login_resp = client.post(
        "/account/login/",
        {"username": user.username, "password": "correct-horse-battery-staple"},
    )
    assert login_resp.status_code == 302
    session = client.session
    now = time.time()
    session[STARTED] = now - 2000
    near_idle = now - 1700
    session[ACTIVE] = near_idle
    session.save()

    # Background GETs (/account/session/ and HX-Request) must NOT renew ACTIVE.
    assert client.get("/account/session/").status_code == 200
    assert client.session[ACTIVE] == near_idle
    assert client.get("/manage/", HTTP_HX_REQUEST="true", follow=True).status_code == 200
    assert client.session[ACTIVE] == near_idle

    # Exact idle boundary (>= 1800s) triggers 401 + X-Session-Expired: 1.
    session = client.session
    session[ACTIVE] = time.time() - 1800
    session.save()
    expired_idle = client.get("/api/v1/tasks/")
    assert expired_idle.status_code == 401
    assert expired_idle["X-Session-Expired"] == "1"

    # Re-authenticate and test exact absolute boundary (>= 28800s) even with fresh ACTIVE.
    client.post(
        "/account/login/",
        {"username": user.username, "password": "correct-horse-battery-staple"},
    )
    session = client.session
    now = time.time()
    session[STARTED] = now - 28800
    session[ACTIVE] = now - 5
    session.save()
    expired_abs = client.get("/account/session/")
    assert expired_abs.status_code == 401
    assert expired_abs["X-Session-Expired"] == "1"


@pytest.mark.django_db
def test_totp_replay_blocked_and_invalid_revoked_readonly_tokens_rejected(
    client, unit, user_factory, e2e_service_token_factory
):
    """F2-T2-04: TOTP replay blocked, 5 enrollment failures lock out, and bad/revoked/readonly tokens fail."""
    from core.mfa import verify_and_consume_totp

    su = user_factory(superuser=True, username="f2_mfa_lock_admin")
    TotpEnrollmentAuthorization.objects.create(user=su, expires_at=timezone.now() + timedelta(minutes=15))
    client.post("/account/login/", {"username": su.username, "password": "correct-horse-battery-staple"})
    client.get(reverse("totp-setup"))
    for attempt in range(5):
        resp = client.post(reverse("totp-setup"), {"totp": "000000"})
        if attempt < 4:
            assert resp.status_code == 200
        else:
            assert resp.status_code == 302
            assert reverse("login") in resp["Location"]
    assert AuditEvent.objects.filter(action="MFA_ENROLLMENT_EXHAUSTED").exists()

    # TOTP counter replay protection on an enrolled credential.
    secret = pyotp.random_base32()
    TotpCredential.objects.create(user=su, secret=secret, confirmed_at=timezone.now(), last_counter=0)
    otp = pyotp.TOTP(secret).now()
    assert verify_and_consume_totp(su, otp) is True
    assert verify_and_consume_totp(su, otp) is False

    # Bearer token negative boundaries: forged, expired, revoked, read-only write refusal.
    owner = user_factory(role=Role.ADMIN, username="f2_tok_owner")
    _sa, token, raw = e2e_service_token_factory(
        owner, role=Role.PROJECT_MANAGER, unit=unit, allow_write=False
    )
    assert client.get("/api/v1/tasks/", HTTP_AUTHORIZATION="Bearer gtc_sa_deadbeef_forged").status_code == 401

    readonly_post = client.post(
        "/api/v1/tasks/",
        json.dumps({"title": "Blocked Write", "unit": str(unit.pk)}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert readonly_post.status_code == 403

    AccessToken.objects.filter(pk=token.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
    assert client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 401

    AccessToken.objects.filter(pk=token.pk).update(
        expires_at=timezone.now() + timedelta(days=5), revoked_at=timezone.now()
    )
    assert client.get("/api/v1/tasks/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code == 401


@pytest.mark.django_db
def test_tampered_ciphertext_and_ssrf_forbidden_networks_rejected():
    """F2-T2-05: Tampered v1: ciphertext raises ImproperlyConfigured; SSRF targets raise ValidationError."""
    with pytest.raises(ImproperlyConfigured):
        decrypt("v1:not-valid-fernet-ciphertext")
    with pytest.raises(ImproperlyConfigured):
        decrypt("plaintext-without-v1-prefix")

    for bad_url in (
        "http://glpi.example/api",
        "https://user:pass@glpi.example/api",
        "https://glpi.example/api?token=1",
        "https://evil.example/api",
    ):
        with pytest.raises(ValidationError):
            resolve_destination(bad_url, allowed={"https://glpi.example"}, private=set())

    for forbidden_ip in ("127.0.0.1", "169.254.169.254", "64:ff9b::1", "2001::1"):
        with (
            patch(
                "core.outbound.socket.getaddrinfo",
                return_value=[(0, 0, 0, "", (forbidden_ip, 443))],
            ),
            pytest.raises(ValidationError),
        ):
            resolve_destination(
                "https://glpi.example/api",
                allowed={"https://glpi.example"},
                private=set(),
            )


# =============================================================================
# Feature #3: Core Audit, Jobs, Scheduler & MCP — BVA & Negative (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_audit_event_immutable_and_verify_audit_detects_tamper_or_bad_checkpoint(user_factory):
    """F3-T2-01: AuditEvent forbids update/delete and verify_audit detects tampering or bad checkpoints."""
    actor = user_factory(role=Role.VIEWER, username="f3_tamper_actor")
    event = AuditEvent.append(
        action="E2E_IMMUTABLE",
        object_type="core.user",
        object_id=str(actor.pk),
        actor=actor,
    )
    with pytest.raises(ValidationError):
        event.save()
    with pytest.raises(ValidationError):
        event.delete()

    with pytest.raises(CommandError, match="checkpoint"):
        call_command("verify_audit", expected_id=event.pk)
    with pytest.raises(CommandError, match="mismatch"):
        call_command("verify_audit", expected_id=event.pk, expected_hash="0" * 64)

    with connection.cursor() as cursor:
        cursor.execute("UPDATE core_auditevent SET action = 'TAMPERED' WHERE id = %s", [event.pk])
    with pytest.raises(CommandError, match="integrity failure"):
        call_command("verify_audit")


@pytest.mark.django_db
def test_job_backoff_caps_at_3600s_dead_at_max_attempts_and_stale_attempt_discarded(settings):
    """F3-T2-02: BackgroundJob caps retry delay at 3600s, dies at max_attempts, and discards stale attempts."""
    job, _ = BackgroundJob.enqueue("export.generate", {"resource": "CONTRACTS"})
    for expected_delay in (30, 60, 120, 240, 480, 960, 1920):
        claimed = BackgroundJob.claim("w-backoff")
        assert claimed is not None and claimed.pk == job.pk
        before = timezone.now()
        claimed.fail(RuntimeError("boom"))
        claimed.refresh_from_db()
        assert claimed.status == JobStatus.RETRY
        actual_delay = (claimed.run_at - before).total_seconds()
        assert expected_delay - 5 <= actual_delay <= expected_delay + 5
        BackgroundJob.objects.filter(pk=job.pk).update(run_at=timezone.now() - timedelta(seconds=1))

    # 8th attempt hits max_attempts -> DEAD.
    final = BackgroundJob.claim("w-backoff")
    assert final is not None and final.attempts == 8
    final.fail(RuntimeError("final"))
    final.refresh_from_db()
    assert final.status == JobStatus.DEAD

    # Separate job: verify 3600s cap for attempts >= 9 and stale attempt discard after recover_stale().
    capped, _ = BackgroundJob.enqueue("export.generate", {"resource": "CONTRACTS"})
    BackgroundJob.objects.filter(pk=capped.pk).update(attempts=9, max_attempts=12)
    stale_worker_view = BackgroundJob.claim("w-stale")
    assert stale_worker_view is not None and stale_worker_view.attempts == 10
    before_cap = timezone.now()
    stale_worker_view.fail(RuntimeError("cap"))
    stale_worker_view.refresh_from_db()
    assert 3595 <= (stale_worker_view.run_at - before_cap).total_seconds() <= 3605

    BackgroundJob.objects.filter(pk=capped.pk).update(
        status=JobStatus.RUNNING,
        locked_at=timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 30),
        locked_by="w-stale",
        run_at=timezone.now() - timedelta(minutes=1),
    )
    assert BackgroundJob.recover_stale() >= 1
    stale_worker_view.succeed({"should": "be discarded"})
    capped.refresh_from_db()
    assert capped.status == JobStatus.RETRY
    assert capped.result == {}


def test_scheduler_advisory_lock_does_not_collide_with_access_control_lock(repo_root: Path):
    """F3-T2-03 (M1 Bug #1): Scheduler advisory lock ID MUST NOT collide with core.sod (734_821_049)."""

    def _int_value(node: ast.AST | None) -> int | None:
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            return node.value
        if (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, int)
            and not isinstance(node.operand.value, bool)
        ):
            return -node.operand.value
        return None

    def _int_constants(path: Path) -> dict[str, int]:
        consts: dict[str, int] = {}
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Assign):
                val = _int_value(node.value)
                if val is not None:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            consts[target.id] = val
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                val = _int_value(node.value)
                if val is not None:
                    consts[node.target.id] = val
        return consts

    shared_consts = _int_constants(repo_root / "core" / "models.py")
    lock_fn_re = re.compile(
        r"pg_(?:try_)?advisory_(?:xact_)?lock\s*\(\s*(%\([^)]+\)s|[^)]*?)\s*\)",
        re.IGNORECASE,
    )

    def _attr_parts(node: ast.AST) -> list[str] | None:
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Attribute):
            parent = _attr_parts(node.value)
            return [*parent, node.attr] if parent is not None else None
        return None

    def _advisory_lock_ids(path: Path) -> set[int]:
        tree = ast.parse(path.read_text())
        local_consts = _int_constants(path)
        env_ints: dict[str, int] = {**local_consts}
        model_mod_aliases: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module in {"core.models", "models"}:
                    for alias in node.names:
                        if alias.name in shared_consts:
                            env_ints[alias.asname or alias.name] = shared_consts[alias.name]
                elif node.module in {"core", None}:
                    for alias in node.names:
                        if alias.name == "models":
                            model_mod_aliases.add(alias.asname or "models")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "core.models":
                        model_mod_aliases.add(alias.asname or "core.models")

        # Local definitions take precedence over imported constants.
        env_ints.update(local_consts)

        def _resolve_int(expr: ast.AST | None) -> int | None:
            if expr is None:
                return None
            literal = _int_value(expr)
            if literal is not None:
                return literal
            if isinstance(expr, ast.Name):
                return env_ints.get(expr.id)
            if isinstance(expr, ast.Attribute) and expr.attr in shared_consts:
                parts = _attr_parts(expr.value)
                if parts is not None and (".".join(parts) in model_mod_aliases or parts[-1] == "models"):
                    return shared_consts[expr.attr]
            return None

        ids: set[int] = set()
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                continue
            if call.func.attr != "execute" or not call.args:
                continue

            sql_arg = call.args[0]
            if isinstance(sql_arg, ast.JoinedStr):
                sql_preview = "".join(
                    part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}"
                    for part in sql_arg.values
                )
                if lock_fn_re.search(sql_preview):
                    for part in sql_arg.values:
                        if isinstance(part, ast.FormattedValue):
                            resolved = _resolve_int(part.value)
                            if resolved is not None:
                                ids.add(resolved)
                continue

            if not (isinstance(sql_arg, ast.Constant) and isinstance(sql_arg.value, str)):
                continue
            match = lock_fn_re.search(sql_arg.value)
            if not match:
                continue
            inner = match.group(1).strip()
            if re.fullmatch(r"[0-9][0-9_]*", inner):
                ids.add(int(inner.replace("_", "")))
                continue

            params_node: ast.AST | None = call.args[1] if len(call.args) >= 2 else None
            if params_node is None:
                for kw in call.keywords:
                    if kw.arg == "params":
                        params_node = kw.value
                        break

            if isinstance(params_node, (ast.List, ast.Tuple)) and params_node.elts:
                resolved = _resolve_int(params_node.elts[0])
                if resolved is not None:
                    ids.add(resolved)
            elif isinstance(params_node, ast.Dict):
                named = re.fullmatch(r"%\(([a-zA-Z_][a-zA-Z0-9_]*)\)s", inner)
                if named:
                    key_name = named.group(1)
                    for key_node, val_node in zip(params_node.keys, params_node.values, strict=True):
                        if isinstance(key_node, ast.Constant) and key_node.value == key_name:
                            resolved = _resolve_int(val_node)
                            if resolved is not None:
                                ids.add(resolved)
        return ids

    sod_ids = _advisory_lock_ids(repo_root / "core" / "sod.py")
    scheduler_ids = _advisory_lock_ids(repo_root / "core" / "scheduler.py")
    assert 734_821_049 in sod_ids
    assert scheduler_ids, "Expected scheduler to guard periodic runs with a PostgreSQL advisory lock"
    assert sod_ids.isdisjoint(scheduler_ids), (
        f"Scheduler advisory lock {scheduler_ids} collides with SoD lock {sod_ids}"
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_scheduler_not_blocked_by_access_control_lock_on_postgres():
    """F3-T2-03 (Live PG): Holding lock_access_changes() in tx1 does not block schedule_periodic_jobs()."""
    BackgroundJob.objects.all().delete()
    locked = threading.Event()
    done = threading.Event()

    def _run_isolated(work):
        close_old_connections()
        try:
            return work()
        finally:
            connections.close_all()

    def _holder():
        try:
            with transaction.atomic():
                lock_access_changes()
                locked.set()
                assert done.wait(timeout=15), "Scheduler contender thread did not finish in time"
        finally:
            locked.set()

    def _scheduler_contender():
        assert locked.wait(timeout=15), "Lock holder thread did not acquire SoD lock in time"
        try:
            with transaction.atomic():
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [734_821_049])
                    assert cursor.fetchone()[0] is False
                return schedule_periodic_jobs()
        finally:
            done.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        holder_future = executor.submit(_run_isolated, _holder)
        scheduler_future = executor.submit(_run_isolated, _scheduler_contender)
        created = scheduler_future.result(timeout=20)
        holder_future.result(timeout=20)
    assert created > 0


@pytest.mark.django_db
def test_mcp_denies_settings_integrations_delete_readonly_write_and_bad_origin(
    client, unit, user_factory, e2e_mcp_key_factory
):
    """F3-T2-04: MCP refuses readonly write, settings/integrations, DELETE, bad Origin, and disabled MCP."""
    admin = user_factory(role=Role.ADMIN, username="f3_mcp_admin")
    pm = user_factory(role=Role.PROJECT_MANAGER, unit=unit, username="f3_mcp_pm")
    _ro_tok, ro_raw = e2e_mcp_key_factory(pm, allow_write=False)
    _rw_tok, rw_raw = e2e_mcp_key_factory(admin, allow_write=True)
    RoleAssignment.objects.create(user=admin, role_id=Role.PROJECT_MANAGER, unit=unit)

    # Read-only key cannot invoke write tool.
    ro_write = mcp_rpc_call(
        client,
        ro_raw,
        "tools/call",
        {"name": "write", "arguments": {"method": "POST", "path": "tasks", "data": {"title": "No"}}},
    )
    assert ro_write.status_code == 200
    assert ro_write.json()["error"]["code"] == -32602

    # Writable admin key is still blocked from settings/ and integrations/.
    for forbidden_path in ("settings/users", "integrations/glpi"):
        res = mcp_rpc_call(
            client,
            rw_raw,
            "tools/call",
            {"name": "get", "arguments": {"path": forbidden_path}},
        )
        res_data = res.json()["result"]
        assert res_data["isError"] is True
        assert res_data["content"][0]["text"] == "Settings and integrations are not available through MCP."

    # DELETE method is not allowed in write tool.
    del_res = mcp_rpc_call(
        client,
        rw_raw,
        "tools/call",
        {"name": "write", "arguments": {"method": "DELETE", "path": "tasks"}},
    )
    del_data = del_res.json()["result"]
    assert del_data["isError"] is True
    assert del_data["content"][0]["text"] == "Use POST, PATCH or PUT with an object as data."

    # Disallowed Origin header returns 403.
    bad_origin = mcp_rpc_call(client, rw_raw, "ping", origin="https://evil.example")
    assert bad_origin.status_code == 403

    # Disabling GovernanceSettings.mcp_enabled blocks MCP keys.
    from core.models import GovernanceSettings

    gov = GovernanceSettings.load()
    gov.mcp_enabled = False
    gov.save(update_fields=["mcp_enabled", "updated_at"])
    disabled_resp = mcp_rpc_call(client, rw_raw, "ping")
    assert disabled_resp.status_code == 403


@pytest.mark.django_db
def test_mcp_oauth_pkce_rejects_bad_verifier_and_code_replay_revokes_key(
    client, user_factory, e2e_mcp_key_factory
):
    """F3-T2-05: OAuth PKCE rejects mismatched verifier and auth code replay revokes issued key."""
    user = user_factory(role=Role.VIEWER, username="f3_oauth_user")
    # Ensure mcp_enabled=True
    _tok, _raw = e2e_mcp_key_factory(user, allow_write=False)

    reg = client.post(
        "/oauth/register",
        json.dumps({"client_name": "E2E Assistant", "redirect_uris": ["http://127.0.0.1:4321/cb"]}),
        content_type="application/json",
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]
    redirect_uri = "http://127.0.0.1:4321/cb"
    verifier, challenge = pkce_pair()

    client.force_login(user)
    auth_query = (
        f"?response_type=code&client_id={client_id}&redirect_uri={redirect_uri}"
        f"&code_challenge={challenge}&code_challenge_method=S256"
    )
    consent = client.post(
        reverse("management:mcp-oauth-authorize") + auth_query,
        {"name": "E2E OAuth Key", "days": 7},
    )
    assert consent.status_code == 302
    code_match = re.search(r"code=([^&]+)", consent["Location"])
    assert code_match is not None
    from urllib.parse import unquote

    auth_code = unquote(code_match.group(1))

    # Wrong PKCE verifier rejected.
    bad_exchange = client.post(
        "/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": "wrong-" + "a" * 45,
        },
    )
    assert bad_exchange.status_code == 400

    # Valid PKCE exchange issues gtc_mcp_ token.
    good_exchange = client.post(
        "/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert good_exchange.status_code == 200
    issued_raw = good_exchange.json()["access_token"]
    assert issued_raw.startswith("gtc_mcp_")

    # Replaying auth code fails AND revokes the issued token.
    replay = client.post(
        "/oauth/token",
        {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    assert replay.status_code == 400
    issued_token = AccessToken.authenticate(issued_raw)
    assert issued_token is not None
    assert issued_token.revoked_at is not None


# =============================================================================
# Feature #4: Integrations — BVA & Negative (5 tests)
# =============================================================================


@pytest.mark.django_db
def test_glpi_webhook_timestamp_300s_boundary_and_bad_signature(client):
    """F4-T2-01: GLPI webhook accepts 300s offset, rejects 301s, missing timestamp, and bad HMAC."""
    conn = GLPIConnection.objects.create(
        name="E2E Boundary Hook",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        webhook_secret="boundary-secret-xyz",
    )
    url = reverse("integrations:glpi-webhook", args=[conn.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 100}).encode()
    frozen_now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now if tz is None else frozen_now.astimezone(tz)

    now_ts = int(frozen_now.timestamp())
    with patch("integrations.views.datetime", _FrozenDateTime):
        # Exact 300s boundary is within tolerance (`> 300` rejects).
        ok_headers = glpi_webhook_headers(conn.webhook_secret, body, timestamp=now_ts - 300)
        assert client.post(url, body, content_type="application/json", **ok_headers).status_code == 202

        # 301s outside tolerance rejected with 401.
        old_headers = glpi_webhook_headers(conn.webhook_secret, body, timestamp=now_ts - 301)
        assert client.post(url, body, content_type="application/json", **old_headers).status_code == 401

        # Missing timestamp rejected with 400.
        assert client.post(url, body, content_type="application/json").status_code == 400

        # Bad signature rejected with 401.
        bad_sig = {**ok_headers, "HTTP_X_GLPI_SIGNATURE": "sha256=" + "0" * 64}
        assert client.post(url, body, content_type="application/json", **bad_sig).status_code == 401


@pytest.mark.django_db
def test_glpi_webhook_rejects_unsigned_override_long_delivery_and_bad_item(client):
    """F4-T2-02: GLPI webhook rejects unsigned routing overrides, >255 delivery IDs, bad IDs, and disabled conns."""
    conn = GLPIConnection.objects.create(
        name="E2E Bad Payload Hook",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
        webhook_secret="payload-secret-xyz",
    )
    url = reverse("integrations:glpi-webhook", args=[conn.pk])
    valid_body = json.dumps({"itemtype": "Ticket", "id": 77}).encode()

    assert (
        client.post(
            url + "?itemtype=Ticket",
            valid_body,
            content_type="application/json",
            **glpi_webhook_headers(conn.webhook_secret, valid_body),
        ).status_code
        == 400
    )
    assert (
        client.post(
            url,
            valid_body,
            content_type="application/json",
            HTTP_X_GLPI_ITEMTYPE="Ticket",
            **glpi_webhook_headers(conn.webhook_secret, valid_body),
        ).status_code
        == 400
    )
    assert (
        client.post(
            url,
            valid_body,
            content_type="application/json",
            **glpi_webhook_headers(conn.webhook_secret, valid_body, delivery="d" * 256),
        ).status_code
        == 400
    )

    bad_id_body = json.dumps({"itemtype": "Ticket", "id": "abc-not-int"}).encode()
    assert (
        client.post(
            url,
            bad_id_body,
            content_type="application/json",
            **glpi_webhook_headers(conn.webhook_secret, bad_id_body),
        ).status_code
        == 400
    )

    conn.enabled = False
    conn.save()
    assert (
        client.post(
            url,
            valid_body,
            content_type="application/json",
            **glpi_webhook_headers(conn.webhook_secret, valid_body),
        ).status_code
        == 404
    )


@pytest.mark.django_db
def test_reconcile_requires_confirmation_conflict_and_permission_and_ingestion_rejects_stale(
    client, unit, user_factory
):
    """F4-T2-03: Reconciliation enforces confirmation/permission/conflict; import_record skips stale & rejects type=9."""
    sync_role = AccessRole.objects.create(code="E2E_REC_MGR", name="E2E Reconcile Mgr")
    sync_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.SYNCED_DATA_MANAGE))
    )
    mgr = user_factory(role=sync_role, username="f4_rec_mgr")
    viewer = user_factory(role=Role.VIEWER, username="f4_rec_viewer")
    ops_owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username="f4_ops_neg_owner")

    conn = GLPIConnection.objects.create(
        name="E2E Reconcile Neg",
        base_url="https://glpi.example/",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        direction=SyncDirection.READ_ONLY,
        app_token="app",
        user_token="user",
        operational_unit=unit,
        operational_owner=ops_owner,
    )
    synced_map = ExternalMapping.objects.create(
        connection=conn,
        entity_type="SUPPLIER",
        external_type="Supplier",
        external_id="202",
        state=SyncState.SYNCED,
    )
    conflict_map = ExternalMapping.objects.create(
        connection=conn,
        entity_type="SUPPLIER",
        external_type="Supplier",
        external_id="203",
        state=SyncState.CONFLICT,
    )

    client.force_login(viewer)
    assert (
        client.post(
            f"/api/v1/settings/integrations/mappings/{conflict_map.pk}/reconcile/",
            json.dumps({"choice": "external", "confirmed": True}),
            content_type="application/json",
        ).status_code
        == 403
    )

    client.force_login(mgr)
    assert (
        client.post(
            f"/api/v1/settings/integrations/mappings/{conflict_map.pk}/reconcile/",
            json.dumps({"choice": "external", "confirmed": False}),
            content_type="application/json",
        ).status_code
        == 400
    )
    # Read-only connection rejects choice="local" with 409, and SYNCED mapping rejects reconcile.
    assert (
        client.post(
            f"/api/v1/settings/integrations/mappings/{conflict_map.pk}/reconcile/",
            json.dumps({"choice": "local", "confirmed": True}),
            content_type="application/json",
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/settings/integrations/mappings/{synced_map.pk}/reconcile/",
            json.dumps({"choice": "external", "confirmed": True}),
            content_type="application/json",
        ).status_code
        == 400
    )

    # Operational ingestion rejects invalid ticket type=9 and ignores out-of-order stale date_mod.
    with pytest.raises(ValidationError):
        import_record(conn, "Ticket", {"id": 999, "type": "9", "name": "Bad type"})

    newer_ts = "2026-10-15 12:00:00"
    older_ts = "2026-10-14 12:00:00"
    import_record(
        conn, "Ticket", {"id": 888, "type": "1", "name": "Newer Title", "status": "2", "date_mod": newer_ts}
    )
    import_record(
        conn, "Ticket", {"id": 888, "type": "1", "name": "Stale Title", "status": "2", "date_mod": older_ts}
    )
    assert OperationalRecord.objects.get(connection=conn, external_id="888").title == "Newer Title"


@pytest.mark.django_db
def test_release_callback_rejects_oversize_stale_sequence_and_digest_conflict(client, e2e_release_bundle):
    """F4-T2-04: Release callback enforces 1 MiB limit (413), stale sequence ignore, and 409 digest conflict."""
    execution = e2e_release_bundle["execution"]
    executor = e2e_release_bundle["executor"]
    url = reverse("release-callback", args=[execution.pk])

    oversize = b"{" + b'"pad":"' + b"x" * (1024 * 1024 + 10) + b'"}'
    assert (
        client.post(
            url,
            oversize,
            content_type="application/json",
            **release_signed_headers(executor.secret, oversize),
        ).status_code
        == 413
    )

    seq2 = json.dumps(
        {
            "schema_version": execution.payload.get("schema_version", 1),
            "operation_id": str(execution.pk),
            "event_id": "evt-seq2",
            "sequence": 2,
            "status": "RUNNING",
        }
    ).encode()
    assert (
        client.post(
            url,
            seq2,
            content_type="application/json",
            **release_signed_headers(executor.secret, seq2),
        ).status_code
        == 202
    )

    # Stale sequence <= 2 returns 202 ignored.
    stale_seq = json.dumps(
        {
            "schema_version": execution.payload.get("schema_version", 1),
            "operation_id": str(execution.pk),
            "event_id": "evt-seq1-late",
            "sequence": 1,
            "status": "RUNNING",
        }
    ).encode()
    stale_resp = client.post(
        url,
        stale_seq,
        content_type="application/json",
        **release_signed_headers(executor.secret, stale_seq),
    )
    assert stale_resp.status_code == 202
    assert stale_resp.json() == {"ignored": True, "reason": "stale_sequence"}

    # Reusing event_id with different body digest returns 409.
    conflict_seq = json.dumps(
        {
            "schema_version": execution.payload.get("schema_version", 1),
            "operation_id": str(execution.pk),
            "event_id": "evt-seq2",
            "sequence": 3,
            "status": "RUNNING",
        }
    ).encode()
    assert (
        client.post(
            url,
            conflict_seq,
            content_type="application/json",
            **release_signed_headers(executor.secret, conflict_seq),
        ).status_code
        == 409
    )


@pytest.mark.django_db
def test_release_artifact_rejects_wrong_version_bad_signature_and_manual_callback(client, e2e_release_bundle):
    """F4-T2-05: Release artifact rejects unknown version/bad signature; manual executor rejects callbacks."""
    execution = e2e_release_bundle["execution"]
    executor = e2e_release_bundle["executor"]
    version = e2e_release_bundle["version"]

    unknown_ver_url = reverse("release-artifact", args=[execution.pk, "00000000-0000-0000-0000-000000000099"])
    assert (
        client.get(
            unknown_ver_url, **release_signed_headers(executor.secret, unknown_ver_url.encode())
        ).status_code
        == 404
    )

    real_art_url = reverse("release-artifact", args=[execution.pk, version.pk])
    bad_art_headers = release_signed_headers(executor.secret, b"/wrong/path")
    assert client.get(real_art_url, **bad_art_headers).status_code == 401

    # Switch execution to manual executor -> callback returns 404.
    type(execution).objects.filter(pk=execution.pk).update(executor=e2e_release_bundle["manual_executor"])
    cb_url = reverse("release-callback", args=[execution.pk])
    assert client.post(cb_url, b"{}", content_type="application/json").status_code == 404


# =============================================================================
# Feature #5: Deploy, Nginx, CI & Packaging — BVA & Negative (5 tests)
# =============================================================================


_NGINX_BUILTIN_VARS = frozenset(
    {
        "scheme",
        "request_method",
        "host",
        "http_host",
        "remote_addr",
        "proxy_add_x_forwarded_for",
        "request_uri",
        "upstream_http_set_cookie",
        "upstream_cache_status",
        "upstream_http_x_request_id",
        "time_iso8601",
        "status",
        "request_time",
        "binary_remote_addr",
        "http_cookie",
        "http_x_forwarded_proto",
        "http_x_forwarded_for",
    }
)


def _strip_nginx_comments(conf_text: str) -> str:
    out: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(conf_text)
    while i < n:
        ch = conf_text[i]
        if quote is not None:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
        elif ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "#":
            while i < n and conf_text[i] != "\n":
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _defined_nginx_vars(conf_text: str) -> set[str]:
    stripped = _strip_nginx_comments(conf_text)
    defined = set(_NGINX_BUILTIN_VARS)
    for m in re.finditer(r"\bmap\s+\S+\s+\$([a-zA-Z_][a-zA-Z0-9_]*)\s*\{", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\bset\s+\$([a-zA-Z_][a-zA-Z0-9_]*)\b", stripped):
        defined.add(m.group(1))
    for m in re.finditer(r"\(\?<([a-zA-Z_][a-zA-Z0-9_]*)>", stripped):
        defined.add(m.group(1))
    return defined


def _referenced_nginx_vars(conf_text: str) -> set[str]:
    stripped = _strip_nginx_comments(conf_text)
    return set(re.findall(r"\$\{?([a-zA-Z_][a-zA-Z0-9_]*)\}?", stripped))


def test_all_nginx_configs_including_acceptance_define_referenced_variables(repo_root: Path):
    """F5-T2-01 (M1 Bug #2): Every nginx .conf MUST close all referenced $vars across itself and included .inc files."""
    inc_by_name = {
        inc_path.name: inc_path.read_text() for inc_path in sorted((repo_root / "nginx").rglob("*.inc"))
    }
    assert "proxy_locations.inc" in inc_by_name

    all_confs = [
        path
        for root_dir in (repo_root / "nginx", repo_root / "deploy")
        for path in sorted(root_dir.rglob("*.conf"))
    ]
    assert len(all_confs) >= 3

    proxy_includers = 0
    missing_by_file: dict[str, list[str]] = {}
    for conf_path in all_confs:
        conf_stripped = _strip_nginx_comments(conf_path.read_text())
        included_names = [
            Path(inc_target).name
            for inc_target in re.findall(r"\binclude\s+([^;\s]+)\s*;", conf_stripped)
            if Path(inc_target).name in inc_by_name
        ]
        if "proxy_locations.inc" in included_names:
            proxy_includers += 1

        defined = _defined_nginx_vars(conf_stripped)
        referenced = _referenced_nginx_vars(conf_stripped)
        for inc_name in included_names:
            inc_text = inc_by_name[inc_name]
            defined |= _defined_nginx_vars(inc_text)
            referenced |= _referenced_nginx_vars(inc_text)

        missing = sorted(referenced - defined)
        if missing:
            missing_by_file[str(conf_path.relative_to(repo_root))] = missing

    assert proxy_includers >= 3
    assert not missing_by_file, (
        f"Nginx configs reference undefined variables across config and includes: {missing_by_file}"
    )


def _strip_shell_comments(script: str) -> list[str]:
    lines: list[str] = []
    for raw_line in script.splitlines():
        quote: str | None = None
        escaped = False
        cut = len(raw_line)
        for idx, ch in enumerate(raw_line):
            if escaped:
                escaped = False
            elif quote is not None:
                if ch == "\\" and quote == '"':
                    escaped = True
                elif ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == "\\":
                escaped = True
            elif ch == "#" and (idx == 0 or raw_line[idx - 1].isspace() or raw_line[idx - 1] in ";|&"):
                cut = idx
                break
        cleaned = raw_line[:cut].strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def test_ci_workflow_compiles_ignored_locale_mo_catalogs_before_pytest(repo_root: Path):
    """F5-T2-02 (M1 Bug #3): Because locale/**/*.mo is gitignored, CI python job must install gettext & compilemessages."""
    gitignore_lines = {
        line.strip() for line in (repo_root / ".gitignore").read_text().splitlines() if line.strip()
    }
    assert "locale/**/*.mo" in gitignore_lines

    ci = yaml.safe_load((repo_root / ".github" / "workflows" / "ci.yml").read_text())
    non_comment_lines = [
        line
        for step in ci["jobs"]["python"]["steps"]
        if step.get("run")
        for line in _strip_shell_comments(str(step["run"]))
    ]
    joined = "\n".join(non_comment_lines)

    assert re.search(r"\bgettext\b", joined), (
        "CI python job must install gettext when locale/**/*.mo is gitignored"
    )
    compile_match = re.search(r"\bcompilemessages\b", joined)
    assert compile_match is not None, "CI python job must run django-admin/manage.py compilemessages"
    pytest_match = re.search(r"\bpytest\b", joined)
    assert pytest_match is not None, "CI python job must run pytest"
    assert compile_match.start() < pytest_match.start(), "compilemessages must execute before pytest in CI"


def test_pyproject_declares_all_third_party_dependencies_used_by_deploy_and_audit(repo_root: Path):
    """F5-T2-03 (M1 Bug #4): pyproject.toml [project].dependencies must declare PyYAML used by deploy & audit."""
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text())
    declared_deps = [
        re.split(r"[<>=\[!;\s]", dep.strip(), maxsplit=1)[0].lower().replace("_", "-")
        for dep in pyproject["project"]["dependencies"]
    ]
    import_to_dist = {
        "dotenv": "python-dotenv",
        "yaml": "pyyaml",
        "httpx": "httpx",
        "opentelemetry": "opentelemetry-api",
        "psycopg": "psycopg",
    }

    required_dists: set[str] = set()
    for py_path in sorted((repo_root / "deploy").glob("*.py")):
        tree = ast.parse(py_path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in import_to_dist:
                        required_dists.add(import_to_dist[top])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in import_to_dist:
                    required_dists.add(import_to_dist[top])

    images_sh = (repo_root / "tests" / "audit" / "images.sh").read_text()
    if re.search(r"^\s*import\s+yaml\b", images_sh, re.MULTILINE):
        required_dists.add("pyyaml")

    missing = sorted(dist for dist in required_dists if dist not in declared_deps)
    assert not missing, (
        f"Third-party dependencies imported by deploy/audit missing in pyproject.toml: {missing}"
    )


@pytest.mark.django_db
def test_production_check_fails_closed_on_insecure_settings(settings, monkeypatch):
    """F5-T2-04: production_check --offline rejects DEBUG, SQLite, ACCEPTANCE_MODE, wildcard hosts, weak secrets."""
    settings.DEBUG = True
    settings.ALLOWED_HOSTS = ["*"]
    settings.CSRF_TRUSTED_ORIGINS = ["http://insecure.example"]
    settings.SECRET_KEY = "changeme"
    settings.GOVTIC_PUBLIC_URL = "http://insecure.example"
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    settings.EMAIL_HOST = "localhost"
    settings.EMAIL_TIMEOUT = 61
    monkeypatch.setenv("ACCEPTANCE_MODE", "true")

    with pytest.raises(CommandError) as exc_info:
        call_command("production_check", "--offline")
    msg = str(exc_info.value)
    assert "ACCEPTANCE_MODE" in msg
    assert "DEBUG=false and PostgreSQL" in msg
    assert "ALLOWED_HOSTS" in msg
    assert "CSRF" in msg
    assert "weak or placeholder" in msg
    assert "GOVTIC_PUBLIC_URL" in msg
    assert "SMTP" in msg


def test_deploy_operations_rejects_insecure_env_permissions_and_bad_bundle_or_media_traversal(
    repo_root: Path, tmp_path: Path
):
    """F5-T2-05: deploy.operations rejects non-0600 env & bad checksums; restore_media rejects path traversal."""
    from deploy.operations import Operations, validate_bundle

    insecure_env = tmp_path / "world.env"
    insecure_env.write_text("COMPOSE_PROJECT_NAME=e2etest\n")
    os.chmod(insecure_env, 0o644)
    with pytest.raises(ValueError, match="0600"):
        Operations(insecure_env)

    # Tampered checksum in backup bundle.
    bundle = tmp_path / "bad-bundle"
    bundle.mkdir()
    for member in ("database.dump", "configuration.tar", "private-media.tar"):
        (bundle / member).write_bytes(b"original")
    (bundle / "MANIFEST.json").write_text(
        json.dumps(
            {
                "format": "govtic-backup-v3",
                "media_storage": "filesystem",
                "image": "ghcr.io/example/igovmanager@sha256:" + "b" * 64,
                "checksums": {
                    "database.dump": hashlib.sha256(b"tampered").hexdigest(),
                    "configuration.tar": hashlib.sha256(b"original").hexdigest(),
                    "private-media.tar": hashlib.sha256(b"original").hexdigest(),
                },
            }
        )
    )
    with pytest.raises(ValueError, match="checksum"):
        validate_bundle(bundle)

    # BACKUP_ENABLED=false refuses backup via CLI.
    secure_env = tmp_path / "nobackup.env"
    secure_env.write_text(
        f"COMPOSE_PROJECT_NAME=e2etest\nBACKUP_DIR={tmp_path / 'bk'}\nBACKUP_ENABLED=false\n"
    )
    os.chmod(secure_env, 0o600)
    cli_proc = subprocess.run(
        [sys.executable, "-m", "deploy.operations", "--env-file", str(secure_env), "backup"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode != 0
    assert "BACKUP_ENABLED=true" in cli_proc.stderr

    # restore_media.py rejects '..' path traversal.
    evil_tar = tmp_path / "evil.tar"
    payload = tmp_path / "p.txt"
    payload.write_text("x")
    with tarfile.open(evil_tar, "w") as tar:
        tar.add(payload, arcname="../escape.txt")
    restore_script = str(repo_root / "deploy" / "restore_media.py")
    bad_restore = subprocess.run(
        [sys.executable, restore_script, "--validate", str(evil_tar), str(tmp_path / "media")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_restore.returncode != 0
