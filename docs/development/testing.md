# Testing

[Index](README.md) · [Documentation](../README.md)

## Select the right suite

| Evidence needed | Entry point | Infrastructure |
| --- | --- | --- |
| Portable logic, HTTP behavior, template rendering | Default pytest; narrow by path or `-k` | In-memory SQLite, project environment |
| Triggers, locks, migrations, runtime privileges | `--ds=tests.settings.postgres`, markers `postgres`/`migration` | Dedicated PostgreSQL with database creation permission |
| Browser interaction | Pytest `--run-browser -m browser`, or seeded Playwright runner | Browser installation plus fixture-specific web/database/worker |
| External services | `--run-external -m external` | Explicit GLPI/SCF or other fixture configuration |
| Static analysis and dependency/image findings | `tests.sast.run`, `tests.audit.run` | Scanner tools, network/cache, digest-pinned images where required |
| Load, stress, recovery, soak | Existing `tests.performance`, `tests.load`, `tests.stress`, `tests.soak` | Disposable performance stack and matching workload/resources |

Pytest defaults to eight xdist workers with work stealing (`-n8 --dist=worksteal`). Workers start with consecutive tests, reusing fixtures, and redistribute queued tests when another worker becomes idle. Use `-n0` for a serial diagnostic run or `--dist=load` to compare with the previous scheduler. Slow checks (migration replays, the full synthetic acceptance seed) carry the `slow` marker and run only with `--run-slow`; `deploy/release_check.sh` passes it. PostgreSQL, browser, and external cases are deselected until their requirements are explicitly enabled; selecting `-m postgres` without PostgreSQL settings fails rather than silently testing SQLite.

## Portable tests

Pytest loads `tests.settings.sqlite`, uses in-memory SQLite, and does not require institutional spreadsheets or external services:

```bash
./.venv/bin/python -m pytest
./.venv/bin/python -m pytest \
  --cov=core --cov=governance --cov=compliance --cov=work --cov=integrations \
  --cov-report=term-missing:skip-covered
```

GLPI unit tests use simulated clients. Load, stress, and soak entrypoints share the Locust-based disposable performance harness.

Test source lives under `tests/`, grouped into unit, integration, migrations, security, audit,
architecture, acceptance, performance, load, stress, soak, SAST, support, and settings.
Shared setup belongs in `tests/support/`; tests must not import other test modules.
`planning_case` is built once per module (`planning_world`) and each test runs in a savepoint inside it; refetch objects instead of relying on in-memory state, and use `tests.support.work.deferred_responsibility_sync` when seeding many responsibility sources.
Transactional browser tests use serialized rollback to restore migration seed data between scenarios.
Use `pytest --collect-only` to inventory every Python case. Normal execution excludes
PostgreSQL-only, browser, and external-fixture cases unless their environment is selected.

```sh
./.venv/bin/python -m pytest tests/unit tests/architecture
./.venv/bin/python -m pytest --ds=tests.settings.postgres -m postgres
./.venv/bin/python -m pytest tests/acceptance --run-browser -m browser
./.venv/bin/python -m pytest --run-external -m external
./.venv/bin/python -m tests.sast.run
./.venv/bin/python -m tests.audit.run dependencies
./.venv/bin/python -m tests.performance.run setup --image localhost/govtic-performance:baseline
./.venv/bin/python -m tests.load run
./.venv/bin/python -m tests.stress run
./.venv/bin/python -m tests.soak run
```

Seeded Playwright suites run against fresh disposable PostgreSQL databases with their own
web server and worker: `./.venv/bin/python -m tests.acceptance.fixtures --browser all`.
Supply `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` for a
server on which the test role can create databases. Use `--suite` to select a scenario.
The external SCF regression reads the unmodified CSV export of the `SCF 2026.2`
worksheet at `artifacts/tests/fixtures/scf-2026-2.csv` when present, otherwise
`SCF_CSV_PATH` or the repository's `fixtures/scf.csv`. The expected structural
totals are checked for every source.

The official GLPI regressions require separate disposable GLPI 10 and GLPI 11
instances, selected by `GLPI10_E2E_URL` and `GLPI11_E2E_URL`. Enable the legacy API
and provision the test app/user tokens on both. GLPI 11 additionally needs its
high-level API enabled and an OAuth client with the `password` grant and `api`
scope; supply `GLPI11_E2E_CLIENT_ID`, `GLPI11_E2E_CLIENT_SECRET`,
`GLPI11_E2E_USERNAME` and `GLPI11_E2E_PASSWORD`. Approve the HTTPS fixture origins
through `GLPI_ALLOWED_PRIVATE_ORIGINS` and provide their test CA through
`GLPI_CA_BUNDLE`. These tests create and change remote records, so use test-only
instances. Missing configuration fails an explicitly selected external run.
The seeded runner and host WebKit journeys start a temporary browser server from the pinned
Playwright image when needed. `PLAYWRIGHT_WEBKIT_WS_ENDPOINT` can select an existing server.

Timed workloads use the existing disposable performance stack and share one Locust engine.
Compare performance runs only with matching CPU/RAM budgets, worker/thread counts,
snapshot hashes, user counts, warmup, and measurement windows. Results record these
inputs under `artifacts/tests/`; a shorter smoke run does not replace load qualification.
For bounded stress checks, `--duration` shortens the overload stages; the final
50-user recovery deadline remains five minutes, including down-ramp and draining.
Setup, session generation, and snapshots must precede measurement. Generated reports live
under `artifacts/tests/`; long soak runs are an explicit extended check. Test-only provisioning
commands are registered by test/acceptance settings and are absent from production images.

PostgreSQL regressions use `tests.settings.postgres`. Set `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_TEST_DB` with a name starting with `test_govtic_`; select `--ds=tests.settings.postgres`. Use a disposable database. These tests cover triggers and concurrent locking that SQLite cannot reproduce.

With the dedicated database from [local setup](setup.md), load its connection values explicitly:

```bash
POSTGRES_TEST_DB=test_govtic_docs \
uv run --env-file .env --frozen python -m pytest \
  --ds=tests.settings.postgres --create-db -m 'postgres or migration'
```

Do not overlap runs that share reusable databases. On PostgreSQL, `--reuse-db` recreates the test database: kept state either lacks seed data or holds append-only audit rows that the serialized reload cannot overwrite. xdist manages its worker databases; separate invocations still need independent test database names.

Test databases are not migrated from scratch on every run (a full replay takes about 4.5 minutes). The first run keeps the migrated result as a template keyed by the migration files and the helpers they import: `/tmp/govtic-test-template-<digest>.sqlite3` on SQLite, a `test_govtic_template_<digest>` database on PostgreSQL (the user needs `CREATEDB`). Later runs copy it in a few seconds. After a migration is added or the newest one edited, the build starts from the largest template whose migrations are all unchanged and applies only the rest. If a template is suspect, delete the files or drop the `test_govtic_template_*` databases.

For performance tooling, install its optional group with `uv sync --frozen --group performance`. Read `python -m tests.performance.run --help` for setup/snapshot/session/run commands before measuring. The existing harness must target its disposable stack; it is not a load generator for production by default.


## API and release checks

Authenticated API documentation is at `/api/v1/docs/`. Keep `spectacular --validate` in the review cycle to detect serializer, route, and schema drift.

`tests/security/test_route_access_sweep.py` GETs every named `/manage/` and `/api/v1/` route as an anonymous user and as a user without roles. It fails on any 5xx, on anonymous access, on listed data, or on a parameterless create/edit/import page opening. New routes are covered automatically; a failure there is an authorization defect, not a test to adjust.

`deploy/release_check.sh` runs the portable suite, all PostgreSQL-required and migration regressions, Ruff, migration drift, OpenAPI validation, asset builds with a check that committed `static/` files match the build, Python/npm dependency audits, Trivy scans of application/PostgreSQL/Nginx images, and operational preflight. Supply `GOVTIC_IMAGE`, `TRIVY_IMAGE` by digest, and `GOVTIC_ENV_FILE` for an isolated, initialized and migrated production-like installation using the candidate image (not an `ACCEPTANCE_MODE=true` stack). Configure the PostgreSQL test variables separately with `POSTGRES_TEST_DB=test_govtic_release` against a disposable server. Download all Compose images first. Trivy runs in Podman against an exported image archive without mounting the host socket. Set `RUN_ACCEPTANCE=1` to also run the acceptance layers: the complete browser runner against a running [acceptance stack](acceptance.md) (`ACCEPTANCE_BASE_URL`) plus all isolated seeded suites, and the browser pytest journeys. These use the same disposable PostgreSQL variables. The script neither publishes images nor creates commits. Security findings stop release and require correction or an explicit decision outside the script.

`.github/workflows/ci.yml` runs the fast subset on every push and pull request: Ruff check and format, migration drift, `manage.py check`, OpenAPI validation, the portable SQLite suite, and the committed-`static/` build check. PostgreSQL, slow, browser, SAST, and audit gates remain release-check only.

Operational regressions live in `tests/integration/test_production_readiness.py` and `tests/audit/test_production_postgres.py`. Run the latter only on disposable PostgreSQL: it creates a temporary role and tests allowed INSERT, denied UPDATE/DELETE/TRUNCATE/DDL, and audit-chain concurrency. Historical migration models remain uninstrumented; active audited models use transactions for normal and bulk writes.

OpenTelemetry is disabled by default in development (`OTEL_SDK_DISABLED=true`). Production may leave it off; when enabled, the production check requires a valid HTTPS collector configuration. Test exporters against an isolated collector, including collector outages, payload privacy, and multiple Gunicorn worker initialization.
