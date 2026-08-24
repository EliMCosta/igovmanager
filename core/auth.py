from __future__ import annotations

import logging
import ssl
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from ldap3 import ALL, AUTO_BIND_TLS_BEFORE_BIND, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

from .models import (
    AccessRole,
    AssignmentSource,
    OrganizationUnit,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
)

logger = logging.getLogger(__name__)
User = get_user_model()
DIRECTORY_USER_ATTRIBUTES = ("uid", "sAMAccountName", "givenName", "sn", "mail", "cn")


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
            server = Server(settings.LDAP_URI, get_info=ALL, tls=tls, connect_timeout=5)
            with Connection(
                server,
                user=settings.LDAP_BIND_DN or None,
                password=settings.LDAP_BIND_PASSWORD or None,
                auto_bind=AUTO_BIND_TLS_BEFORE_BIND if settings.LDAP_START_TLS else True,
                receive_timeout=8,
                check_names=False,
            ) as service_connection:
                found = service_connection.search(
                    settings.LDAP_USER_BASE_DN,
                    user_filter,
                    search_scope=SUBTREE,
                    attributes=self._search_attributes(service_connection),
                    size_limit=2,
                )
                if not found or len(service_connection.entries) != 1:
                    return None
                entry = service_connection.entries[0]
                user_dn = entry.entry_dn
                attributes = entry.entry_attributes_as_dict
                groups = self._groups(service_connection, user_dn)
            with Connection(
                server,
                user=user_dn,
                password=password,
                auto_bind=True,
                receive_timeout=8,
                check_names=False,
            ):
                pass
        except LDAPException:
            logger.exception("LDAP authentication failed for %s", username)
            return None

        try:
            with transaction.atomic():
                user, created = self._resolve_directory_user(attributes, username=username.strip())
                if not created and not user.is_active:
                    return None
                user.first_name = self._first(attributes, "givenName")[:150]
                user.last_name = self._first(attributes, "sn")[:150]
                user.email = self._first(attributes, "mail")[:254]
                user.set_unusable_password()
                user.save()
                UserIdentity.objects.update_or_create(
                    user=user,
                    defaults={
                        "source": UserIdentitySource.LDAP,
                        "last_directory_sync_at": timezone.now(),
                    },
                )
                self._sync_roles(user, groups)
        except ImproperlyConfigured:
            logger.exception("LDAP identity could not be resolved for %s", username)
            return None
        return user

    @staticmethod
    def _search_attributes(
        connection: Connection, wanted: tuple[str, ...] = DIRECTORY_USER_ATTRIBUTES
    ) -> list[str]:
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
            attributes=["cn"],
        )
        return [self._first(entry.entry_attributes_as_dict, "cn") for entry in connection.entries]

    @staticmethod
    def _first(attributes: dict[str, Any], name: str) -> str:
        value = attributes.get(name, "")
        if isinstance(value, list):
            return str(value[0]) if value else ""
        return str(value or "")

    @staticmethod
    @transaction.atomic
    def _resolve_directory_user(attributes: dict[str, Any], username: str | None = None):
        create_candidates = []
        lookup_values = []
        normalized = set()

        def remember(value: str, *, for_create: bool = False) -> None:
            value = value.strip()
            folded = value.casefold()
            if not value or folded in normalized:
                return
            lookup_values.append(value)
            normalized.add(folded)
            if for_create:
                create_candidates.append(value)

        for attribute in ("sAMAccountName", "uid"):
            remember(LDAPBackend._first(attributes, attribute), for_create=True)
        remember(username or "")
        remember(LDAPBackend._first(attributes, "mail"))
        if not create_candidates:
            raise ImproperlyConfigured("A entrada LDAP autenticada não informa uid nem sAMAccountName.")

        identity_query = Q()
        for candidate in lookup_values:
            identity_query |= Q(username__iexact=candidate)
        matches = list(User.objects.select_for_update().filter(identity_query).order_by("pk")[:2])
        if len(matches) > 1:
            raise ImproperlyConfigured("Mais de uma conta local corresponde à mesma identidade LDAP.")
        if matches:
            return matches[0], False
        return User.objects.get_or_create(username=create_candidates[0])

    @staticmethod
    def _sync_roles(user: User, groups: list[str]) -> None:
        desired_assignments = []
        for group in groups:
            mapping = settings.LDAP_GROUP_ROLE_MAP.get(group)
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
                        f"Mapeamento LDAP inválido para o grupo {group!r}: informe um papel ou objeto."
                    )
                access_role = AccessRole.objects.filter(pk=role, active=True).first()
                if access_role is None:
                    raise ImproperlyConfigured(
                        f"Mapeamento LDAP inválido para o grupo {group!r}: "
                        f"papel {role!r} inexistente ou inativo."
                    )
                unit = None
                if unit_code:
                    unit = OrganizationUnit.objects.filter(code=unit_code).first()
                    if unit is None:
                        raise ImproperlyConfigured(
                            f"Mapeamento LDAP inválido para o grupo {group!r}: "
                            f"unidade {unit_code!r} inexistente."
                        )
                desired_assignments.append((access_role.pk, unit))
        with transaction.atomic():
            RoleAssignment.objects.filter(user=user, source=AssignmentSource.LDAP).delete()
            try:
                for role_code, unit in desired_assignments:
                    RoleAssignment.objects.get_or_create(
                        user=user,
                        role_id=role_code,
                        unit=unit,
                        defaults={"source": AssignmentSource.LDAP},
                    )
            except ValidationError as exc:
                raise ImproperlyConfigured(
                    "Mapeamento LDAP inválido: os papéis sincronizados são incompatíveis."
                ) from exc

    def get_user(self, user_id: int):
        return User.objects.filter(pk=user_id, is_active=True).first()
