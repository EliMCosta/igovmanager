#!/bin/sh
set -eu

completion_marker=/app/staticfiles/.acceptance-initialized
failure_marker=/app/staticfiles/.acceptance-failed
attempt=0

sleep 2
while [ ! -f "$completion_marker" ]; do
  if [ -f "$failure_marker" ]; then
    echo "Acceptance initialization failed; inspect the init service logs." >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 300 ]; then
    echo "Acceptance initialization did not finish within 10 minutes; the worker will not start." >&2
    exit 1
  fi
  sleep 2
done

exec python manage.py runworker
