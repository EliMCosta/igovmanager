# Backup and recovery

[Index](README.md) · [Documentation](../README.md)

## Backup

Use a dedicated RustFS bucket outside the host, with HTTPS and repository-scoped credentials. Configure `RESTIC_REPOSITORY=s3:https://rustfs.example.gov.br/bucket`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `RESTIC_PASSWORD_FILE`. Keep the password file at mode 0600 with independent recovery custody; it is excluded from configuration backups. `RESTIC_CACERT` supports custom CAs without disabling verification. Restic runs in a temporary digest-pinned container using host networking.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/backup.sh
./.venv/bin/python -m deploy.operations check-repository
```

The `govtic-backup-v3` set contains a PostgreSQL dump, private media, recovery configuration/secrets, and a JSON manifest with checksums, image, database version/size, migrations, and audit checkpoint. `BACKUP_CONFIG_PATHS` lists external recovery files/directories separated by colons. Symlinks are rejected. Include certificates, CAs, scheduler configuration, and overlay secret files.

Proxy, worker, and web stop for consistent capture; previously active services resume afterward. Success requires the remote snapshot to reach RustFS. Failed upload preserves restricted local files under `BACKUP_DIR`; remove them only after securing a valid remote copy. Protect and monitor the local filesystem.

Retention is 14 daily, eight weekly, and 12 monthly snapshots. Upgrade snapshots tagged `govtic-rollback` are preserved independently; remove the tag only after accepting the release and explicitly retiring that recovery point. Weekly checking reads repository data and prunes. Checksums detect corruption, while Restic authenticates and encrypts remote data. Do not reuse bucket credentials in the application. Infrastructure owns RustFS, IAM, storage redundancy, and key custody.


## Restore

Restore replaces the confirmed project's database and media. Select an explicit snapshot ID, and recover its manifest image, configuration, and credentials first. Configuration files are retained for manual recovery and never applied automatically to the host.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
# GOVTIC_IMAGE must exactly match the manifest image.
CONFIRM_RESTORE=govtic ./deploy/restore.sh SNAPSHOT_ID
```

The operation downloads and validates the set, checks dump format, paths, and space, stops services, and stages media. It then recreates the database, restores files, reapplies permissions, verifies migrations and audit checkpoint, publishes static files, and clears cache. Any failure after replacement begins leaves services stopped. Inspect `BACKUP_DIR/PROJECT-operations.json` and restore a validated copy; do not manually start an incomplete combination.

Older `govtic-backup-v2` sets lack sufficient configuration/image/checkpoint metadata. Preserve their original image/procedure and create a v3 snapshot before adopting automated upgrades. Never discard the only old recovery copy.

## Isolated restore drills

Create `/etc/govtic/drill.env` with a distinct project ending in `-drill`, ports bound only to `127.0.0.1`, exclusive named volumes, and `COMPOSE_FILE=compose.yml:compose.tls.yml:compose.drill.yml`. Its internal network blocks restored jobs from reaching production LDAP/SMTP/GLPI. Set `GOVTIC_DRILL_ENV_FILE` in the primary environment and provide sufficient capacity, images, and certificates.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations drill
./.venv/bin/python -m deploy.operations verify-audit
```

Drills require a backup younger than 24 hours, use destination database credentials, verify recovery/permissions/health/audit, measure against four hours, and stop test services afterward. Volumes remain for inspection. Also validate login/TOTP, authorization, private downloads, public pages, API, and representative jobs. Small synthetic datasets cannot establish production-volume RTO.
