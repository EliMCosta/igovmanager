#!/bin/sh
set -eu

completion_marker=/app/staticfiles/.acceptance-initialized
failure_marker=/app/staticfiles/.acceptance-failed
initializing_marker=/app/staticfiles/.acceptance-initializing

rm -f -- "$completion_marker" "$failure_marker"
printf '%s\n' "acceptance-initializing" > "$initializing_marker"

mark_failed() {
  status=$?
  if [ "$status" -ne 0 ]; then
    printf '%s\n' "acceptance-initialization-failed" > "$failure_marker"
  fi
  rm -f -- "$initializing_marker"
  exit "$status"
}
trap mark_failed EXIT

if [ "${ACCEPTANCE_MODE:-}" != "true" ]; then
  echo "ACCEPTANCE_MODE deve ser exatamente true para executar a inicialização de aceite." >&2
  exit 1
fi

case "${LOAD_SYNTHETIC_DATA:-true}" in
  true|false) ;;
  *)
    echo "LOAD_SYNTHETIC_DATA deve ser exatamente true ou false." >&2
    exit 1
    ;;
esac

if [ "${LOAD_SYNTHETIC_DATA:-true}" = "true" ]; then
  if [ -z "${ACCEPTANCE_SCF_SOURCE:-}" ]; then
    echo "SCF_CSV_PATH é obrigatório quando LOAD_SYNTHETIC_DATA=true; informe um caminho absoluto para o CSV SCF 2026.2." >&2
    exit 1
  fi
  case "$ACCEPTANCE_SCF_SOURCE" in
    /*) ;;
    *)
      echo "SCF_CSV_PATH deve ser um caminho absoluto no host: $ACCEPTANCE_SCF_SOURCE." >&2
      exit 1
      ;;
  esac
  if [ ! -f "${SCF_CSV_PATH:-}" ]; then
    echo "SCF_CSV_PATH não foi montado como arquivo regular: ${SCF_CSV_PATH:-<vazio>}." >&2
    exit 1
  fi
fi

python manage.py migrate --noinput
python manage.py bootstrap_acceptance

if [ "${LOAD_SYNTHETIC_DATA:-true}" = "true" ]; then
  python manage.py load_synthetic_data --scf-path "$SCF_CSV_PATH"
fi

python manage.py collectstatic --noinput
printf '%s\n' "acceptance-initialized" > "$completion_marker.tmp"
mv -f -- "$completion_marker.tmp" "$completion_marker"
rm -f -- "$initializing_marker"
trap - EXIT
