# Backup and recovery

[Index](README.md) · [Documentation](../README.md)

Backups are off by default. Set `BACKUP_ENABLED=true` and `BACKUP_CONFIG_PATHS` in the environment file to enable recovery sets and drills (recommended for production); until then `backup` and `drill` refuse to run. Upgrades always capture their [rollback set](releases.md#upgrades-and-rollback).

iGovManager produces consistent, verified recovery sets on the host. Enterprise backup software (Commvault, Veeam, NetBackup, Bacula, or equivalent) protects them off-host. iGovManager owns application consistency and restoration. The backup platform owns transport, encryption, retention, immutability, verification, and credentials.

## Recovery sets

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/backup.sh
```

A `govtic-backup-v3` set contains:

- a PostgreSQL custom-format dump (uncompressed, so the backup platform can deduplicate it)
- private media (omitted when `MEDIA_S3_BUCKET` is set; see below)
- recovery configuration and secrets
- a JSON manifest with checksums, image, database version/size, migrations, and audit checkpoint

`BACKUP_CONFIG_PATHS` lists external recovery files/directories separated by colons. Include certificates, CAs, scheduler configuration, and overlay secret files. Symlinks are rejected.

Proxy, worker, and web stop during capture so the dump, media, and audit checkpoint agree. Previously active services resume afterward.

**Object-storage media.** With `MEDIA_S3_BUCKET` set, media lives in the bucket and the set omits `private-media.tar`; the manifest records `"media_storage": "s3"`. Protect the bucket on the object store itself with versioning, object lock/retention, and replication outside this host's failure domain. The database and bucket are then no longer captured at the same instant: after a restore, recover bucket versions to the set's `created_at` time. Restore refuses a set whose media storage differs from the target configuration.

The set is written to `BACKUP_DIR/.partial-*`, validated, and only then moved atomically into place:

| Path | Content | Local retention |
| --- | --- | --- |
| `BACKUP_DIR/sets/` | Routine sets | Newest two |
| `BACKUP_DIR/rollback/` | Pre-upgrade sets | Never pruned; remove only after accepting the release and retiring that recovery point in the backup platform |

A failed capture removes its partial directory, resumes services, and reports failure. `BACKUP_DIR` is mode 0700 and holds plaintext secrets; protect and monitor that filesystem.

## Enterprise backup requirements

Configure a file-system subclient/job on the host:

- **Content:** `BACKUP_DIR/sets` and `BACKUP_DIR/rollback`. Exclude `BACKUP_DIR/.partial-*`.
- **Pre-process script:** run as root by the backup agent, so a failed capture fails the backup job:

  ```bash
  systemctl --user -M govtic@ start igovmanager-operation@backup.service
  ```

  Replace `govtic` with the container-owning account. `start` blocks until the one-shot unit ends and exits non-zero on failure. Set the pre-process timeout to at least the unit's four hours.
- **Schedule:** daily. The 24-hour RPO alert (`govtic_backup_age_seconds`) fires when the job stops invoking the pre-process.
- **Encryption** in transit and at rest; sets contain configuration secrets.
- **Immutable/WORM storage** and a secondary copy outside the host's failure domain, so a compromised application host cannot delete recovery points.
- **Retention** of at least 14 daily, eight weekly, and 12 monthly copies. Keep rollback sets until explicitly retired.
- **Periodic data verification** jobs on the backup storage.
- **Credentials and key custody** held by the backup platform, never on the application host or in iGovManager configuration.

Without an enterprise backup platform, enable `igovmanager-backup.timer` (daily at 02:00, see [scheduling](observability.md#scheduling)) and copy `BACKUP_DIR/sets` and `BACKUP_DIR/rollback` off the host, encrypted, with retention as above. A set that stays only on the application host is not a backup.

## Restore

Restore replaces the confirmed project's database and media. First restore the chosen set directory with the backup platform (for example to `/var/restore/govtic/<set>`). Then recover its manifest image, configuration, and credentials. Configuration files are retained for manual recovery and never applied automatically to the host.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
# GOVTIC_IMAGE must exactly match the manifest image.
CONFIRM_RESTORE=govtic ./deploy/restore.sh /var/restore/govtic/SET
```

The operation proceeds in this order:

1. Validate the set checksums, dump format, paths, and space.
2. Stop services and stage media (skipped for object-storage sets).
3. Recreate the database, restore files, and reapply permissions.
4. Verify migrations and the audit checkpoint.
5. Publish static files and clear the cache.

Any failure after replacement begins leaves services stopped. Inspect `BACKUP_DIR/PROJECT-operations.json` and restore a validated copy; do not manually start an incomplete combination.

**Legacy Restic sets.** v3 sets created before this change live in the old Restic repository. Extract one with `restic restore SNAPSHOT_ID --target DIR`, then restore `DIR/backup` by path. Older `govtic-backup-v2` sets lack sufficient configuration/image/checkpoint metadata; preserve their original image/procedure. Never discard the only old recovery copy.

## Isolated restore drills

Create `/etc/govtic/drill.env` with:

- a distinct project ending in `-drill`
- `COMPOSE_FILE=compose.yml:compose.drill.yml`
- `HTTP_BIND=127.0.0.1` and an `HTTP_PORT` different from production's
- a `GOVTIC_SUBNET` (and matching `AUTH_TRUSTED_PROXY_CIDRS`) different from production's
- its own secrets; volumes are the project's own named volumes

Its internal network blocks restored jobs from reaching production LDAP/SMTP/GLPI. Set `GOVTIC_DRILL_ENV_FILE` in the primary environment and provide sufficient capacity, images, and certificates.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations drill              # newest local set
./.venv/bin/python -m deploy.operations drill /var/restore/govtic/SET
./.venv/bin/python -m deploy.operations verify-audit
```

The monthly timer drills the newest local set. At least quarterly, the backup team should restore a set from the backup platform into a scratch path and drill that path, which tests the whole chain.

Drills:

- require a set younger than 24 hours
- use destination database credentials
- verify recovery, permissions, health, and audit
- measure recovery time against four hours
- stop test services afterward; volumes remain for inspection

Also validate login/TOTP, authorization, private downloads, public pages, API, and representative jobs. Small synthetic datasets cannot establish production-volume RTO.

After adopting this procedure, run a backup, a backup-platform restore, and a drill of that path on staging before relying on it in production.
