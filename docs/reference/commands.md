# Administrative commands

[Reference index](README.md) · [Local setup](../development/setup.md) · [Operations](../operations/README.md)

## Execution context

For local application commands, use `uv run --env-file .env --frozen python manage.py COMMAND`. Direct `./.venv/bin/python` execution requires settings in the process environment. Use `manage.py help COMMAND` for Django options. Production host commands load `GOVTIC_ENV_FILE` through `deploy.operations`; it must identify a mode-0600 file.

Do not run administrative work against an unintended project. The production runtime role cannot migrate schemas; host operations select the owner-enabled maintenance container where required. Test-only provisioning commands are registered by test settings and excluded from production images.

| Command | Purpose and important behavior |
| --- | --- |
| `migrate` | Apply migrations to the selected database; production deployment performs this explicitly as owner. |
| `check` / `check --deploy` | Django system/deployment configuration checks; not complete production validation. |
| `makemigrations --check --dry-run` | Detect missing model migrations without writing migrations. |
| `bootstrap_admin [--reset-mfa]` | Set the emergency administrator password and authorize initial or explicit replacement enrollment. |
| `authorize_mfa_enrollment USERNAME` | Authorize initial TOTP enrollment for an existing active local user. The authorization lasts 24 hours. |
| `runworker [--once]` | Run durable scheduling/processing; `--once` processes at most one job and still runs scheduling. |
| `verify_audit [--expected-id ID --expected-hash HASH]` | Verify the audit chain, optionally against a recovery checkpoint. |
| `rotate_credential_keys` | Re-encrypt stored credentials and pending enrollment sessions with the first key; resumable bounded transactions. |
| `production_check [--offline]` | Fail closed on production settings; offline omits live database/volume checks, not configuration requirements. |
| `collectstatic --noinput` | Populate static output after assets/translations are built. |
| `collectreleaseassets` | Build static files in fresh staging, publish the manifest last, and retain historical hashed assets for rollback. |
| `spectacular --validate --file PATH` | Generate and validate OpenAPI outside tracked docs. |
| `makemessages` / `compilemessages` | Maintain localized catalogs; see [frontend](../development/frontend.md). |

Sources: [core commands](../../core/management/commands), [deployment operations](../../deploy/operations.py), [database provisioning](../../deploy/provision_database.py).

## Emergency administrator

Set `LOCAL_ADMIN_USERNAME` (default `admin`) and a password of at least 14 characters only for the command. Local [setup](../development/setup.md#initialize-the-application-and-administrator) shows a hidden prompt. For an initialized production stack behind corporate HTTPS, use the same project and overlays as deployment:

```bash
read -rsp 'Emergency administrator password: ' LOCAL_ADMIN_PASSWORD
export LOCAL_ADMIN_PASSWORD
podman compose --env-file /etc/govtic/production.env -f compose.yml exec \
  -e LOCAL_ADMIN_PASSWORD web python manage.py bootstrap_admin
unset LOCAL_ADMIN_PASSWORD
```

With Docker, use `docker compose`. To select a nondefault username, also pass `-e LOCAL_ADMIN_USERNAME=NAME`. For local Nginx TLS, add `-f compose.tls.yml` before `exec`; include other deployed overlays in their original order. Direct Compose commands need explicit files: `--env-file` alone does not select `COMPOSE_FILE` early enough with the installed provider. `deploy.operations` resolves this itself.

First login requires enrollment and confirmation of a TOTP code. Rerunning bootstrap preserves an existing MFA credential unless `--reset-mfa` is explicitly supplied. If the authenticator is lost, set a replacement password and add `--reset-mfa`; the next login enrolls again. Password changes invalidate sessions. Do not persist `LOCAL_ADMIN_PASSWORD` in permanent configuration; `LOCAL_ADMIN_TOTP_SECRET` is obsolete and ignored by current enrollment.

## MFA rollout for local administrators

Run `python manage.py authorize_mfa_enrollment USERNAME` in the deployed web container for each eligible user. Ask each user to sign out, sign in and confirm their authenticator within 24 hours. Their existing personal MCP keys stop working as soon as enrollment is authorized, and completing enrollment revokes them. They can issue replacement keys after signing in with MFA.

After the affected local administrators enroll, set `DJANGO_MFA_REQUIRED_FOR_LOCAL_ADMINS=true` in the deployment environment. Enabling it also suspends personal MCP keys of covered administrators who have not enrolled. `production_check` warns while it is `false`. Authorize enrollment before assigning one of the covered capabilities to another local user. Reissue an expired authorization with the same management command.

## Credential key rotation

Provision a new Fernet key under the same protected custody as existing keys. In a coordinated maintenance window:

1. Prepend the new key to `CREDENTIAL_ENCRYPTION_KEYS`, retaining all currently needed old keys; update every process using encrypted fields.
2. Recreate affected containers so they use the same ordered ring. Run `rotate_credential_keys` in the selected application environment.
3. Verify MFA/integration operations and interrupted-rotation recovery. Retain old keys until all ciphertext has been migrated and the recovery requirements of retained backups are satisfied.
4. Remove retired keys from active configuration only after validation, recreate processes, and take a new verified backup. Keep historical recovery keys in restricted independent custody.

The command authenticates existing envelopes and safely resumes after interruption. It does not change `DJANGO_SECRET_KEY` or provider passwords. See [rotation implementation](../../core/management/commands/rotate_credential_keys.py) and [security](../architecture/security.md).

## Host operations

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations --help
```

| Action | Preconditions and effect |
| --- | --- |
| `bootstrap` | First installation only; reject an already migrated database. Wrapper: `deploy/bootstrap.sh`. |
| `preflight` | Check the selected running deployment; this also invokes live runtime checks. |
| `backup` | Stop writers, capture and publish a verified set under `BACKUP_DIR/sets`, resume previously active services. Enterprise backup pre-process. Wrapper: `deploy/backup.sh`. |
| `verify-audit` | Verify the selected application's audit chain. |
| `restore SET_PATH` | Replace database/media from a set directory; requires matching `CONFIRM_RESTORE`, manifest image, and media storage type. Object-storage sets restore only the database. Wrapper: `deploy/restore.sh`. |
| `drill [SET_PATH]` | Restore the given (default newest local) set into a separately configured isolated project. |
| `upgrade IMAGE@sha256:DIGEST` | Back up, migrate once, recreate, verify, and persist the selected image. Wrapper: `deploy/upgrade.sh`. |
| `rollback` | Restore previous image and pre-upgrade set from operation state; requires `CONFIRM_RESTORE`. Wrapper: `deploy/rollback.sh`. |

`--env-file PATH` overrides the host CLI's default file. `--allow-major-upgrade` is for the documented PostgreSQL logical restore into a new project; it does not authorize attaching an old volume to a new major image. These are side-effectful operations, not dry-run commands. Follow [recovery](../operations/backup-recovery.md) and [releases](../operations/releases.md) before running them.
