#!/bin/sh
set -eu

if [ "${CONFIRM_RESTORE:-}" != "govtic" ]; then
  printf '%s\n' 'Restauração cancelada. Defina CONFIRM_RESTORE=govtic para confirmar.' >&2
  exit 2
fi
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
  printf '%s\n' 'Uso: CONFIRM_RESTORE=govtic deploy/restore.sh CAMINHO.tar.gz' >&2
  exit 2
fi

source_file=$1
database=${POSTGRES_DB:-govtic}
database_user=${POSTGRES_USER:-govtic}
if [ ! -f "$source_file.sha256" ]; then
  printf '%s\n' 'Checksum externo ausente; restauração interrompida.' >&2
  exit 2
fi
source_dir=$(dirname "$source_file")
source_name=$(basename "$source_file")
(
  cd "$source_dir"
  sha256sum --check "$source_name.sha256"
)
working_dir=$(mktemp -d)
cleanup() {
  rm -rf -- "$working_dir"
}
trap cleanup EXIT INT TERM
tar -xzf "$source_file" -C "$working_dir" database.dump private-media.tar SHA256SUMS MANIFEST
if ! grep -qx 'format=govtic-backup-v2' "$working_dir/MANIFEST"; then
  printf '%s\n' 'Formato do conjunto de backup inválido.' >&2
  exit 2
fi
(
  cd "$working_dir"
  sha256sum --check SHA256SUMS
)
restart_services() {
  podman-compose -f compose.yml start web worker
}

podman-compose -f compose.yml stop web worker
trap 'restart_services; cleanup' EXIT INT TERM
podman-compose -f compose.yml exec -T postgres \
  pg_restore --clean --if-exists --no-owner --exit-on-error --single-transaction \
  --dbname="$database" --username="$database_user" < "$working_dir/database.dump"
podman-compose -f compose.yml run --rm --no-deps --entrypoint sh web -c \
  'find /app/private-media -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +; tar -xf - -C /app/private-media' \
  < "$working_dir/private-media.tar"
restart_services
cleanup
trap - EXIT INT TERM
printf '%s\n' 'Restauração concluída.'
