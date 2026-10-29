# Acceptance and integration fixtures

[Index](README.md) · [Documentation](../README.md)

## Local acceptance environment

`compose.acceptance.yml` is independent of production. It starts PostgreSQL 15, OpenLDAP, MariaDB 10.11, GLPI 10.0.26, Mailpit 1.31.0, RustFS (S3 object storage for private media; bucket created at initialization), initialization, web, worker, Nginx, and optional Playwright 1.62.1 under the `test` profile. Published services bind only to `127.0.0.1`.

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
| iGovManager | <http://127.0.0.1:8084/> |
| GLPI | <http://127.0.0.1:8081/> |
| Mailpit | <http://127.0.0.1:8025/> |
| RustFS console | <http://127.0.0.1:9001/> (`govtic-acceptance` / `govtic-rustfs-acceptance-only`) |
| LDAP | `ldap://127.0.0.1:10389` |

Override ports with `ACCEPTANCE_HTTP_PORT`, `ACCEPTANCE_GLPI_PORT`, `ACCEPTANCE_MAILPIT_PORT`, and `ACCEPTANCE_LDAP_PORT`. `LDAP_GROUP_ROLE_MAP_FILE` points to the in-container role JSON, normally `deploy/ldap-demo/role-map.json`. Tests accept `ACCEPTANCE_BASE_URL`.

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

Override GLPI tokens through `GLPI10_E2E_APP_TOKEN`/`GLPI10_E2E_USER_TOKEN` consistently in provisioning and tests.

`admin.local` has only the global `ADMIN` role: it opens Settings and shows Settings before Tasks,
without business navigation groups. Organization and units are maintained through Settings.
Accounts with explicit business permissions retain their business navigation and Tasks landing page.

### Browser and official GLPI tests

Chromium is the default with one worker and deterministic ordering. Failure traces, screenshots, videos, and HTML reports go to `artifacts/tests/acceptance/`.

```bash
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps playwright
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps \
  playwright npm run test:acceptance:all
```

The second command includes installed Firefox and WebKit. UI workflows run in English, the source language; canonical-route and language-selector coverage also checks Portuguese and Spanish.

These stack commands defer suites that require their own seed and database. For complete browser
coverage, configure a **disposable PostgreSQL server** with `POSTGRES_HOST`, `POSTGRES_PORT`,
`POSTGRES_USER` and `POSTGRES_PASSWORD`, then run from the host:

```bash
ACCEPTANCE_BASE_URL=http://127.0.0.1:8084 \
ACCEPTANCE_GLPI_URL=http://127.0.0.1:8081 \
ACCEPTANCE_MAILPIT_URL=http://127.0.0.1:8025 \
  .venv/bin/python -m tests.acceptance.run --browser all
```

`npm run test:acceptance:complete -- --browser chromium` runs the same two layers for Chromium.
Use the published host ports in the three acceptance URLs; Compose service names are only
resolvable inside its network. Adjust the GLPI URL if `ACCEPTANCE_GLPI_PORT` was overridden.
The runner preserves the stack report and prepares every suite in
`tests/acceptance/fixtures.py` on its own database cloned from a migrated template. The seeded
layer fails on skipped tests, incomplete setup or browser failures. Its summary names the stack
cases deferred to that layer; do not count the stack's deferred cases as independent coverage.
Run only the seeded layer with `.venv/bin/python -m tests.acceptance.fixtures --browser chromium`.
Both runners accept `--output` for a new evidence directory and never overwrite an earlier run.
The complete runner records setup or engine failures in its consolidated summary and continues
with the remaining browsers, returning a nonzero exit status if any layer failed.

The Python browser journeys are a separate acceptance layer:

```bash
.venv/bin/python -m pytest tests/acceptance --run-browser --run-slow
.venv/bin/python -m pytest tests/acceptance --ds=tests.settings.postgres \
  --run-browser -m 'browser and postgres' -n0
```

The second command includes real Gantt recalculation against disposable PostgreSQL. Configure
`POSTGRES_TEST_DB` with a `test_govtic_` prefix as described in [Testing](testing.md).

Build the pinned Playwright image first for `--browser all` or `--browser webkit`. Host-driven
WebKit uses a temporary localhost-only browser server in that image; the runner removes that
container afterwards. Chromium and Firefox use the installed host engines.

`ACCEPTANCE_OUTPUT_DIR` isolates a direct Playwright run's results, HTML and JSON reports.
`ACCEPTANCE_STATE_DIR` selects the private directory holding the contingency account's enrolled
TOTP key. Reuse that state directory for subsequent runs against the same stack; use a new one
for a fresh stack. Keep it out of shared reports. The Compose runner uses its own state volume.

`page-sweep.spec.js` is the stack-wide smoke check. It follows every `/manage/` link reachable by `operator.local`, visiting each route shape once. Workflow catalog pages are sampled, 15 keys per collection. A page fails on an error status, a script error, a console error (CSP violations included) or a failed asset or partial. The crawl is GET-only and takes about five minutes. The same spec opens every sidebar link of each persona and expects 200, so a menu never offers a page its role cannot open. A failure there is an application defect, not a test to adjust.

Test the official GLPI 10 image through the stack's HTTPS endpoint and trusted local CA:

```bash
podman compose -f compose.acceptance.yml --profile test build pytest
podman compose -f compose.acceptance.yml --profile test run --rm --no-deps pytest
```

Use the same `-p` project and port overrides as startup. This separate test image installs dev
dependencies, runs Django with a disposable SQLite database, and mounts the acceptance CA.
It contacts `https://glpi-tls.local` only through the acceptance network. HTTP and unverified TLS
are intentionally refused. The default command selects the `[10]` case explicitly. To test
GLPI 11, provision that version separately with its HTTPS origin, CA and OAuth configuration,
then select `[11]`; invoking the full parametrized file requires both versions to be configured.

Named volumes retain databases, GLPI objects, messages, RustFS objects (private media), static files, cache, and the runner's enrolled TOTP key. The destructive local reset is:

```bash
podman compose -f compose.acceptance.yml down -v
```

Volumes migrated before the 2026-09-24 or 2026-10-20 consolidated migration history fail at initialization with inconsistent migration history. Reset them once with the command above.

Datasets created before private media moved to RustFS reference files in the retired `acceptance_private_media` volume, and their downloads fail with 500. Reset once with the command above.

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

| Username | Directory roles (`tests/support/acceptance.py`) | Extra roles from the synthetic load |
| --- | --- | --- |
| `ana.admin` | `ADMIN` | — |
| `bruno.governanca` | `GOVERNANCE_MANAGER`, `VIEWER` | `ACCEPTANCE_WORK_MANAGER` (global), `ACE-PLANNING-ARCHITECTURE` in `TIC` |
| `carla.conformidade` | `COMPLIANCE_MANAGER`, `VIEWER` | — |
| `diego.arquiteto` | `SERVICE_ARCHITECT` globally and in `TIC`, `GOVERNANCE_MANAGER` | `ACCEPTANCE_WORK_MANAGER` (global), `ACE-PROD` in `TIC` |
| `elena.contratos` | `CONTRACT_MANAGER` | — |
| `fabio.fiscal` | `CONTRACT_INSPECTOR` in `ADM`, `VIEWER` | — |
| `gina.editorial` | `EDITOR` | — |
| `hugo.auditor` | `AUDITOR` | — |
| `iris.leitora` | `VIEWER` | — |
| `marta.projetos` | `PROJECT_MANAGER` | — |
| `joao.multifuncao` | `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `PUBLISHER` | — |
| `katia.tic` | `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `EDITOR` and `VIEWER` in `TIC` | `ACCEPTANCE_WORK_MANAGER`, `ACE-PROD` and planning contributor in `TIC` |
| `lucia.inconsistente` | Incompatible `AUDITOR` + `COMPLIANCE_MANAGER`; login must fail | — |

Unit-scoped roles require existing `TIC` and `ADM` units. Create them as `ana.admin` under Settings → Units. Stop the directory with `podman rm -f govtic-ldap`. Usernames and personal names are stable fixture identities.

The full acceptance initializer also creates local human financial personas using the shared
acceptance password: `olivia.financeiro` has `FINANCIAL_EXECUTOR` in ADM and TIC,
`paulo.pagamentos` has `PAYMENT_OFFICER` in ADM and TIC, and `renata.financeiro.tic` has execution
only in TIC for negative scope checks. Contract and budget managers keep their existing roles;
they do not gain financial writing merely because the test needs to record a commitment.

### Compliance and risk journey with isolated evidence

Run `.venv/bin/python -m tests.acceptance.compliance_risk --browser all` after starting the healthy `compose.acceptance.yml` stack and installing the Chromium and Firefox engines required by the repository Playwright version. Build `podman compose -f compose.acceptance.yml --profile test build playwright` for the pinned WebKit runtime; WebKit runs through a localhost-only browser server in that disposable container so the host does not need Ubuntu browser libraries. Use `--output artifacts/tests/<new-run>` to select a new evidence directory. The runner reads a PostgreSQL snapshot of `govtic-acceptance`, creates a disposable PostgreSQL and Mailpit for each engine, and starts the local web server and worker with private local storage. It removes the disposable containers afterward. It never restores over the source database or contacts the simulated external decision authorities.

The permanent complementary compliance suite runs before the business journey, retaining the already approved planning path. Its API preparation and API-specific permission proofs are explicitly identified in the appendix. The main SSDP/TDA-06 journey uses real login and separate contexts for each person; it creates a plan revision, links the risk, reconsiders proposals, alternatives and resource limits, obtains independent deliberations and configures and activates a new baseline through the interface. Initial and later samples name the ten versions from the beginning. Control correction, control reassessment and residual risk assessment remain separate steps.

The output includes an illustrated HTML and Markdown report, numbered screenshots, traces, logs, downloaded files, automatic accessibility results, Mailpit messages, persisted state and a SHA-256 manifest. The report distinguishes browser evidence from backend regression coverage and records failed runs as failures. Use a new output directory to preserve the original report and earlier evidence. Files supplied as external decisions, protocols and audit documents are explicitly fictitious test fixtures.

In the isolated Linux WebKit runtime, CSV attachments may render inline despite `Content-Disposition: attachment`. The durable runner records the actual response received after clicking the UI export link. Because the WebKit protocol may strip the UTF-8 BOM from inline text, it preserves that observation in `inline-exports` and records a separate authenticated HTTP GET to the same URL as a byte-integrity proof. `browser-exports.jsonl` distinguishes the UI observation and the HTTP proof; the original PDF/CSV bytes are reconciled and checked against persisted hashes. This runtime behavior is recorded separately from application defects.
