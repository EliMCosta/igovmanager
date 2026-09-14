# GovTIC

Open ICT governance platform for public organizations, built with Django. GovTIC combines IT processes and services, contracts, suppliers, guiding documents, PETI/PDTI planning, institutional and ICT objectives, risks, indicators, continuity, changes, topology, publication, and GLPI integration.

Licensed under [AGPL-3.0](LICENSE). Use Podman and Podman Compose for containers, and the project `.venv` for Python commands.

English is canonical for maintained source, documentation, and fixed URL paths. Portuguese and Spanish remain available interface translations. See the [URL/API migration instructions](docs/operations.md#english-url-and-api-cutover) for the direct replacement of Portuguese routes.

## Features and stack

- Hierarchical IT process and service catalogs, with canonical topology relationships between processes, services, components, and contracts.
- Global and organizational-unit RBAC; LDAP authentication and an emergency local account protected by individual TOTP.
- Versioned guiding documents and institutional plans (PEI), including mission, vision, values, themes, institutional objectives, and annual indicator targets.
- PETI/PDTI planning with institutional objective → ICT objective → goal → action → need alignment and OKR views.
- Governance decisions, risks, indicators, measurements, change impact snapshots, and window conflict checks.
- SCF compliance catalogs, baselines, assessments, private evidence, findings, and external audits.
- Projects, teams, and tasks integrated with module responsibilities.
- RTO/RPO continuity plans and exercises; contract, financial, and supplier oversight.
- Editorial publication with separate editors and publishers, a public portal, and authenticated REST API.
- Immutable audit, durable jobs, and GLPI 10/11 synchronization.

The stack uses Python 3.13/3.14, Django 5.2, Django REST Framework, PostgreSQL 15, Gunicorn, Nginx, Tailwind CSS, locally bundled HTMX/Cytoscape, and Podman 5/Podman Compose. Default automated tests use in-memory SQLite.

## Local development

Install dependencies and build assets:

```bash
uv sync --frozen
npm ci
npm run build
cp .env.example .env
```

Set a strong local `POSTGRES_PASSWORD` and, if needed, `HTTP_PORT=8084`. Start the database:

```bash
podman compose up -d postgres
podman compose ps
```

Make PostgreSQL reachable from the local Django process and export matching settings:

```bash
export POSTGRES_HOST=127.0.0.1
export POSTGRES_DB=govtic
export POSTGRES_USER=govtic
export POSTGRES_PASSWORD='strong-local-password'
export DJANGO_SECRET_KEY='local-development-signing-key'
./.venv/bin/python manage.py migrate
./.venv/bin/python manage.py runserver 127.0.0.1:8000
```

Do not `source` the environment file: LDAP values may contain characters that must remain literal. Run `./.venv/bin/python manage.py runworker` in another terminal with the same environment.

Local endpoints:

- Public portal: <http://127.0.0.1:8000/>
- Management: <http://127.0.0.1:8000/management/>
- Health: <http://127.0.0.1:8000/account/health/>
- API: <http://127.0.0.1:8000/api/v1/>
- Authenticated Swagger: <http://127.0.0.1:8000/api/v1/docs/>

The frontend uses Tailwind v4, Django templates, HTMX, and JavaScript. Build compiles `frontend/app.css` into `static/css/govtic.css` and copies local fonts/libraries. Use `npm run watch:css` during development or `npm run build:css` for CSS alone. Build before collecting static files.

### SQLite demonstration

For a local demonstration without PostgreSQL:

```bash
DJANGO_TEST_SQLITE=1 ./.venv/bin/python manage.py migrate
DJANGO_TEST_SQLITE=1 ./.venv/bin/python manage.py runserver 127.0.0.1:8000
```

The persistent `.test.sqlite3` file is ignored by Git. Production, concurrent queues, locks, and database-specific guarantees require PostgreSQL.

## Local OpenLDAP

`./deploy/ldap-demo/start.sh` starts the demonstration directory and Django login at <http://127.0.0.1:8000/account/login/>. It uses no TLS and is only for local development.

All persona passwords are `GovTicDemo!2026`. Directory bind is `cn=admin,dc=govtic,dc=local` / `govtic-ldap-admin`.

| Username | Roles |
| --- | --- |
| `ana.admin` | `ADMIN` |
| `bruno.governanca` | `GOVERNANCE_MANAGER`, `VIEWER` |
| `carla.conformidade` | `COMPLIANCE_MANAGER`, `VIEWER` |
| `diego.arquiteto` | `SERVICE_ARCHITECT` globally and in `TIC` |
| `elena.contratos` | `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR` |
| `fabio.fiscal` | `CONTRACT_INSPECTOR` in `ADM`, `VIEWER` |
| `gina.editorial` | `EDITOR`, `PUBLISHER` |
| `hugo.auditor` | `AUDITOR`, `SERVICE_ARCHITECT` |
| `iris.leitora` | `VIEWER` |
| `joao.multifuncao` | `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR`, `EDITOR`, `PUBLISHER`, `AUDITOR` |
| `katia.tic` | `SERVICE_ARCHITECT` and `CONTRACT_MANAGER` in `TIC`, `EDITOR` |
| `lucia.inconsistente` | Incompatible `AUDITOR` + `COMPLIANCE_MANAGER`; login must fail |

Unit-scoped roles require existing `TIC` and `ADM` units. Create them as `ana.admin` under Settings → Units. Stop the directory with `podman rm -f govtic-ldap`. Usernames and personal names are stable fixture identities.

## Emergency local administrator

Provide a password of at least 14 characters only to the administrative command:

```bash
export LOCAL_ADMIN_USERNAME=admin
export LOCAL_ADMIN_PASSWORD='password-with-at-least-14-characters'
./.venv/bin/python manage.py bootstrap_admin
```

For an initialized container stack:

```bash
podman compose -f compose.yml -f compose.tls.yml exec \
  -e LOCAL_ADMIN_PASSWORD='password-with-at-least-14-characters' \
  web python manage.py bootstrap_admin
```

The command authorizes one MFA enrollment. First login requires enrollment through a QR code or manual key and confirmation of TOTP before protected functionality becomes available. Do not keep `LOCAL_ADMIN_PASSWORD` in the permanent environment file.

If the authenticator is lost, set a new password and run `./.venv/bin/python manage.py bootstrap_admin --reset-mfa`. The next login repeats enrollment.

## Local acceptance environment

`compose.acceptance.yml` is independent of production. It starts PostgreSQL 15, OpenLDAP, MariaDB 10.11, GLPI 10.0.26, Mailpit 1.31.0, RustFS, initialization, web, worker, Nginx, and optional Playwright 1.62.1 under the `test` profile. Published services bind only to `127.0.0.1`.

```bash
podman compose -f compose.acceptance.yml up -d --build
podman compose -f compose.acceptance.yml ps
podman compose -f compose.acceptance.yml logs init glpi-bootstrap
```

Initialization mounts `fixtures/scf.csv`, checks the expected version/hash/structural totals, validates Django and migration coverage, applies pending migrations, provisions LDAP/GLPI, and loads the synthetic scenario before releasing the application. To validate another copy of the same official distribution:

```bash
ACCEPTANCE_SCF_SOURCE="$(realpath secure-controls-framework-scf-2026-2.csv)" \
  podman compose -f compose.acceptance.yml up -d --build
```

An existing dataset with the same version is verified and reused. Partial data, obsolete markers, invalid LDAP maps, rejected GLPI tokens, malformed flags, or an unexpected SCF distribution stop initialization with corrective instructions. To provision only components and identities, set `LOAD_SYNTHETIC_DATA=false`.

| Service | Default address |
| --- | --- |
| GovTIC | <http://127.0.0.1:8084/> |
| GLPI | <http://127.0.0.1:8081/> |
| Mailpit | <http://127.0.0.1:8025/> |
| RustFS S3 | <http://127.0.0.1:9000/> |
| RustFS console | <http://127.0.0.1:9001/rustfs/console/> |
| LDAP | `ldap://127.0.0.1:10389` |

Override ports with `ACCEPTANCE_HTTP_PORT`, `ACCEPTANCE_GLPI_PORT`, `ACCEPTANCE_MAILPIT_PORT`, `ACCEPTANCE_LDAP_PORT`, `ACCEPTANCE_RUSTFS_PORT`, and `ACCEPTANCE_RUSTFS_CONSOLE_PORT`. `LDAP_GROUP_ROLE_MAP_FILE` points to the in-container role JSON, normally `deploy/ldap-demo/role-map.json`. Tests accept `ACCEPTANCE_BASE_URL`.

Inside Compose, RustFS is at `http://rustfs:9000`, region `us-east-1`, using path-style addressing. Create test buckets through the console; objects persist in `acceptance_rustfs_data`. HTTP is only for local acceptance; production backups require external RustFS with HTTPS. Add RustFS to an existing stack using `podman compose -f compose.acceptance.yml up -d --no-deps rustfs`.

### Public test credentials

These values are public fixtures and must never protect real deployments or data.

| Purpose | Credential |
| --- | --- |
| Role-based global administrator without MFA | `admin.local` / `GovTicDemo!2026` |
| Emergency superuser | `contingencia` / `GovTicDemo!2026`; requires actual first-login TOTP enrollment |
| LDAP personas | Listed username / `GovTicDemo!2026` |
| Deliberately invalid LDAP identity | `lucia.inconsistente` / `GovTicDemo!2026`; login must fail |
| GLPI interface | `glpi` / `glpi` |
| GLPI App-Token | `govtic-e2e-app-token` |
| GLPI User-Token | `govtic-e2e-user-token` |
| RustFS console/S3 | `govtic-acceptance` / `govtic-rustfs-acceptance-only` |

Override GLPI tokens through `GLPI10_E2E_APP_TOKEN`/`GLPI10_E2E_USER_TOKEN` consistently in provisioning and tests. Override RustFS credentials through `ACCEPTANCE_RUSTFS_ACCESS_KEY`/`ACCEPTANCE_RUSTFS_SECRET_KEY`.

### Browser and official GLPI tests

Chromium is the default with one worker and deterministic ordering. Failure traces, screenshots, videos, and HTML reports go to `test-results/` and `playwright-report/`.

```bash
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps playwright
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps \
  playwright npm run test:acceptance:all
```

The second command includes installed Firefox and WebKit. Most existing UI workflows explicitly exercise Portuguese; canonical-route coverage also checks English and Spanish.

Test the official GLPI 10 image:

```bash
GLPI10_E2E_URL=http://127.0.0.1:8081 \
GLPI10_E2E_APP_TOKEN=govtic-e2e-app-token \
GLPI10_E2E_USER_TOKEN=govtic-e2e-user-token \
./.venv/bin/python -m pytest tests/test_glpi_official_images.py
```

Named volumes retain databases, GLPI objects, messages, RustFS objects, private media, static files, cache, and the runner's enrolled TOTP key. The destructive local reset is:

```bash
podman compose -f compose.acceptance.yml down -v
```

The default project is `govtic-acceptance` on `govtic-acceptance_default`, separate from production. Overrides with `-p`/`COMPOSE_PROJECT_NAME` must match for startup and teardown. Old stacks named `govtic` use `podman compose -p govtic -f compose.acceptance.yml down -v` for teardown.

Use Compose `exec web` or `run --rm --no-deps web` for helper commands. Manually attached containers lack Compose ownership labels and can prevent network removal; stop them before resetting. `--remove-orphans` does not remove unlabeled containers.

## Production and quality checks

Production uses distinct runtime database permissions, explicit migrations, OTLP/HTTPS telemetry, and Restic backups to external RustFS. Configure digest-pinned images, distinct passwords, TLS, and real endpoints following [Operations](docs/operations.md).

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations init-repository
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

Bootstrap is for initial installation only. Upgrades use `deploy/upgrade.sh IMAGE@sha256:DIGEST`; web restart never applies migrations. Failed restores leave maintenance active.

```bash
./.venv/bin/python -m pytest
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
DJANGO_SETTINGS_MODULE=config.test_settings ./.venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_SETTINGS_MODULE=config.test_settings ./.venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.test_settings ./.venv/bin/python manage.py spectacular --validate --file /tmp/govtic-openapi.yaml
npm run build
```

## Repository and documentation

| Directory | Responsibility |
| --- | --- |
| `config/` | Settings, URLs, WSGI, ASGI. |
| `core/` | Authentication, units, RBAC, audit, notifications, jobs. |
| `governance/` | Processes, services, governance, contracts, topology, publication. |
| `compliance/` | SCF, programs, assessments, evidence, findings, external audits. |
| `work/` | Projects, teams, tasks, pools, and cross-module planning execution. |
| `integrations/` | GLPI, webhooks, synchronization, reconciliation. |
| `templates/`, `static/` | Public and authenticated interfaces. |
| `deploy/`, `nginx/` | Startup, recovery, proxy, and demonstration LDAP. |
| `tests/`, `acceptance/` | Automated and browser acceptance tests. |
| `docs/` | Architecture, development, operations, and ADRs. |

See the [documentation index](docs/README.md), [user stories](docs/user-stories.md), [architecture](docs/architecture.md), [data model](docs/data-model.md), [data flow](docs/data-flow.md), [workflows](docs/workflows.md), [development](docs/development.md), [operations](docs/operations.md), and [architecture decisions](docs/adr/README.md).

Do not version secrets, certificates, backups, or institutional data. Use HTTPS, validated LDAP TLS, and production debug disabled. Treat databases and backups as sensitive, preserve editor/publisher segregation, and assign the narrowest required scope.
