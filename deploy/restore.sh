#!/bin/sh
set -eu

if [ "${CONFIRM_RESTORE:-}" != "govtic" ]; then
  printf '%s\n' 'Restauração cancelada. Defina CONFIRM_RESTORE=govtic para confirmar.' >&2
  exit 2
fi
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
  printf '%s\n' 'Uso: CONFIRM_RESTORE=govtic deploy/restore.sh CAMINHO.dump' >&2
  exit 2
fi

source_file=$1
database=${POSTGRES_DB:-govtic}
database_user=${POSTGRES_USER:-govtic}
if [ -f "$source_file.sha256" ]; then
  sha256sum --check "$source_file.sha256"
fi
restart_services() {
  podman-compose -f compose.yml start web worker
}

podman-compose -f compose.yml stop web worker
trap restart_services EXIT INT TERM
podman-compose -f compose.yml exec -T postgres \
  pg_restore --clean --if-exists --no-owner --exit-on-error \
  --dbname="$database" --username="$database_user" < "$source_file"
restart_services
trap - EXIT INT TERM
printf '%s\n' 'Restauração concluída.'
