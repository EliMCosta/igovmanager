"""Additive opaque-box fixtures and helpers for the E2E review suite (E1 & E5).

Does NOT override root ``tests/conftest.py`` fixtures (``client``, ``unit``, ``other_unit``,
``user_factory``, ``private_test_media``, ``default_ui_language``, ``canonical_lock_order``)
so E2–E4 suites remain completely self-contained.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone

from core.models import (
    AccessToken,
    AccessTokenKind,
    GovernanceSettings,
    OrganizationUnit,
    Role,
    RoleAssignment,
    ServiceAccount,
)
from tests.support.paths import REPO_ROOT


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def e2e_unit_tree(db) -> dict[str, OrganizationUnit]:
    root = OrganizationUnit.objects.create(code="E2E-ROOT", name="E2E Root Unit")
    child = OrganizationUnit.objects.create(code="E2E-CHILD", name="E2E Child Unit", parent=root)
    sibling = OrganizationUnit.objects.create(code="E2E-SIB", name="E2E Sibling Unit")
    return {"root": root, "child": child, "sibling": sibling}


@pytest.fixture
def e2e_service_token_factory(db):
    counter = 0

    def create(
        owner,
        *,
        role=Role.CONTRACT_MANAGER,
        unit=None,
        allow_write: bool = False,
        days: int = 30,
        username: str | None = None,
    ) -> tuple[ServiceAccount, AccessToken, str]:
        nonlocal counter
        counter += 1
        account = ServiceAccount.provision(
            owner=owner,
            username=username or f"e2e-svc-{counter}",
            display_name=f"E2E Service {counter}",
            purpose="E2E opaque-box verification",
        )
        if role:
            RoleAssignment.objects.create(user=account.user, role_id=role, unit=unit)
        token, raw = AccessToken.issue(
            user=account.user,
            kind=AccessTokenKind.SERVICE,
            name=f"e2e-sa-token-{counter}",
            days=days,
            allow_write=allow_write,
            created_by=owner,
        )
        return account, token, raw

    return create


@pytest.fixture
def e2e_mcp_key_factory(db):
    counter = 0

    def create(
        user,
        *,
        allow_write: bool = False,
        days: int = 7,
        name: str | None = None,
    ) -> tuple[AccessToken, str]:
        nonlocal counter
        counter += 1
        gov = GovernanceSettings.load()
        if not gov.mcp_enabled:
            gov.mcp_enabled = True
            gov.save(update_fields=["mcp_enabled", "updated_at"])
        token, raw = AccessToken.issue(
            user=user,
            kind=AccessTokenKind.MCP,
            name=name or f"e2e-mcp-key-{counter}",
            days=days,
            allow_write=allow_write,
            created_by=user,
        )
        return token, raw

    return create


def glpi_webhook_headers(
    secret: str,
    body: bytes,
    *,
    timestamp: int | None = None,
    delivery: str = "e2e-delivery-1",
    prefix: str = "sha256=",
) -> dict[str, str]:
    ts = str(int(datetime.now(tz=UTC).timestamp()) if timestamp is None else timestamp)
    sig = hmac.new(secret.encode(), body + ts.encode(), hashlib.sha256).hexdigest()
    headers = {
        "HTTP_X_GLPI_TIMESTAMP": ts,
        "HTTP_X_GLPI_SIGNATURE": f"{prefix}{sig}",
    }
    if delivery is not None:
        headers["HTTP_X_GLPI_DELIVERY"] = delivery
    return headers


def release_signed_headers(
    secret: str,
    body: bytes,
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = str(int(datetime.now(tz=UTC).timestamp()) if timestamp is None else timestamp)
    sig = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {
        "HTTP_X_GOVTIC_TIMESTAMP": ts,
        "HTTP_X_GOVTIC_SIGNATURE": sig,
    }


def mcp_rpc_call(
    client,
    raw_token: str,
    method: str,
    params: dict | None = None,
    *,
    msg_id: int | None = 1,
    origin: str | None = None,
    protocol_version: str | None = None,
):
    payload: dict[str, object] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    if msg_id is not None:
        payload["id"] = msg_id
    headers: dict[str, str] = {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}
    if origin is not None:
        headers["HTTP_ORIGIN"] = origin
    if protocol_version is not None:
        headers["HTTP_MCP_PROTOCOL_VERSION"] = protocol_version
    return client.post("/mcp", json.dumps(payload), content_type="application/json", **headers)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@pytest.fixture
def e2e_release_bundle(db, unit, user_factory, settings):
    """Provision an active ReleaseExecution (RUNNING) with a verifiable ItemVersion artifact."""
    from core.models import AccessRole, Capability
    from governance.models import Product
    from governance.release_models import (
        DeploymentTarget,
        Release,
        ReleaseItem,
        ReleaseStage,
        StageItem,
    )
    from governance.services.releases import approve_release, approve_version, create_version, start_execution
    from integrations.release_models import ReleaseExecution, ReleaseExecutor
    from tests.support.planning_helpers import plan_source_execution

    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example"}
    settings.RELEASE_ALLOWED_PRIVATE_ORIGINS = set()
    settings.RELEASE_CALLBACK_BASE_URL = "https://govtic.example"

    role, _ = AccessRole.objects.get_or_create(code="E2E_REL_MGR", defaults={"name": "E2E Release Mgr"})
    role.capabilities.add(*Capability.objects.all())
    actor = user_factory(role=role, unit=unit, username="e2e_rel_actor")
    reviewer = user_factory(role=role, unit=unit, username="e2e_rel_reviewer")

    product = Product.objects.create(
        name="E2E Release Product",
        description="E2E Product",
        purpose="Serve citizens",
        unit=unit,
        owner=actor,
        expected_results="Verified release artifact",
    )
    artifact_bytes = b"e2e-release-binary-payload-v1\n"
    version = create_version(actor=actor, target=product, label="1.0.0")
    version.file.save("e2e-artifact.tar.gz", ContentFile(artifact_bytes), save=False)
    version.original_name = "e2e-artifact.tar.gz"
    version.sha256 = hashlib.sha256(artifact_bytes).hexdigest()
    version.size = len(artifact_bytes)
    version.save()
    approve_version(actor=reviewer, version=version)

    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="General")
    executor = ReleaseExecutor.objects.create(
        unit=unit,
        name="E2E-Executor",
        endpoint="https://executor.example/deploy",
        secret="e2e-release-executor-secret-0123456789abcdef",
    )
    manual_executor = ReleaseExecutor.objects.create(
        unit=unit,
        name="E2E-Manual-Executor",
        manual=True,
    )
    release = Release.objects.create(
        code="E2E-REL-1",
        title="E2E Release 1",
        unit=unit,
        owner=actor,
        justification="E2E release verification",
        acceptance_criteria="Verified",
        communication="Notify",
        deployment_plan="Deploy",
        rollback_plan="Rollback",
    )
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Test Stage",
        target=target,
        executor=executor,
        planned_start=timezone.now() - timedelta(minutes=5),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    rel_item = ReleaseItem.objects.create(release=release, version=version)
    StageItem.objects.create(stage=stage, item=rel_item)
    plan_source_execution(release)
    approve_release(actor=actor, release=release)
    execution = start_execution(actor=actor, stage=stage)
    # Mark execution RUNNING as if dispatched to the remote executor.
    ReleaseExecution.objects.filter(pk=execution.pk).update(state="RUNNING", dispatched_at=timezone.now())
    execution.refresh_from_db()
    stage.refresh_from_db()
    ReleaseStage.objects.filter(pk=stage.pk).update(state="RUNNING")
    stage.refresh_from_db()

    return {
        "actor": actor,
        "reviewer": reviewer,
        "product": product,
        "version": version,
        "artifact_bytes": artifact_bytes,
        "target": target,
        "executor": executor,
        "manual_executor": manual_executor,
        "release": release,
        "stage": stage,
        "execution": execution,
    }
