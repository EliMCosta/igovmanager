#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
: "${GOVTIC_IMAGE:?Set the candidate immutable image}"
: "${TRIVY_IMAGE:?Set an immutable Trivy image digest}"
: "${POSTGRES_TEST_DB:?Configure a disposable PostgreSQL server and POSTGRES_TEST_DB=test_govtic_release}"
case "$GOVTIC_IMAGE" in *@sha256:*) ;; *) exit 2;; esac
case "$TRIVY_IMAGE" in *@sha256:*) ;; *) exit 2;; esac
.venv/bin/django-admin compilemessages --ignore=.venv --verbosity=0
.venv/bin/python -m pytest --run-slow
.venv/bin/python -m pytest --run-slow --ds=tests.settings.postgres \
  -m "postgres or migration"
.venv/bin/ruff check .
.venv/bin/ruff format --check .
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py check
working_dir=$(mktemp -d)
trap 'rm -rf -- "$working_dir"' EXIT HUP INT TERM
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py spectacular --validate --file "$working_dir/openapi.yaml"
npm ci
npm run build
# Committed assets must match a fresh build of the frontend sources.
git diff --exit-code -- static/
npm run diagrams:check
.venv/bin/python -m tests.sast.run
.venv/bin/python -m tests.audit.run dependencies
.venv/bin/python -m tests.audit.run images
.venv/bin/python -m deploy.operations preflight
# Optional: the acceptance layers (see docs/development/acceptance.md): Playwright against a running
# acceptance stack (ACCEPTANCE_BASE_URL), browser journeys, and seeded suites on disposable PostgreSQL.
if [ "${RUN_ACCEPTANCE:-0}" = 1 ]; then
  .venv/bin/python -m tests.acceptance.run --browser chromium
  .venv/bin/python -m pytest tests/acceptance tests/integration tests/e2e_review --run-browser -m browser -n4
  .venv/bin/python -m pytest tests/acceptance tests/integration tests/e2e_review --ds=tests.settings.postgres \
    --run-browser -m 'browser and postgres' -n0
fi
