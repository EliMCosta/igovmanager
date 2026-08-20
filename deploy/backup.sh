#!/bin/sh
set -eu

backup_dir=${BACKUP_DIR:-./backups}
database=${POSTGRES_DB:-govtic}
database_user=${POSTGRES_USER:-govtic}
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$backup_dir/govtic-$timestamp.dump"

mkdir -p "$backup_dir"
umask 077
podman-compose -f compose.yml exec -T postgres \
  pg_dump --format=custom --compress=9 --no-owner --dbname="$database" --username="$database_user" \
  > "$target"
sha256sum "$target" > "$target.sha256"
printf 'Backup criado: %s\n' "$target"
