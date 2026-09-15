#!/bin/sh
set -eu
[ "${GOVTIC_PERFORMANCE:-}" = disposable ] && [ "${POSTGRES_DB:-}" = govtic_performance ]
python -m tests.performance.seed --check-empty
python manage.py migrate --noinput
python -m tests.performance.seed
python manage.py collectreleaseassets
