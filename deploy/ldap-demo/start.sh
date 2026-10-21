#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
cd "$ROOT"

if [ ! -x ./.venv/bin/python ]; then
  echo "Crie o ambiente com: uv sync --frozen" >&2
  exit 1
fi

if ! podman inspect --type container govtic-ldap >/dev/null 2>&1 \
  || [ "$(podman inspect -f '{{.State.Running}}' govtic-ldap)" != true ]; then
  podman rm -f govtic-ldap >/dev/null 2>&1 || true
  podman run -d --name govtic-ldap \
    -p 127.0.0.1:10389:389 \
    -e LDAP_ORGANISATION='iGovManager Demo' \
    -e LDAP_DOMAIN=govtic.local \
    -e LDAP_ADMIN_PASSWORD='govtic-ldap-admin' \
    -e LDAP_TLS=false \
    -e LDAP_REMOVE_CONFIG_AFTER_SETUP=false \
    docker.io/osixia/openldap:1.5.0@sha256:18742e9c449c9c1afe129d3f2f3ee15fb34cc43e5f940a20f3399728f41d7c28 >/dev/null
fi

./.venv/bin/python deploy/ldap-demo/load.py

export DJANGO_TEST_SQLITE="${DJANGO_TEST_SQLITE:-1}"
export LDAP_URI='ldap://127.0.0.1:10389'
export LDAP_BIND_DN='cn=admin,dc=govtic,dc=local'
export LDAP_BIND_PASSWORD='govtic-ldap-admin'
export LDAP_USER_BASE_DN='ou=users,dc=govtic,dc=local'
export LDAP_GROUP_BASE_DN='ou=groups,dc=govtic,dc=local'
export LDAP_START_TLS=false
export LDAP_TLS_VALIDATE=false
export LDAP_GROUP_ROLE_MAP="$(./.venv/bin/python -c 'import json; print(json.dumps(json.load(open("deploy/ldap-demo/role-map.json")), separators=(",", ":")))')"

exec ./.venv/bin/python manage.py runserver 127.0.0.1:8000 "$@"
