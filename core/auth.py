from __future__ import annotations

import logging
import ssl
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from ldap3 import ALL, AUTO_BIND_TLS_BEFORE_BIND, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

from .models import AssignmentSource, OrganizationUnit, Role, RoleAssignment

logger = logging.getLogger(__name__)
User = get_user_model()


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
            ) as service_connection:
                found = service_connection.search(
                    settings.LDAP_USER_BASE_DN,
                    user_filter,
                    search_scope=SUBTREE,
                    attributes=["uid", "sAMAccountName", "givenName", "sn", "mail", "cn"],
                    size_limit=2,
                )
                if not found or len(service_connection.entries) != 1:
                    return None
                entry = service_connection.entries[0]
                user_dn = entry.entry_dn
                attributes = entry.entry_attributes_as_dict
                groups = self._groups(service_connection, user_dn)
            with Connection(server, user=user_dn, password=password, auto_bind=True, receive_timeout=8):
                pass
        except LDAPException:
            logger.exception("LDAP authentication failed for %s", username)
            return None

        with transaction.atomic():
            user, _ = User.objects.get_or_create(username=username.strip())
            user.first_name = self._first(attributes, "givenName")[:150]
            user.last_name = self._first(attributes, "sn")[:150]
            user.email = self._first(attributes, "mail")[:254]
            user.is_active = True
            user.set_unusable_password()
            user.save()
            self._sync_roles(user, groups)
        return user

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
    def _sync_roles(user: User, groups: list[str]) -> None:
        RoleAssignment.objects.filter(user=user, source=AssignmentSource.LDAP).delete()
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
                if role not in Role.values:
                    raise ImproperlyConfigured(
                        f"Mapeamento LDAP inválido para o grupo {group!r}: papel {role!r} desconhecido."
                    )
                unit = None
                if unit_code:
                    unit = OrganizationUnit.objects.filter(code=unit_code).first()
                    if unit is None:
                        raise ImproperlyConfigured(
                            f"Mapeamento LDAP inválido para o grupo {group!r}: "
                            f"unidade {unit_code!r} inexistente."
                        )
                RoleAssignment.objects.get_or_create(
                    user=user, role=role, unit=unit, defaults={"source": AssignmentSource.LDAP}
                )

    def get_user(self, user_id: int):
        return User.objects.filter(pk=user_id).first()
