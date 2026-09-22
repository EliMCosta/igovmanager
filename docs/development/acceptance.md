# Acceptance and integration fixtures

[Index](README.md) · [Documentation](../README.md)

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

Chromium is the default with one worker and deterministic ordering. Failure traces, screenshots, videos, and HTML reports go to `artifacts/tests/acceptance/`.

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
./.venv/bin/python -m pytest tests/acceptance/test_glpi_official_images.py --run-external
```

Named volumes retain databases, GLPI objects, messages, RustFS objects, private media, static files, cache, and the runner's enrolled TOTP key. The destructive local reset is:

```bash
podman compose -f compose.acceptance.yml down -v
```

The default project is `govtic-acceptance` on `govtic-acceptance_default`, separate from production. Overrides with `-p`/`COMPOSE_PROJECT_NAME` must match for startup and teardown. Old stacks named `govtic` use `podman compose -p govtic -f compose.acceptance.yml down -v` for teardown.

Use Compose `exec web` or `run --rm --no-deps web` for helper commands. Manually attached containers lack Compose ownership labels and can prevent network removal; stop them before resetting. `--remove-orphans` does not remove unlabeled containers.


## Local OpenLDAP

The standalone LDAP helper uses port `10389`, which conflicts with the full acceptance directory if it is already running. Use one fixture at a time. After [local setup](setup.md) has generated the debug environment, initialize its default SQLite demonstration database and launch the helper with explicit environment loading:

```bash
DJANGO_TEST_SQLITE=1 uv run --env-file .env --frozen python manage.py migrate
uv run --env-file .env --frozen ./deploy/ldap-demo/start.sh
```

The helper starts the demonstration directory and Django login at <http://127.0.0.1:8000/account/login/>. It defaults to SQLite but does not migrate it or create the application signing/encryption keys itself. It uses no TLS and is only for local development. Set `DJANGO_TEST_SQLITE=0` explicitly to use the configured development PostgreSQL instead.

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
