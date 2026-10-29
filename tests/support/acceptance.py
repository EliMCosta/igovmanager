from __future__ import annotations

import os
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.utils.translation import gettext, gettext_lazy

from core.access_control import ensure_access_catalog
from core.auth import LDAPBackend
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    Capability,
    OrganizationUnit,
    Role,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
)
from integrations.glpi import client_for, close_client
from integrations.models import GLPIConnection, GLPIVersion, SyncDirection

ACCEPTANCE_PASSWORD = "GovTicDemo!2026"
ACCEPTANCE_ADMIN_USERNAME = "admin.local"
ACCEPTANCE_OPERATOR_USERNAME = "operator.local"
CONTINGENCY_ADMIN_USERNAME = "contingencia"
GLPI_CONNECTION_NAME = gettext_lazy("GLPI 10 — Accept Local")


@dataclass(frozen=True, slots=True)
class DirectoryIdentity:
    username: str
    assignments: frozenset[tuple[str, str | None]]


DIRECTORY_IDENTITIES = (
    DirectoryIdentity("ana.admin", frozenset({(Role.ADMIN, None)})),
    DirectoryIdentity(
        "bruno.governanca",
        frozenset({(Role.GOVERNANCE_MANAGER, None), (Role.VIEWER, None)}),
    ),
    DirectoryIdentity(
        "carla.conformidade",
        frozenset({(Role.COMPLIANCE_MANAGER, None), (Role.VIEWER, None)}),
    ),
    DirectoryIdentity(
        "diego.arquiteto",
        frozenset(
            {
                (Role.SERVICE_ARCHITECT, None),
                (Role.SERVICE_ARCHITECT, "TIC"),
                (Role.GOVERNANCE_MANAGER, None),
            }
        ),
    ),
    DirectoryIdentity(
        "elena.contratos",
        frozenset({(Role.CONTRACT_MANAGER, None)}),
    ),
    DirectoryIdentity(
        "fabio.fiscal",
        frozenset({(Role.CONTRACT_INSPECTOR, "ADM"), (Role.VIEWER, None)}),
    ),
    DirectoryIdentity(
        "gina.editorial",
        frozenset({(Role.EDITOR, None)}),
    ),
    DirectoryIdentity(
        "hugo.auditor",
        frozenset({(Role.AUDITOR, None)}),
    ),
    DirectoryIdentity("iris.leitora", frozenset({(Role.VIEWER, None)})),
    DirectoryIdentity("marta.projetos", frozenset({(Role.PROJECT_MANAGER, None)})),
    DirectoryIdentity(
        "joao.multifuncao",
        frozenset(
            {
                (Role.SERVICE_ARCHITECT, None),
                (Role.CONTRACT_MANAGER, None),
                (Role.PUBLISHER, None),
            }
        ),
    ),
    DirectoryIdentity(
        "katia.tic",
        frozenset(
            {
                (Role.SERVICE_ARCHITECT, "TIC"),
                (Role.CONTRACT_MANAGER, "TIC"),
                (Role.EDITOR, "TIC"),
                (Role.VIEWER, "TIC"),
            }
        ),
    ),
)
DENIED_DIRECTORY_USERNAME = "lucia.inconsistente"

# Local human personas keep financial execution and payment separate from the
# directory's contract and budget managers. They exist only in acceptance.
FINANCIAL_PERSONAS = (
    ("olivia.financeiro", "Olivia", "Financeiro", Role.FINANCIAL_EXECUTOR, ("ADM", "TIC")),
    ("paulo.pagamentos", "Paulo", "Pagamentos", Role.PAYMENT_OFFICER, ("ADM", "TIC")),
    ("renata.financeiro.tic", "Renata", "Financeiro TIC", Role.FINANCIAL_EXECUTOR, ("TIC",)),
)


def require_acceptance_mode() -> None:
    if os.getenv("ACCEPTANCE_MODE", "").strip().lower() != "true":
        raise CommandError(
            "This command requires ACCEPTANCE_MODE=true. It is not part of production startup."
        )


def strict_env_bool(name: str, *, default: bool) -> bool:
    raw = os.getenv(name, "true" if default else "false").strip().lower()
    if raw not in {"true", "false"}:
        raise CommandError(gettext("{value0} must be exactly true or false.").format(value0=f"{name}"))
    return raw == "true"


def _password(name: str, default: str = ACCEPTANCE_PASSWORD) -> str:
    value = os.getenv(name, default)
    if len(value) < 14:
        raise CommandError(gettext("{value0} must be at least 14 characters long.").format(value0=f"{name}"))
    return value


@transaction.atomic
def _bootstrap_units_and_role_admin():
    ensure_access_catalog()
    organization, _ = OrganizationUnit.objects.update_or_create(
        code="ORG",
        defaults={"name": gettext("Public Demonstration Organization"), "parent": None, "active": True},
    )
    units = {"ORG": organization}
    for code, name in (
        ("TIC", gettext("Information and Communication Technology")),
        ("ADM", gettext("Administration and Contracts")),
    ):
        unit, _ = OrganizationUnit.objects.update_or_create(
            code=code,
            defaults={"name": name, "parent": organization, "active": True},
        )
        units[code] = unit

    username = os.getenv("ACCEPTANCE_ADMIN_USERNAME", ACCEPTANCE_ADMIN_USERNAME).strip()
    if not username:
        raise CommandError("ACCEPTANCE_ADMIN_USERNAME must not be empty.")
    user_model = get_user_model()
    admin, _ = user_model.objects.get_or_create(username=username)
    if UserIdentity.objects.filter(user=admin, source=UserIdentitySource.LDAP).exists():
        raise CommandError(
            gettext("The local account {value0} already belongs to LDAP.").format(value0=f"{username!r}")
        )
    admin.first_name = gettext("Administrator")
    admin.last_name = gettext("Local")
    admin.email = "admin.local@govtic.local"
    admin.is_active = True
    admin.is_staff = False
    admin.is_superuser = False
    admin.set_password(_password("ACCEPTANCE_ADMIN_PASSWORD"))
    admin.save()
    UserIdentity.objects.update_or_create(
        user=admin,
        defaults={"source": UserIdentitySource.REFERENCE, "last_directory_sync_at": None},
    )
    RoleAssignment.objects.filter(user=admin, source=AssignmentSource.LOCAL).exclude(
        role_id=Role.ADMIN,
        unit__isnull=True,
    ).delete()
    RoleAssignment.objects.get_or_create(
        user=admin,
        role=Role.ADMIN,
        unit=None,
        defaults={"source": AssignmentSource.LOCAL},
    )
    return units, admin


def _bootstrap_operator() -> None:
    """Give cross-module browser scenarios an explicit role, separate from ADMIN."""
    require_acceptance_mode()
    user, _ = get_user_model().objects.get_or_create(username=ACCEPTANCE_OPERATOR_USERNAME)
    if UserIdentity.objects.filter(user=user, source=UserIdentitySource.LDAP).exists():
        raise CommandError("The acceptance operator must not belong to LDAP.")
    user.first_name, user.last_name = "Acceptance", "Operator"
    user.is_active = True
    user.is_staff = False
    user.is_superuser = False
    user.set_password(_password("ACCEPTANCE_ADMIN_PASSWORD"))
    user.save()
    UserIdentity.objects.update_or_create(
        user=user, defaults={"source": UserIdentitySource.REFERENCE, "technical_account": True}
    )
    role, _ = AccessRole.objects.update_or_create(
        code="ACCEPTANCE_OPERATOR",
        defaults={"name": "Acceptance workflow operator", "active": True, "protected": False},
    )
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.get_or_create(
        user=user, role=role, unit=None, defaults={"source": AssignmentSource.LOCAL}
    )


def _bootstrap_financial_personas(units) -> None:
    require_acceptance_mode()
    with transaction.atomic():
        for username, first, last, role, scope in FINANCIAL_PERSONAS:
            user, _ = get_user_model().objects.get_or_create(username=username)
            if UserIdentity.objects.filter(user=user, source=UserIdentitySource.LDAP).exists():
                raise CommandError("The acceptance financial personas must not belong to LDAP.")
            user.first_name, user.last_name = first, last
            user.is_active, user.is_staff, user.is_superuser = True, False, False
            user.set_password(_password("ACCEPTANCE_ADMIN_PASSWORD"))
            user.save()
            UserIdentity.objects.update_or_create(
                user=user,
                defaults={"source": UserIdentitySource.REFERENCE, "technical_account": False},
            )
            for code in scope:
                RoleAssignment.objects.get_or_create(
                    user=user,
                    role_id=role,
                    unit=units[code],
                    defaults={"source": AssignmentSource.LOCAL},
                )


def _bootstrap_contingency_admin() -> None:
    previous_username = os.environ.get("LOCAL_ADMIN_USERNAME")
    previous_password = os.environ.get("LOCAL_ADMIN_PASSWORD")
    os.environ["LOCAL_ADMIN_USERNAME"] = os.getenv(
        "ACCEPTANCE_CONTINGENCY_USERNAME",
        CONTINGENCY_ADMIN_USERNAME,
    )
    os.environ["LOCAL_ADMIN_PASSWORD"] = _password("ACCEPTANCE_CONTINGENCY_PASSWORD")
    from core.mfa import enrollment_authorizations
    from core.models import TotpCredential

    # The environment may restart after the enrollment window: renew it only while nothing is enrolled.
    user = get_user_model().objects.filter(username=os.environ["LOCAL_ADMIN_USERNAME"]).first()
    renew = (
        user is not None
        and not TotpCredential.objects.filter(user=user).exists()
        and not enrollment_authorizations(user).exists()
    )
    try:
        call_command("bootstrap_admin", reset_mfa=renew)
        UserIdentity.objects.update_or_create(
            user=get_user_model().objects.get(username=os.environ["LOCAL_ADMIN_USERNAME"]),
            defaults={"technical_account": True},
        )
    finally:
        if previous_username is None:
            os.environ.pop("LOCAL_ADMIN_USERNAME", None)
        else:
            os.environ["LOCAL_ADMIN_USERNAME"] = previous_username
        if previous_password is None:
            os.environ.pop("LOCAL_ADMIN_PASSWORD", None)
        else:
            os.environ["LOCAL_ADMIN_PASSWORD"] = previous_password


def _materialize_directory_users() -> dict[str, object]:
    password = os.getenv("LDAP_DEMO_PASSWORD", ACCEPTANCE_PASSWORD)
    backend = LDAPBackend()
    users = {}
    for identity in DIRECTORY_IDENTITIES:
        user = backend.authenticate(None, username=identity.username, password=password)
        if user is None:
            raise CommandError(
                gettext(
                    "The user LDAP {value0} could not be authenticated. Check the directory, password, and role map."
                ).format(value0=f"{identity.username!r}")
            )
        assignments = frozenset(
            RoleAssignment.objects.filter(user=user, source=AssignmentSource.LDAP).values_list(
                "role_id",
                "unit__code",
            )
        )
        if assignments != identity.assignments:
            expected = sorted(identity.assignments, key=repr)
            received = sorted(assignments, key=repr)
            raise CommandError(
                f"Unexpected LDAP roles for {identity.username!r}: expected={expected}, received={received}."
            )
        users[identity.username] = user
    denied = backend.authenticate(None, username=DENIED_DIRECTORY_USERNAME, password=password)
    if denied is not None:
        raise CommandError(
            gettext("The inconsistent user LDAP {value0} should have been refused.").format(
                value0=f"{DENIED_DIRECTORY_USERNAME!r}"
            )
        )
    return users


def _configure_glpi_connection() -> GLPIConnection:
    base_url = os.getenv("GLPI10_E2E_URL", "").strip()
    if not base_url:
        raise CommandError("GLPI10_E2E_URL is required in the acceptance environment.")
    connection, _ = GLPIConnection.objects.update_or_create(
        name=GLPI_CONNECTION_NAME,
        defaults={
            "base_url": base_url,
            "version": GLPIVersion.V10,
            "direction": SyncDirection.BIDIRECTIONAL,
            "supplier_tax_country": "BR",
            "enabled": True,
            "verify_tls": True,
            "sync_interval_minutes": 15,
            "app_token": os.getenv("GLPI10_E2E_APP_TOKEN", "govtic-e2e-app-token"),
            "user_token": os.getenv("GLPI10_E2E_USER_TOKEN", "govtic-e2e-user-token"),
            "webhook_secret": os.getenv("GLPI_WEBHOOK_SECRET", "govtic-acceptance-webhook-secret"),
        },
    )
    connection.full_clean()
    client = client_for(connection)
    try:
        client.test_connection()
    except Exception as exc:
        raise CommandError(gettext("GLPI 10 API not ready: {value0}").format(value0=f"{exc}")) from exc
    finally:
        close_client(client)
    return connection


def _ensure_media_bucket():
    bucket = getattr(settings, "MEDIA_S3_BUCKET", "")
    if not bucket:
        return
    client = default_storage.connection.meta.client
    try:
        client.create_bucket(Bucket=bucket)
    except (client.exceptions.BucketAlreadyOwnedByYou, client.exceptions.BucketAlreadyExists):
        pass


def bootstrap_acceptance() -> dict[str, object]:
    require_acceptance_mode()
    _ensure_media_bucket()
    units, admin = _bootstrap_units_and_role_admin()
    _bootstrap_operator()
    _bootstrap_financial_personas(units)
    _bootstrap_contingency_admin()
    directory_users = _materialize_directory_users()
    connection = _configure_glpi_connection()
    if not AuditEvent.objects.filter(
        action="ACCEPTANCE_BOOTSTRAPPED",
        object_type="acceptance.environment",
        object_id="local",
    ).exists():
        AuditEvent.append(
            action="ACCEPTANCE_BOOTSTRAPPED",
            object_type="acceptance.environment",
            object_id="local",
            actor=admin,
            source="SYSTEM",
            metadata={
                "directory_users": sorted(directory_users),
                "denied_directory_user": DENIED_DIRECTORY_USERNAME,
                "glpi_connection_id": str(connection.pk),
            },
        )
    return {
        "units": units,
        "admin": admin,
        "directory_users": directory_users,
        "glpi_connection": connection,
    }
