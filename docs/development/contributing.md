# Contributing

[Index](README.md) · [Documentation](../README.md)

## Source layout and conventions

| Area | Responsibility |
| --- | --- |
| `config/` | Settings, URL registration, WSGI/ASGI, Gunicorn hooks. |
| `core/` | Authentication, roles/capabilities, units, audit, notifications, queue. |
| `governance/`, `compliance/`, `work/`, `integrations/` | Domain models/services and their HTTP interfaces. |
| `templates/`, `frontend/`, `static/`, `locale/` | Templates, source styles/bundling, browser assets, translation catalogs. |
| `deploy/`, `nginx/`, root Compose files | Container startup, maintenance/recovery, ingress. |
| `tests/` | Portable, PostgreSQL, browser, security, and performance suites with shared support. |

Inspect staged and unstaged diffs before editing. Keep unrelated changes and generated assets intact. Use domain services for mutations so UI, API, jobs, and administrative paths share authorization, transaction, audit, and transition rules. Forms/serializers perform input validation; they do not replace service-level scope and segregation checks. A model save does not automatically call every validation method.

Use named URL reversal for internal links. Declare HTML routes with `nav_path(...)` ([navigation](../../core/navigation.py)), which records the route's menu item, breadcrumb and labels next to the URL; `list_destination=True` marks a list page that needs a menu, tab or contextual entry. Route changes also require review of API registration/discovery, navigation/module availability, persisted notification/task links, and translations. A new list page declares its read rule in `READ_RULES` ([navigation](../../core/navigation.py)) and uses `navigation_read_required`, so the menu, tabs, page, and overview cards agree. A queryset that picks the target of a write (form choices, pickers) passes action candidates (`action_capability_candidates(capability, action)`), never a read scope: read reaches subordinate units, writes do not. Keep fixed URLs and maintained source strings in English. Add user-facing strings through gettext and follow [frontend/localization](frontend.md).

Keep production independent of `tests`; reusable test setup belongs in `tests/support/`. Prefer focused regression coverage for changed behavior and PostgreSQL checks for database guarantees. When changing an asynchronous handler, consider retries, idempotency, stale leases, and partial external success.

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

Run the focused [tests](testing.md) relevant to the change. `uv lock --check --offline` requires cached dependency metadata; retry without `--offline` if unavailable, without updating the lockfile. Build assets in an isolated checkout if they would overwrite unrelated staged output.

Production validation needs a complete protected production-like environment, including encryption keys, HTTPS hosts/origins, database settings, and enabled telemetry. Use `production_check --offline` for configuration-only verification, then the [release checks](../operations/releases.md) for live guarantees. A development `check --deploy` warning list is not evidence that production is configured correctly.


## Migrations

After changing models:

```bash
uv run --env-file .env --frozen python manage.py makemigrations
uv run --env-file .env --frozen python manage.py migrate
./.venv/bin/python -m pytest
```

Guard PostgreSQL-specific migration operations with `schema_editor.connection.vendor` so SQLite tests remain executable. Add forward migrations; do not rewrite released migrations.

Test upgrades from relevant historical states as well as empty-database initialization. Preserve audit/immutability triggers and protected identifiers. Use the migration owner in production; runtime roles intentionally lack DDL privileges. Document compatibility changes and recovery requirements without assuming migrations can be reversed safely.

## Review and documentation

Describe the behavior changed, its reason, and the checks actually run. Separate portable tests, PostgreSQL, browser, external integration, and production verification. Update affected [documentation subjects](../README.md#keeping-documentation-accurate), preserve ADR/story history, and check links/diagrams after moving pages. Staging, committing, publishing, and deployment remain distinct operations.
