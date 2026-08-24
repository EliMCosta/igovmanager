"""Load the demo LDIF into the local OpenLDAP once it accepts binds."""

from __future__ import annotations

import time
from pathlib import Path

from ldap3 import BASE, Connection, Server
from ldap3.core.exceptions import LDAPException

URI = "ldap://127.0.0.1:10389"
BIND_DN = "cn=admin,dc=govtic,dc=local"
BIND_PASSWORD = "govtic-ldap-admin"
LDIF_PATH = Path(__file__).with_name("ldif") / "01-demo.ldif"
ALREADY_EXISTS = 68


def _wait() -> None:
    server = Server(URI, connect_timeout=2)
    for _ in range(40):
        try:
            with Connection(server, BIND_DN, BIND_PASSWORD, auto_bind=True, receive_timeout=3) as connection:
                if connection.search("dc=govtic,dc=local", "(objectClass=*)", BASE):
                    return
        except LDAPException:
            time.sleep(0.5)
    raise SystemExit("OpenLDAP não respondeu em ldap://127.0.0.1:10389")


def _parse_ldif(text: str) -> list[tuple[str, list[str], dict[str, list[str]]]]:
    entries: list[tuple[str, list[str], dict[str, list[str]]]] = []
    dn = ""
    object_classes: list[str] = []
    attributes: dict[str, list[str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if dn:
                entries.append((dn, object_classes, attributes))
            dn, object_classes, attributes = "", [], {}
            continue
        key, _, value = line.partition(": ")
        if key == "dn":
            dn = value
        elif key == "objectClass":
            object_classes.append(value)
        else:
            attributes.setdefault(key, []).append(value)
    if dn:
        entries.append((dn, object_classes, attributes))
    return entries


def load() -> None:
    _wait()
    server = Server(URI, connect_timeout=5)
    with Connection(server, BIND_DN, BIND_PASSWORD, auto_bind=True, receive_timeout=8) as connection:
        if connection.search("ou=users,dc=govtic,dc=local", "(objectClass=organizationalUnit)", BASE):
            return
        for dn, object_classes, attributes in _parse_ldif(LDIF_PATH.read_text()):
            if connection.add(dn, object_classes, attributes):
                continue
            if connection.result.get("result") != ALREADY_EXISTS:
                raise SystemExit(f"Falha ao carregar {dn}: {connection.result}")


if __name__ == "__main__":
    load()
