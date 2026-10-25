from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from core.models import BackgroundJob, Role, TotpCredential, TotpEnrollmentAuthorization
from integrations.models import GLPIConnection

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgres]


def concurrently(count, action):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locking required")
    barrier = Barrier(count)

    def run(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return action(index)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def test_concurrent_sync_requests_create_one_job():
    from integrations.services import request_connection_sync

    glpi = GLPIConnection.objects.create(
        name="Concurrent sync", base_url="https://glpi.example", version="11"
    )
    result = concurrently(4, lambda index: request_connection_sync(glpi, request_id=str(index)).pk)
    assert len(set(result)) == 1
    assert BackgroundJob.objects.filter(job_type="glpi.sync_connection").count() == 1


def test_concurrent_export_requests_respect_pending_limit(user_factory):
    from core.admission import AdmissionLimited
    from governance.models import ExportRequest
    from governance.services.exports import request_export

    actor = user_factory(role=Role.CONTRACT_MANAGER)

    def submit(index):
        user = get_user_model().objects.get(pk=actor.pk)
        try:
            return request_export(actor=user, format="CSV")[0].pk
        except AdmissionLimited:
            return None

    result = concurrently(4, submit)
    assert sum(value is not None for value in result) == 2
    assert ExportRequest.objects.count() == 2


def test_concurrent_enrollment_consumes_one_authorization(user_factory):
    import pyotp
    from django.test import Client
    from django.urls import reverse

    from core.encryption import encrypt
    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY
    from core.models import AuditEvent

    user = user_factory(superuser=True)
    authorization = TotpEnrollmentAuthorization.objects.create(user=user)
    secret = pyotp.random_base32()
    clients = [Client(), Client()]
    for client in clients:
        client.force_login(user)
        session = client.session
        session[MFA_ENROLLMENT_SECRET_SESSION_KEY] = {
            "authorization": str(authorization.pk),
            "secret": encrypt(secret),
        }
        session.save()
    concurrently(
        2,
        lambda index: clients[index]
        .post(reverse("totp-setup"), {"totp": pyotp.TOTP(secret).now()})
        .status_code,
    )
    assert TotpCredential.objects.filter(user=user).count() == 1
    assert not TotpEnrollmentAuthorization.objects.filter(user=user).exists()
    assert AuditEvent.objects.filter(action="MFA_TOTP_ENROLLED").count() == 1


def test_concurrent_webhook_replay_creates_one_job():
    import hashlib
    import hmac
    import json

    from django.test import Client
    from django.urls import reverse

    from integrations.models import WebhookEvent

    glpi = GLPIConnection.objects.create(
        name="Concurrent webhook", base_url="https://glpi.example", version="11", webhook_secret="s" * 48
    )
    body = json.dumps({"itemtype": "Computer", "id": 1}).encode()
    timestamp = str(int(timezone.now().timestamp()))
    signature = hmac.new(glpi.webhook_secret.encode(), body + timestamp.encode(), hashlib.sha256).hexdigest()
    url = reverse("integrations:glpi-webhook", args=[glpi.pk])
    result = concurrently(
        4,
        lambda index: Client()
        .post(
            url,
            body,
            content_type="application/json",
            HTTP_X_GLPI_TIMESTAMP=timestamp,
            HTTP_X_GLPI_SIGNATURE=signature,
            HTTP_X_GLPI_DELIVERY=str(index),
        )
        .status_code,
    )
    assert result == [202] * 4
    assert WebhookEvent.objects.count() == 1
    assert BackgroundJob.objects.filter(job_type="glpi.process_webhook").count() == 1


@pytest.mark.postgres
def test_import_deadline_releases_audit_lock_without_partial_contracts(unit, user_factory, settings):
    import time
    from threading import Event, Thread

    from django.db import DatabaseError, transaction

    from core.models import AuditEvent
    from governance.models import Contract, ImportStatus
    from governance.services.imports import confirm_import, stage_csv

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock required")
    user = user_factory(role=Role.CONTRACT_MANAGER)
    content = b"number;year;supplier_name;object;unit\n1;2026;Supplier;Service;TIC\n"
    batch = stage_csv(content, "bounded.csv", user)
    # Staging warnings do not affect this database-lock regression.
    batch.rows.update(status="VALID")
    acquired = Event()

    def block_audit():
        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(734821047)")
                acquired.set()
                time.sleep(0.6)
        finally:
            connections.close_all()

    blocker = Thread(target=block_audit)
    blocker.start()
    assert acquired.wait(5)
    settings.IMPORT_MAX_SECONDS = 0.15
    started = time.monotonic()
    try:
        with pytest.raises(DatabaseError):
            confirm_import(batch)
    finally:
        blocker.join(timeout=5)
    assert time.monotonic() - started < 2
    assert not Contract.objects.exists()
    batch.refresh_from_db()
    assert batch.status == ImportStatus.FAILED
    AuditEvent.append(action="AFTER_IMPORT_TIMEOUT", object_type="test")


@pytest.mark.postgres
def test_concurrent_enrollment_failures_share_the_five_attempt_limit(user_factory):
    from django.test import Client
    from django.urls import reverse

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locking required")
    user = user_factory(superuser=True)
    authorization = TotpEnrollmentAuthorization.objects.create(user=user)
    clients = [Client() for _ in range(7)]
    for client in clients:
        client.force_login(user)
        client.get(reverse("totp-setup"))
    concurrently(7, lambda index: clients[index].post(reverse("totp-setup"), {"totp": "bad"}).status_code)
    authorization.refresh_from_db()
    assert authorization.failures == 5
    assert not TotpCredential.objects.filter(user=user).exists()


@pytest.mark.postgres
def test_ledger_import_deadline_releases_the_audit_lock_without_partial_entries(unit, user_factory, settings):
    """S02-16: like the contract import, a ledger import waiting on the global locks stops at its deadline."""
    import time
    from decimal import Decimal
    from threading import Event, Thread

    from django.core.exceptions import ValidationError
    from django.db import transaction

    from core.models import AuditEvent
    from governance.models import BudgetAppropriation, FinancialEntry, Supplier
    from governance.services.finance_imports import import_entries

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory lock required")
    year = timezone.localdate().year
    BudgetAppropriation.objects.create(
        fiscal_year=year, unit=unit, code="IT-01", name="IT", initial_amount=Decimal("1000")
    )
    Supplier.objects.create(legal_name="Direct supplier", tax_id="TAX-1", tax_country="US")
    user = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    from tests.support.financial_permissions import grant_financial_operator

    grant_financial_operator(user, unit)
    content = (
        "entry_type;reference;occurred_on;amount;supplier_tax_id;description;appropriation\n"
        f"COMMITMENT;NE-1;{timezone.localdate()};10;TAX-1;Licences;IT-01\n"
    ).encode()
    acquired = Event()

    def block_audit():
        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(734821047)")
                acquired.set()
                time.sleep(0.6)
        finally:
            connections.close_all()

    blocker = Thread(target=block_audit)
    blocker.start()
    assert acquired.wait(5)
    settings.LEDGER_IMPORT_MAX_SECONDS = 0.15
    started = time.monotonic()
    try:
        with pytest.raises(ValidationError, match="Split it into smaller files."):
            import_entries(user, content, commit=True)
    finally:
        blocker.join(timeout=5)
    assert time.monotonic() - started < 2
    assert not FinancialEntry.objects.exists()
    AuditEvent.append(action="AFTER_IMPORT_TIMEOUT", object_type="test")
