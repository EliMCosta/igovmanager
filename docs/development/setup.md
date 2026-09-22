# Local setup

[Development index](README.md) · [Configuration reference](../reference/configuration.md)

## Prerequisites

- Linux with Python 3.13 or 3.14, uv, Node.js 22 or later, npm, and rootless Podman. Podman Compose is needed for acceptance/production stacks.
- PostgreSQL 15, provided below as a dedicated container. Do not use institutional databases for development or tests.
- Pango runtime libraries for PDF rendering and gettext tools for translation compilation. Debian/Ubuntu package names are `libpango-1.0-0`, `libpangoft2-1.0-0`, and `gettext`; consult [the Dockerfile](../../Dockerfile) for container prerequisites.

Run commands from a fresh repository checkout. Ports `8000` and `55432` must be free. If changing the database host port, change both the mapping and `POSTGRES_PORT` below.

## Install dependencies and assets

```bash
uv sync --frozen
npm ci
npm run build
./.venv/bin/django-admin compilemessages --ignore=.venv --ignore=node_modules
```

The Python lockfile includes development tools. The frontend build writes tracked generated assets; review those diffs when contributing.

## Create a local environment

This creates the Git-ignored `.env` with independent random secrets and mode `0600`. It refuses to overwrite an existing file: inspect and adapt an existing configuration locally first. The root `.env.example` describes production and is not a ready-to-run local configuration.

```bash
./.venv/bin/python - <<'PY'
import os
import secrets
from pathlib import Path
from cryptography.fernet import Fernet

values = {
    "DJANGO_DEBUG": "true",
    "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
    "CREDENTIAL_ENCRYPTION_KEYS": Fernet.generate_key().decode(),
    "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
    "DJANGO_SECURE_SSL_REDIRECT": "false",
    "POSTGRES_DB": "govtic_dev",
    "POSTGRES_USER": "govtic_dev",
    "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
    "POSTGRES_HOST": "127.0.0.1",
    "POSTGRES_PORT": "55432",
    "OTEL_SDK_DISABLED": "true",
    "EMAIL_BACKEND": "django.core.mail.backends.console.EmailBackend",
    "WORKER_HEARTBEAT_FILE": str(Path("private-media/worker-heartbeat.json").resolve()),
}
fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as file:
    file.write("\n".join(f"{key}={value}" for key, value in values.items()) + "\n")
Path("private-media").mkdir(exist_ok=True)
PY
```

`manage.py` does not load `.env`. Commands below use `uv run --env-file .env --frozen` explicitly. Existing shell variables override file values; clear conflicting settings from earlier environments. Do not `source` an environment file: directory filters and passwords may contain shell syntax. Account for dotenv interpolation when manually entering literal dollar signs.

## Start PostgreSQL

```bash
uv run --env-file .env --frozen podman run -d \
  --name govtic-dev-db \
  -e POSTGRES_DB -e POSTGRES_USER -e POSTGRES_PASSWORD \
  -p 127.0.0.1:55432:5432 \
  -v govtic-dev-db-data:/var/lib/postgresql/data \
  docker.io/library/postgres:15
podman exec govtic-dev-db pg_isready -U govtic_dev -d govtic_dev
```

Wait until `pg_isready` reports accepting connections. This container is independent of production Compose, whose database has no published host port. Resume it with `podman start govtic-dev-db`; changing the environment password does not change an initialized database password.

## Initialize the application and administrator

```bash
uv run --env-file .env --frozen python manage.py migrate
uv run --env-file .env --frozen python manage.py check
export LOCAL_ADMIN_USERNAME=admin
read -rsp 'Local administrator password (at least 14 characters): ' LOCAL_ADMIN_PASSWORD
export LOCAL_ADMIN_PASSWORD
uv run --env-file .env --frozen python manage.py bootstrap_admin
unset LOCAL_ADMIN_PASSWORD
```

Start Django:

```bash
uv run --env-file .env --frozen python manage.py runserver 127.0.0.1:8000
```

Visit `/account/login/`, sign in, enroll the displayed QR/manual key in an authenticator, and confirm a current TOTP code. Enrollment is required before protected pages or API access. Subsequent logins require the password and authenticator code. See [administrator recovery](../reference/commands.md#emergency-administrator).

## Start the worker and verify

In another terminal, from the same checkout:

```bash
uv run --env-file .env --frozen python manage.py runworker
```

The separate worker handles notifications, reports, imports, reconciliation, and periodic scheduling. Keep it running while using features that enqueue jobs.

```bash
curl --fail http://127.0.0.1:8000/account/live/
curl --fail http://127.0.0.1:8000/account/ready/
uv run --env-file .env --frozen python -m core.worker_health
uv run --env-file .env --frozen python manage.py verify_audit
```

Expect HTTP 200, a zero exit status for the worker check, and a valid audit chain. Readiness checks database connectivity, not migration completeness or integrations.

| Surface | Local URL |
| --- | --- |
| Public portal | <http://127.0.0.1:8000/> |
| Management | <http://127.0.0.1:8000/manage/> |
| Authenticated API discovery | <http://127.0.0.1:8000/api/v1/> |
| Authenticated OpenAPI / Swagger | <http://127.0.0.1:8000/api/v1/schema/> / <http://127.0.0.1:8000/api/v1/docs/> |

An empty database has no synthetic acceptance scenario. Use [acceptance fixtures](acceptance.md) for LDAP personas and GLPI; use [testing](testing.md) for disposable test databases.

See [API usage](../reference/api.md) for session/CSRF examples and the currently observed authenticated-schema limitation.

## Stop or reset

Stop web and worker with Ctrl+C, then `podman stop govtic-dev-db`; data is preserved. To deliberately discard only this development database:

```bash
podman rm -f govtic-dev-db
podman volume rm govtic-dev-db-data
```

Private files remain in `private-media/`; decide separately whether to retain them. Preserve `.env` while its keys are needed to decrypt retained data.

## SQLite demonstration

After installing dependencies and generating the same local environment, a single-user demonstration can run without the PostgreSQL container:

```bash
DJANGO_TEST_SQLITE=1 uv run --env-file .env --frozen python manage.py migrate
DJANGO_TEST_SQLITE=1 uv run --env-file .env --frozen python manage.py bootstrap_admin
DJANGO_TEST_SQLITE=1 uv run --env-file .env --frozen python manage.py runserver 127.0.0.1:8000
```

Temporarily supply `LOCAL_ADMIN_PASSWORD` as above for bootstrap, then unset it. Data lives in the ignored `.test.sqlite3`. If starting a worker, use the same `DJANGO_TEST_SQLITE=1` prefix. SQLite does not establish PostgreSQL locking, concurrent queue, or immutability guarantees.
