#!/bin/sh
set -eu

backup_dir=${BACKUP_DIR:-./backups}
database=${POSTGRES_DB:-govtic}
database_user=${POSTGRES_USER:-govtic}
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$backup_dir/govtic-$timestamp.tar.gz"

mkdir -p "$backup_dir"
umask 077
working_dir=$(mktemp -d "$backup_dir/.govtic-backup.XXXXXX")
restart_services() {
  podman-compose -f compose.yml start web worker >/dev/null
}
cleanup() {
  rm -rf -- "$working_dir"
}
trap 'restart_services; cleanup' EXIT INT TERM

podman-compose -f compose.yml stop web worker >/dev/null
podman-compose -f compose.yml exec -T postgres \
  pg_dump --format=custom --compress=9 --no-owner --dbname="$database" --username="$database_user" \
  > "$working_dir/database.dump"
podman-compose -f compose.yml run --rm --no-deps --entrypoint tar web \
  -C /app/private-media -cf - . > "$working_dir/private-media.tar"
(
  cd "$working_dir"
  sha256sum database.dump private-media.tar > SHA256SUMS
)
{
  printf 'created_at=%s\n' "$timestamp"
  printf 'database=%s\n' "$database"
  printf '%s\n' 'format=govtic-backup-v2'
} > "$working_dir/MANIFEST"
tar -czf "$working_dir/archive.tar.gz" -C "$working_dir" \
  database.dump private-media.tar SHA256SUMS MANIFEST
mv "$working_dir/archive.tar.gz" "$target"
(
  cd "$backup_dir"
  sha256sum "$(basename "$target")" > "$(basename "$target").sha256"
)
restart_services
cleanup
trap - EXIT INT TERM
printf 'Backup criado: %s\n' "$target"
