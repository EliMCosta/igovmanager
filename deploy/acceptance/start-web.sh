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
    echo "A inicialização de aceite falhou; consulte os logs do serviço init." >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 300 ]; then
    echo "A inicialização de aceite não terminou em 10 minutos; o serviço web não será iniciado." >&2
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
