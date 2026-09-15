from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.auth import LDAPBackend


def _authenticate_directory_user(settings, *, username: str, attributes: dict, result_code=0):
    settings.LDAP_URI = "ldap://directory.example.test"
    settings.LDAP_USER_BASE_DN = "ou=users,dc=example,dc=test"
    settings.LDAP_GROUP_BASE_DN = ""
    service_connection = MagicMock()
    service_connection.search.return_value = True
    service_connection.result = {"result": result_code}
    attributes = dict(attributes)
    uid = attributes.get("uid") or [username]
    attributes.setdefault(settings.LDAP_SUBJECT_ATTRIBUTE, [f"uuid-{uid[0]}"])
    service_connection.entries = [
        SimpleNamespace(
            entry_dn=f"uid={uid[0]},ou=users,dc=example,dc=test",
            entry_attributes_as_dict=attributes,
        )
    ]
    service_connection.open.return_value = None
    service_connection.closed = False
    service_connection.start_tls.return_value = True
    service_connection.bind.return_value = True
    bind_connection = MagicMock()
    bind_connection.open.return_value = None
    bind_connection.closed = False
    bind_connection.start_tls.return_value = True
    bind_connection.bind.return_value = True

    with (
        patch("core.auth.Server"),
        patch("core.auth.Connection", side_effect=[service_connection, bind_connection]),
    ):
        return LDAPBackend().authenticate(
            None,
            username=username,
            password="valid-directory-password",
        )
