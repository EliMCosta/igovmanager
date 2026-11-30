#!/bin/sh
set -eu

python manage.py production_check
exec gunicorn config.wsgi:application \
  --config config/gunicorn.py \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT:-90}" \
  --bind 0.0.0.0:8000 \
  --workers "${GUNICORN_WORKERS:-4}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-60}" \
  --max-requests "${GUNICORN_MAX_REQUESTS:-2000}" \
  --max-requests-jitter "${GUNICORN_MAX_REQUESTS_JITTER:-200}" \
  --worker-tmp-dir /dev/shm \
  --error-logfile -
