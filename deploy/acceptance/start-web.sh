#!/bin/sh
set -eu

completion_marker=/app/staticfiles/.acceptance-initialized
failure_marker=/app/staticfiles/.acceptance-failed
attempt=0

# podman-compose may create dependents before it observes a completed one-shot
# service. Give init time to clear a marker left by an earlier successful run.
sleep 2
while [ ! -f "$completion_marker" ]; do
  if [ -f "$failure_marker" ]; then
    echo "Acceptance initialization failed; inspect the init service logs." >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 300 ]; then
    echo "Acceptance initialization did not finish within 10 minutes; the web service will not start." >&2
    exit 1
  fi
  sleep 2
done

exec gunicorn config.wsgi:application \
  --bind 0.0.0.0:8000 \
  --workers "${GUNICORN_WORKERS:-2}" \
  --threads "${GUNICORN_THREADS:-2}" \
  --timeout "${GUNICORN_TIMEOUT:-120}" \
  --access-logfile - \
  --error-logfile -
