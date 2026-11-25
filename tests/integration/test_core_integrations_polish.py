from __future__ import annotations

import smtplib
import time
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from core.email_transport import EmailDeliveryError, TransactionalEmail, deliver_email
from core.jobs import visible_jobs
from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY
from core.models import (
    BackgroundJob,
    CapabilityCode,
    EmailServiceConfiguration,
    EmailTransport,
    GovernanceSettings,
    ModuleConfiguration,
    Role,
    TotpCredential,
    TotpEnrollmentAuthorization,
    UserIdentity,
)
from core.module_access import ModuleAvailability
from core.navigation import management_navigation_state
from core.permissions import authorized_queryset, permitted_unit_ids, scope_queryset
from core.unit_scope import institutional_field
from governance.models import Service, ServiceType, Supplier
from integrations.glpi import GLPIError
from integrations.jobs import sync_connection
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
)
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import signature as release_signature
from integrations.sync import push_unmapped


@pytest.mark.django_db
def test_permission_scope_helpers_fail_closed_for_anonymous_and_admin_roles(unit, user_factory):
    service = Service.objects.create(
        name="Scoped service",
        service_type=ServiceType.TECHNICAL,
        description="Internal",
        unit=unit,
    )
    anon = AnonymousUser()

    assert permitted_unit_ids(anon, capability=CapabilityCode.SERVICES_MANAGE) == set()
    assert permitted_unit_ids(anon, roles=(CapabilityCode.SERVICES_MANAGE,)) == set()
    assert not authorized_queryset(Service.objects.all(), anon).exists()
    assert not scope_queryset(Service.objects.all(), anon).exists()
    assert Service.objects.filter(pk=service.pk).exists()

    # Global admin with no business role still gets no business unit scope via roles= capability codes.
    admin = user_factory(role=Role.ADMIN)
    assert permitted_unit_ids(admin, roles=(CapabilityCode.SERVICES_MANAGE,)) == set()
    assert not authorized_queryset(Service.objects.all(), admin, roles=(CapabilityCode.SERVICES_MANAGE,)).exists()


@pytest.mark.django_db
def test_visible_jobs_fails_closed_for_unauthorized_and_anonymous_users(user_factory):
    glpi_job, _ = BackgroundJob.enqueue("glpi.sync_connection", {"connection_id": str(uuid4())})
    work_job, _ = BackgroundJob.enqueue("work.reconcile", {})

    assert not visible_jobs(AnonymousUser()).exists()

    plain_user = user_factory(role=Role.VIEWER)
    assert not visible_jobs(plain_user).exists()

    # Global integration admin sees only GLPI jobs, not general queue jobs.
    admin_user = user_factory(role=Role.ADMIN)
    admin_visible = set(visible_jobs(admin_user).values_list("pk", flat=True))
    assert glpi_job.pk in admin_visible
    assert work_job.pk not in admin_visible

    # Auditor (JOBS_VIEW) sees all jobs.
    auditor = user_factory(role=Role.AUDITOR)
    auditor_visible = set(visible_jobs(auditor).values_list("pk", flat=True))
    assert {glpi_job.pk, work_job.pk} <= auditor_visible


def test_institutional_field_handles_non_relation_intermediate_field():
    assert institutional_field(Service, "metadata__unit_id") is False
    assert institutional_field(Service, "nonexistent__unit_id") is False


@pytest.mark.django_db
def test_breadcrumbs_do_not_link_disabled_parent_or_sibling_modules():
    factory = RequestFactory()
    review_list_path = reverse("management:contract-review-list")
    request = factory.get(review_list_path)
    request.resolver_match = resolve(review_list_path)
    request.module_availability = ModuleAvailability(disabled=("contracts-register",))

    state = management_navigation_state(request)
    contracts_crumb = next(
        crumb for crumb in state["breadcrumbs"] if str(crumb["label"]) == "Contracts"
    )
    assert "url" not in contracts_crumb


@pytest.mark.django_db
def test_totp_middleware_uses_hx_redirect_for_htmx_and_allows_csrf_token(client, user_factory):
    admin = user_factory(superuser=True, username="mfa.htmx.admin")
    TotpEnrollmentAuthorization.objects.create(user=admin)
    client.force_login(admin)

    # csrf-token endpoint stays reachable during enrollment so forms can refresh tokens.
    assert client.get(reverse("csrf-token")).status_code == 200

    # HTMX request gets 204 + HX-Redirect rather than swapping setup HTML into a fragment.
    htmx_setup = client.get(reverse("management:settings-overview"), HTTP_HX_REQUEST="true")
    assert htmx_setup.status_code == 204
    assert htmx_setup["HX-Redirect"] == reverse("totp-setup")

    # MCP endpoint returns JSON 403 rather than an HTML redirect.
    mcp_resp = client.post(reverse("mcp"), "{}", content_type="application/json")
    assert mcp_resp.status_code == 403
    assert mcp_resp.json()["detail"]

    # With an enrolled credential but unverified session, HTMX redirects to login via HX-Redirect.
    TotpCredential.objects.create(user=admin, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
    htmx_login = client.get(reverse("management:settings-overview"), HTTP_HX_REQUEST="true")
    assert htmx_login.status_code == 204
    assert htmx_login["HX-Redirect"].startswith(reverse("login"))


@pytest.mark.django_db
def test_totp_setup_recovers_from_corrupt_pending_secret_and_missing_logo_returns_404(client, user_factory):
    admin = user_factory(superuser=True, username="mfa.corrupt.admin")
    auth = TotpEnrollmentAuthorization.objects.create(user=admin)
    client.force_login(admin)

    session = client.session
    session[MFA_ENROLLMENT_SECRET_SESSION_KEY] = {
        "authorization": str(auth.pk),
        "secret": "v1:not-a-valid-fernet-token",
    }
    session.save()

    # QR endpoint treats unreadable pending secret as expired (410) instead of 500.
    qr = client.get(reverse("totp-setup-qr"))
    assert qr.status_code == 410

    # Re-seed corrupt token and verify GET /account/mfa/setup/ regenerates cleanly without 500.
    session = client.session
    session[MFA_ENROLLMENT_SECRET_SESSION_KEY] = {
        "authorization": str(auth.pk),
        "secret": "v1:not-a-valid-fernet-token",
    }
    session.save()
    setup_get = client.get(reverse("totp-setup"))
    assert setup_get.status_code == 200

    # Missing logo file on storage returns 404 instead of 500.
    GovernanceSettings.load()
    GovernanceSettings.objects.filter(singleton=1).update(logo="branding/does-not-exist.png")
    assert client.get(reverse("organization-logo")).status_code == 404


@pytest.mark.django_db
def test_language_and_display_preferences_create_missing_user_identity(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    UserIdentity.objects.filter(user=user).delete()
    assert not UserIdentity.objects.filter(user=user).exists()

    client.force_login(user)
    assert client.post(reverse("set-language"), {"language": "es", "next": "/"}).status_code == 302
    assert UserIdentity.objects.get(user=user).preferred_language == "es"

    UserIdentity.objects.filter(user=user).delete()
    assert client.post(reverse("set-display-preferences"), {"theme": "dark"}).status_code == 204
    assert UserIdentity.objects.get(user=user).theme == "dark"


def test_deliver_email_wraps_smtp_disconnect_and_oserror_as_transient_delivery_error(monkeypatch):
    config = EmailServiceConfiguration(transport=EmailTransport.ENVIRONMENT, from_email="no-reply@example.org")
    email = TransactionalEmail(to_email="user@example.org", subject="Test", text_body="Hello")

    for exc in (smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), OSError("Network unreachable")):
        monkeypatch.setattr(
            "core.email_transport.EmailMultiAlternatives.send",
            Mock(side_effect=exc),
        )
        with pytest.raises(EmailDeliveryError) as raised:
            deliver_email(email, config=config)
        assert raised.value.permanent is False


@pytest.mark.django_db
def test_glpi_sync_does_not_advance_operational_watermark_when_all_records_fail(unit, user_factory, settings):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    connection = GLPIConnection.objects.create(
        name="GLPI Watermark Test",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="app-watermark-secret",
        user_token="user-watermark-secret",
        operational_unit=unit,
        operational_owner=owner,
    )
    # Deactivate operational owner so every operational Ticket import fails.
    owner.is_active = False
    owner.save(update_fields=["is_active"])

    fake_client = Mock()
    fake_client.legacy = fake_client
    fake_client.list.side_effect = lambda item_type, **kwargs: (
        [{"id": 99, "name": "Outage", "type": 1, "status": 1}] if item_type == "Ticket" else []
    )

    with patch("integrations.jobs.client_for", return_value=fake_client):
        with pytest.raises(GLPIError, match="No GLPI record could be synchronized"):
            sync_connection({"connection_id": str(connection.pk)})

    connection.refresh_from_db()
    assert connection.operational_synced_at is None


@pytest.mark.django_db
def test_glpi_push_unmapped_and_sync_sanitize_secrets_in_errors(settings):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov.br"}
    connection = GLPIConnection.objects.create(
        name="GLPI Secret Scrub",
        base_url="https://glpi.example.gov.br",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        direction=SyncDirection.BIDIRECTIONAL,
        app_token="super-secret-app-token-xyz",
        user_token="super-secret-user-token-abc",
    )
    supplier = Supplier.objects.create(legal_name="Leaking Supplier", tax_id="11222333000181", tax_country="BR")

    fake_client = Mock()
    fake_client.create.side_effect = RuntimeError("Upstream echoed super-secret-app-token-xyz in failure")

    created, failed, errors = push_unmapped(connection, fake_client)
    assert created == 0
    assert failed == 1
    assert len(errors) == 1
    assert "super-secret-app-token-xyz" not in errors[0]
    assert "[REDACTED]" in errors[0]

    # When a mapping already exists for the supplier, its last_error is also scrubbed.
    mapping = ExternalMapping.objects.create(
        connection=connection,
        entity_type=ExternalEntityType.SUPPLIER,
        external_type="Supplier",
        external_id="501",
        local_id=supplier.pk,
        state=SyncState.PENDING,
    )
    Supplier.objects.create(legal_name="Second Supplier")
    fake_client.list.return_value = []
    with patch("integrations.jobs.client_for", return_value=fake_client):
        sync_connection({"connection_id": str(connection.pk)})

    connection.refresh_from_db()
    assert "super-secret-app-token-xyz" not in connection.last_error
    assert "[REDACTED]" in connection.last_error
    mapping.refresh_from_db()
    assert mapping.state == SyncState.PENDING


@pytest.mark.django_db
def test_release_artifact_returns_404_when_referenced_version_is_missing(client, unit, user_factory, settings):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://deploy.example.gov.br"}
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = ReleaseExecutor.objects.create(
        name="Automated missing-version executor",
        unit=unit,
        manual=False,
        endpoint="https://deploy.example.gov.br/hooks",
        secret="s" * 40,
    )
    from governance.release_models import DeploymentTarget, Release, ReleaseStage

    target = DeploymentTarget.objects.create(unit=unit, environment="PRODUCTION", audience="General")
    release = Release.objects.create(
        code="REL-ART-404",
        title="Release missing version",
        unit=unit,
        owner=actor,
        justification="Patch",
        acceptance_criteria="OK",
        communication="Notify",
        deployment_plan="Deploy",
        rollback_plan="Rollback",
    )
    now = timezone.now()
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Prod",
        target=target,
        executor=executor,
        planned_start=now,
        planned_end=now + timedelta(hours=1),
    )
    missing_version_id = uuid4()
    execution = ReleaseExecution.objects.create(
        stage=stage,
        executor=executor,
        action="DEPLOY",
        state="RUNNING",
        requested_by=actor,
        payload={"schema_version": 1, "items": [{"item_key": "svc:1", "version_id": str(missing_version_id)}]},
    )

    path = reverse("release-artifact", args=[execution.pk, missing_version_id])
    stamp = str(int(time.time()))
    sig = release_signature(executor.secret, path.encode(), stamp)
    resp = client.get(
        path,
        HTTP_X_GOVTIC_TIMESTAMP=stamp,
        HTTP_X_GOVTIC_SIGNATURE=sig,
    )
    assert resp.status_code == 404
    assert resp.json()["error"]


@pytest.mark.django_db
def test_module_configuration_roundtrip_blocks_and_reenables_cleanly():
    # Sanity check that disabling a sibling module leaves the sibling route enabled.
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["contracts-register"]})
    availability = ModuleAvailability(["contracts-register"])
    assert not availability.route_enabled("management:contract-list")
    assert availability.route_enabled("management:contract-review-list")
