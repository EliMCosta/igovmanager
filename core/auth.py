from __future__ import annotations

import logging
import ssl
from contextlib import contextmanager
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext
from ldap3 import NONE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.protocol.formatters.formatters import format_sid, format_uuid, format_uuid_le
from ldap3.utils.ciDict import CaseInsensitiveDict
from ldap3.utils.conv import escape_filter_chars

from .models import (
    AccessRole,
    AssignmentSource,
    OrganizationUnit,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
    lock_user,
)

logger = logging.getLogger(__name__)
User = get_user_model()
DIRECTORY_USER_ATTRIBUTES = ("uid", "sAMAccountName", "givenName", "sn", "mail", "cn")
_BINARY_SUBJECT_FORMATTERS = CaseInsensitiveDict(
    {
        "objectGUID": format_uuid_le,
        "objectSid": format_sid,
        "entryUUID": format_uuid,
    }
)


class LDAPBackend(BaseBackend):
    def authenticate(
        self, request: Any, username: str | None = None, password: str | None = None, **kwargs: Any
    ):
        if not settings.LDAP_URI or not username or not password:
            return None
        safe_username = escape_filter_chars(username.strip())
        user_filter = settings.LDAP_USER_FILTER.format(username=safe_username)
        tls = Tls(validate=ssl.CERT_REQUIRED if settings.LDAP_TLS_VALIDATE else ssl.CERT_NONE)
        try:
            # Skip full Root DSE / subschema download on every login while keeping AD/UUID subject formatters.
            server = Server(
                settings.LDAP_URI,
                get_info=NONE,
                tls=tls,
                connect_timeout=5,
                formatter=_BINARY_SUBJECT_FORMATTERS,
            )
            with self._bound_connection(
                server,
                user=settings.LDAP_BIND_DN or None,
                password=settings.LDAP_BIND_PASSWORD or None,
            ) as service_connection:
                found = service_connection.search(
                    settings.LDAP_USER_BASE_DN,
                    user_filter,
                    search_scope=SUBTREE,
                    attributes=self._search_attributes(service_connection),
                    size_limit=2,
                )
                if (service_connection.result or {}).get("result") != 0:
                    raise LDAPException(
                        gettext("The LDAP user search failed or returned an incomplete result.")
                    )
                if not found or len(service_connection.entries) != 1:
                    return None
                entry = service_connection.entries[0]
                user_dn = entry.entry_dn
                attributes = entry.entry_attributes_as_dict
                groups = self._groups(service_connection, user_dn)
            subject = self._subject(attributes)
            with self._bound_connection(
                server,
                user=user_dn,
                password=password,
            ):
                pass
        except (LDAPException, ImproperlyConfigured):
            logger.exception(gettext("LDAP authentication failed for %s"), username)
            return None

        try:
            with transaction.atomic():
                # The role sync below takes the access lock; it precedes the audited user save.
                from .sod import lock_access_changes

                lock_access_changes()
                user, created = self._resolve_directory_user(
                    attributes,
                    provider=settings.LDAP_PROVIDER_ID,
                    subject=subject,
                )
                if not created and not user.is_active:
                    return None
                first_name = self._first(attributes, "givenName")[:150]
                last_name = self._first(attributes, "sn")[:150]
                email = self._first(attributes, "mail")[:254]
                dirty_fields: list[str] = []
                if user.first_name != first_name:
                    user.first_name = first_name
                    dirty_fields.append("first_name")
                if user.last_name != last_name:
                    user.last_name = last_name
                    dirty_fields.append("last_name")
                if user.email != email:
                    user.email = email
                    dirty_fields.append("email")
                # The password hash also signs existing Django sessions.
                if created or user.has_usable_password():
                    user.set_unusable_password()
                    dirty_fields.append("password")
                if created:
                    user.save()
                elif dirty_fields:
                    user.save(update_fields=dirty_fields)
                UserIdentity.objects.update_or_create(
                    user=user,
                    defaults={
                        "source": UserIdentitySource.LDAP,
                        "provider": settings.LDAP_PROVIDER_ID,
                        "subject": subject,
                        "last_directory_sync_at": timezone.now(),
                    },
                )
                self._sync_roles(user, groups)
        except ImproperlyConfigured:
            logger.exception(gettext("LDAP identity could not be resolved for %s"), username)
            return None
        return user

    @staticmethod
    @contextmanager
    def _bound_connection(server: Server, *, user: str | None, password: str | None):
        connection = Connection(
            server,
            user=user,
            password=password,
            auto_bind=False,
            receive_timeout=8,
            check_names=False,
        )
        try:
            connection.open()
            if connection.closed:
                raise LDAPException(gettext("Could not open LDAP connection."))
            if settings.LDAP_START_TLS and not connection.start_tls():
                raise LDAPException(gettext("Unable to secure the LDAP connection with StartTLS."))
            if not connection.bind():
                raise LDAPException(gettext("LDAP bind was refused."))
            yield connection
        finally:
            connection.unbind()

    @staticmethod
    def _search_attributes(connection: Connection) -> list[str]:
        wanted = (*DIRECTORY_USER_ATTRIBUTES, settings.LDAP_SUBJECT_ATTRIBUTE)
        schema = connection.server.schema if connection.server else None
        attribute_types = getattr(schema, "attribute_types", None) or {}
        if attribute_types:
            selected = [name for name in wanted if name in attribute_types]
            return selected or ["*"]
        return list(wanted)

    def _groups(self, connection: Connection, user_dn: str) -> list[str]:
        if not settings.LDAP_GROUP_BASE_DN:
            return []
        group_filter = settings.LDAP_GROUP_FILTER.format(user_dn=escape_filter_chars(user_dn))
        connection.search(
            settings.LDAP_GROUP_BASE_DN,
            group_filter,
            search_scope=SUBTREE,
            attributes=[],
        )
        if (connection.result or {}).get("result") != 0:
            raise LDAPException(gettext("The search for LDAP groups failed or returned incomplete results."))
        groups = [entry.entry_dn.strip().casefold() for entry in connection.entries]
        if len(groups) != len(set(groups)):
            raise ImproperlyConfigured(gettext("The LDAP search returned groups with ambiguous DNs."))
        return groups

    @staticmethod
    def _first(attributes: dict[str, Any], name: str) -> str:
        value = attributes.get(name, "")
        if isinstance(value, list):
            return str(value[0]) if value else ""
        return str(value or "")

    @staticmethod
    def _subject(attributes: dict[str, Any]) -> str:
        value = attributes.get(settings.LDAP_SUBJECT_ATTRIBUTE)
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, bytes):
            formatter = _BINARY_SUBJECT_FORMATTERS.get(settings.LDAP_SUBJECT_ATTRIBUTE)
            formatted = formatter(value) if formatter is not None else None
            value = formatted if isinstance(formatted, str) else value.hex()
        subject = str(value or "").strip()
        if not subject:
            raise ImproperlyConfigured(
                gettext("The LDAP entry does not provide the immutable identifier {value0}.").format(
                    value0=f"{settings.LDAP_SUBJECT_ATTRIBUTE}"
                )
            )
        if len(subject) > 255:
            raise ImproperlyConfigured(gettext("The immutable LDAP identifier exceeds 255 characters."))
        return subject

    @staticmethod
    @transaction.atomic
    def _resolve_directory_user(attributes: dict[str, Any], *, provider: str, subject: str):
        create_candidates = []
        normalized = set()

        def remember(value: str) -> None:
            value = value.strip()
            folded = value.casefold()
            if not value or folded in normalized:
                return
            normalized.add(folded)
            create_candidates.append(value)

        for attribute in ("sAMAccountName", "uid"):
            remember(LDAPBackend._first(attributes, attribute))
        if not create_candidates:
            raise ImproperlyConfigured(
                gettext("The authenticated LDAP entry provides neither uid nor sAMAccountName.")
            )

        identity = (
            UserIdentity.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(
                source=UserIdentitySource.LDAP,
                provider=provider,
                subject=subject,
            )
            .first()
        )
        if identity:
            # Locked so a concurrent promotion to superuser can't slip past this check.
            user = lock_user(identity.user_id)
            if user.is_superuser:
                raise ImproperlyConfigured(
                    gettext("Local contingency accounts cannot be linked to the directory.")
                )
            return user, False

        legacy_identities = list(
            UserIdentity.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(
                source=UserIdentitySource.LDAP,
                subject="",
                user__username__iexact=create_candidates[0],
            )[:2]
        )
        if len(legacy_identities) == 1 and not (user := lock_user(legacy_identities[0].user_id)).is_superuser:
            legacy_identities[0].provider = provider
            legacy_identities[0].subject = subject
            legacy_identities[0].save(update_fields=["provider", "subject", "updated_at"])
            return user, False

        if User.objects.select_for_update().filter(username__iexact=create_candidates[0]).exists():
            raise ImproperlyConfigured(
                gettext(
                    "The LDAP identifier conflicts with a local account and requires administrative conciliation."
                )
            )
        return User.objects.get_or_create(username=create_candidates[0])

    @staticmethod
    def _sync_roles(user: User, groups: list[str]) -> None:
        normalized_map = {}
        for configured_group, mapping in settings.LDAP_GROUP_ROLE_MAP.items():
            group_dn = configured_group.strip().casefold()
            if not group_dn or group_dn in normalized_map:
                raise ImproperlyConfigured(
                    gettext("The LDAP mapping contains invalid or duplicate group DNs.")
                )
            normalized_map[group_dn] = mapping
        raw_entries: list[tuple[str, str | None, str | None]] = []
        role_pks: set[str] = set()
        unit_codes: set[str] = set()
        for group in groups:
            mapping = normalized_map.get(group.strip().casefold())
            if not mapping:
                continue
            entries = mapping if isinstance(mapping, list) else [mapping]
            for entry in entries:
                if isinstance(entry, str):
                    role = entry
                    unit_code = None
                elif isinstance(entry, dict):
                    role = entry.get("role")
                    unit_code = entry.get("unit")
                else:
                    raise ImproperlyConfigured(
                        gettext("Invalid LDAP mapping for group {value0}: report a role or object.").format(
                            value0=f"{group!r}"
                        )
                    )
                raw_entries.append((group, role, unit_code))
                if role is not None:
                    role_pks.add(role)
                if unit_code:
                    unit_codes.add(unit_code)
        active_roles = (
            set(AccessRole.objects.filter(pk__in=role_pks, active=True).values_list("pk", flat=True))
            if role_pks
            else set()
        )
        units_by_code = (
            {unit.code: unit for unit in OrganizationUnit.objects.filter(code__in=unit_codes)}
            if unit_codes
            else {}
        )
        desired_assignments = []
        for group, role, unit_code in raw_entries:
            if role not in active_roles:
                raise ImproperlyConfigured(
                    gettext(
                        "Invalid LDAP mapping for group {value0}: nonexistent or inactive role {value1}."
                    ).format(value0=f"{group!r}", value1=f"{role!r}")
                )
            unit = None
            if unit_code:
                unit = units_by_code.get(unit_code)
                if unit is None:
                    raise ImproperlyConfigured(
                        gettext("Invalid LDAP mapping for group {value0}: missing unit {value1}.").format(
                            value0=f"{group!r}", value1=f"{unit_code!r}"
                        )
                    )
            desired_assignments.append((role, unit))
        with transaction.atomic():
            from .sod import lock_access_changes

            lock_access_changes()
            try:
                desired_keys = {
                    (role_code, unit.pk if unit else None) for role_code, unit in desired_assignments
                }
                obsolete_ids = [
                    assignment.pk
                    for assignment in RoleAssignment.objects.select_for_update(of=("self",)).filter(
                        user=user, source=AssignmentSource.LDAP
                    )
                    if (assignment.role_id, assignment.unit_id) not in desired_keys
                ]
                RoleAssignment.objects.filter(pk__in=obsolete_ids).delete()
                for role_code, unit in desired_assignments:
                    RoleAssignment.objects.get_or_create(
                        user=user,
                        role_id=role_code,
                        unit=unit,
                        defaults={"source": AssignmentSource.LDAP},
                    )
            except ValidationError as exc:
                raise ImproperlyConfigured(
                    gettext(
                        "Invalid LDAP mapping: Synchronized roles are incompatible or sustain open responsibilities."
                    )
                ) from exc

    def get_user(self, user_id: int):
        return User.objects.filter(pk=user_id, is_active=True).first()
