# Development and testing

## Prerequisites

- Python 3.13 or 3.14 and a version of uv compatible with `uv.lock`.
- Node.js 22 or later and npm.
- PostgreSQL 15 for application execution; the default tests use in-memory SQLite.

Run all Python commands through the project virtual environment in `.venv`.

## Setup

Install locked dependencies and build local assets:

```bash
uv sync --frozen
npm ci
npm run build
```

To run Django outside containers, provide PostgreSQL and configure the process:

```bash
export POSTGRES_HOST=127.0.0.1
export POSTGRES_DB=govtic
export POSTGRES_USER=govtic
export POSTGRES_PASSWORD='local-password'
export DJANGO_SECRET_KEY='local-development-signing-key'
./.venv/bin/python manage.py migrate
./.venv/bin/python manage.py runserver
```

Run the worker in another terminal with the same environment:

```bash
./.venv/bin/python manage.py runworker
```

Use `DJANGO_DEBUG=true` only for development on a trusted network.

## Tests

Pytest loads `tests.settings.sqlite`, uses in-memory SQLite, and does not require institutional spreadsheets or external services:

```bash
./.venv/bin/python -m pytest
./.venv/bin/python -m pytest \
  --cov=core --cov=governance --cov=compliance --cov=work --cov=integrations \
  --cov-report=term-missing:skip-covered
```

GLPI unit tests use simulated clients. Load tests in `tests/load/` use k6 and must target authorized environments.

Test source lives under `tests/`, grouped into unit, integration, migrations, security, audit,
architecture, acceptance, performance, load, stress, soak, SAST, support, and settings.
Shared setup belongs in `tests/support/`; tests must not import other test modules.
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
worksheet at `artifacts/tests/fixtures/scf-2026-2.csv`.
For container-hosted WebKit, set `PLAYWRIGHT_WEBKIT_WS_ENDPOINT` to its Playwright server.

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

## Checks before submitting a change

```bash
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py spectacular \
  --validate --file /tmp/govtic-openapi.yaml
UV_CACHE_DIR=/tmp/govtic-uv-cache uv lock --check --offline
npm run build
npm ls --all
sh -n deploy/start-web.sh deploy/backup.sh deploy/restore.sh
```

Deployment checks require disposable values and production-equivalent configuration, including the credential encryption and telemetry settings required by `.env.example`:

```bash
DJANGO_DEBUG=false \
DJANGO_SECRET_KEY='long-disposable-signing-key-for-deployment-checks' \
POSTGRES_PASSWORD='disposable-password' \
DJANGO_ALLOWED_HOSTS='govtic.example' \
DJANGO_CSRF_TRUSTED_ORIGINS='https://govtic.example' \
DJANGO_SECURE_SSL_REDIRECT=true \
./.venv/bin/python manage.py check --deploy
```

## Migrations

After changing models:

```bash
./.venv/bin/python manage.py makemigrations
./.venv/bin/python manage.py migrate
./.venv/bin/python -m pytest
```

Guard PostgreSQL-specific migration operations with `schema_editor.connection.vendor` so SQLite tests remain executable. Add forward migrations; do not rewrite released migrations.

## English source language and translations

English is canonical for source strings, identifiers, maintained documentation, and fixed URL paths. Keep user-facing strings in gettext/`gettext_lazy`, template translation tags, or JavaScript gettext. Portuguese and Spanish remain translated interfaces; language preferences do not change routes.

Each language has one mapping file, `locale/<Django locale>/LC_MESSAGES/django.po`, shared by server and JavaScript messages. Adding this file registers the language automatically after the normal build and restart; no settings change or per-language migration is needed. Use Django locale directory names such as `fr` or `zh_Hant`. English remains the source and fallback. The language name is derived from Babel.

After editing source messages, update and compile the catalogs:

```bash
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py makemessages -l pt_BR -l es --no-location --ignore=.venv --ignore=node_modules --ignore=static/vendor --ignore=fixtures --ignore=test-results --ignore=playwright-report
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py compilemessages
```

Review new and fuzzy messages rather than accepting guessed translations. Preserve historical migrations, original-value lookup tables, existing record slugs, stored enum codes, user content, and official names. Localized assertions and explicit language fixtures may contain Portuguese or Spanish. Route tests cover English URLs in all supported locales.

## Web assets

`npm run build` compiles `frontend/app.css` with Tailwind CSS v4 into `static/css/govtic.css` and copies locked HTMX, Cytoscape, Frappe Gantt, Floating UI, and IBM Plex Sans assets into `static/vendor/`. Use `npm run watch:css` while developing or `npm run build:css` for CSS alone. Use complete utility class names in templates, Python, and JavaScript; concatenated names cannot be reliably extracted. The Dockerfile builds assets in its Node stage and copies them into the final image. Do not use CDNs: CSP allows scripts only from the application origin.

### Design system

`frontend/tokens.css` defines color scales `--gov-{neutral,primary,success,warning,danger,info,violet}-{50…900}`, semantic aliases such as `--gov-ink`, `--gov-muted`, `--gov-bg`, `--gov-surface`, `--gov-border`, `--gov-hover`, and `--gov-selected`, and their `[data-theme=dark]` overrides. It also defines spacing `--gov-space-1…12`, typography `--gov-text-xs…3xl`/`--gov-font-*`/`--gov-leading-*`, elevation `--gov-elevation-1…4`, layers `--gov-z-*`, and motion `--gov-dur-*`/`--gov-ease-*`. Use tokens instead of raw values. `[data-density=compact]` controls control heights and table padding. Users choose light/dark/system theme and density in Preferences through `static/js/theme.js` and `window.govticTheme`.

`frontend/components.css` provides `.page-header`, sticky `.ui-table`, sortable headers, selected rows, numeric/action cells, bulk action bars, native `dialog.ui-dialog` and drawer variants, toasts, skeletons, chips, avatars, and metric deltas. `static/js/dialog.js` handles `[data-dialog-open]`/`[data-dialog-close]`; toast entry points are `window.govticToast` and the HTMX `HX-Trigger` event `govticToast`. Empty states use `templates/management/_empty_state.html`. Icons come from the 24-unit stroke sprite `static/img/icons.svg`.

Follow `task_list.html` and `project_list.html` for page headers, active filter chips, sticky tables, numeric cells, and empty states. Detail pages use `.detail-layout` with a summary rail at widths of at least 1200px. See [the UI redesign plan](ui-ux-redesign-plan.md).

## API and release checks

Authenticated API documentation is at `/api/v1/docs/`. Keep `spectacular --validate` in the review cycle to detect serializer, route, and schema drift.

`deploy/release_check.sh` runs the portable suite, all PostgreSQL-required and migration regressions, Ruff, migration drift, OpenAPI validation, asset builds, Python/npm dependency audits, Trivy scans of application/PostgreSQL/Nginx/Restic images, and operational preflight. Supply `GOVTIC_IMAGE`, `TRIVY_IMAGE` by digest, and `GOVTIC_ENV_FILE` for an isolated, initialized and migrated acceptance installation using the candidate image. Configure the PostgreSQL test variables separately with `POSTGRES_TEST_DB=test_govtic_release` against a disposable server. Download all Compose and Restic images first. Trivy runs in Podman against an exported image archive without mounting the host socket. The script neither publishes images nor creates commits. Security findings stop release and require correction or an explicit decision outside the script.

Operational regressions live in `tests/integration/test_production_readiness.py` and `tests/audit/test_production_postgres.py`. Run the latter only on disposable PostgreSQL: it creates a temporary role and tests allowed INSERT, denied UPDATE/DELETE/TRUNCATE/DDL, and audit-chain concurrency. Historical migration models remain uninstrumented; active audited models use transactions for normal and bulk writes.

OpenTelemetry is disabled by default in development (`OTEL_SDK_DISABLED=true`). Production requires enabled telemetry and valid HTTPS configuration. Test exporters against an isolated collector, including collector outages, payload privacy, and multiple Gunicorn worker initialization.
