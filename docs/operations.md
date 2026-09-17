# Operations

## Production preparation and startup

Copy `.env.example` into a protected environment file, restrict it to mode 0600, and replace example values. Configure distinct strong passwords, `DJANGO_SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEYS`, public hostname, and CSRF origin. Configure certificates at the chosen HTTPS entry point as described below. Do not version environment files, certificates, keys, backups, or real spreadsheets.

Use one Podman service account on the host and install the checkout at `/opt/govtic`, or adjust the supplied unit paths. The host requires Podman, podman-compose, and the project virtual environment (`uv sync --frozen`). The account must be able to read `/etc/govtic/production.env`.

Set `GOVTIC_IMAGE` and `RESTIC_IMAGE` to verified, downloaded `repository@sha256:...` references. `POSTGRES_USER`/`POSTGRES_PASSWORD` identify the database owner; distinct `POSTGRES_RUNTIME_USER`/`POSTGRES_RUNTIME_PASSWORD` are used exclusively by web/worker. Only the one-shot `maintenance` service receives owner credentials.

Set `COMPOSE_PROJECT_NAME` and `COMPOSE_FILE` in that file: use `COMPOSE_FILE=compose.yml` behind a corporate HTTPS proxy, or `COMPOSE_FILE=compose.yml:compose.tls.yml` for TLS in GovTIC Nginx. Preserve any additional integration overlays required by the installation. All operations use the same project and overlays. Do not load the file with shell `source`.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./.venv/bin/python -m deploy.operations init-repository
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

Bootstrap refuses an already migrated database. It migrates as the owner, provisions minimum runtime permissions, reconciles tasks, publishes static assets, and verifies deployment. Restarting web does not apply migrations; startup rejects pending migrations. For an existing installation, first create a recovery copy using the previous version/procedure, stop proxy/web/worker, run migrations and `deploy.provision_database` through maintenance, publish static files, and run preflight before resuming runtime services.

Health endpoints `/account/live/` (process), `/account/ready/` (database), and `/account/health/` (readiness alias) bypass session/LDAP queries and HTTPS redirection. Database failure returns 503 without details. Never cache these endpoints. Compose without local TLS requires a trusted upstream HTTPS terminator and restricted access to the proxy HTTP port.

## Production ingress and proxy trust

### Corporate HTTPS proxy with internal HTTP

Use the existing corporate proxy for certificates and route its upstream to `http://GOVTIC_SERVER_IP:8084`. Keep the separate GovTIC `proxy` service for static files, cache, and application route policies. Set these values in the protected production environment file, replacing the example hostname:

```dotenv
COMPOSE_FILE=compose.yml
HTTP_PORT=8084
DJANGO_ALLOWED_HOSTS=govtic.example.internal
DJANGO_CSRF_TRUSTED_ORIGINS=https://govtic.example.internal
DJANGO_SECURE_SSL_REDIRECT=true
```

This is an ingress configuration excerpt; the other required production settings still apply. Without `compose.tls.yml`, `TLS_CERT_PATH`, `TLS_KEY_PATH`, and `HTTPS_PORT` are unused by the base stack. `.env.example` selects HTTP port `80`, so replace that value when using the upstream port shown here.

Restrict the published HTTP port to the corporate proxy using host/network controls. The supplied mapping publishes without selecting a host interface; binding to a server-network IP alone does not restrict which sources can connect. Keep web and database ports unpublished. HTTP between servers carries unencrypted traffic and requires a controlled network.

At the corporate proxy, preserve the public `Host`, overwrite client-supplied `X-Forwarded-Proto` with the actual client protocol, and establish a trustworthy client-address header chain. Redirect client HTTP to HTTPS at that entry point. GovTIC Nginx preserves an incoming `X-Forwarded-Proto: https`, and Django uses it to recognize the original secure connection. Neither the Nginx protocol map nor Django's `SECURE_PROXY_SSL_HEADER` verifies the sender's address; restricting the HTTP ingress is essential. Secure session/CSRF cookies remain enabled with production debug disabled.

### Client IP and limits behind a corporate proxy

The supplied Nginx configuration has no `real_ip_header` / `set_real_ip_from` configuration. Request limits use `$binary_remote_addr`, and `X-Real-IP` sent to Django is overwritten with `$remote_addr`. Behind a corporate proxy, that is normally the proxy's address, so users can share both Nginx request limits and the application's source-based authentication-failure limit.

Before relying on per-client limits, configure Nginx's real-IP handling for the actual proxy topology: trust only the corporate proxy addresses as seen by Nginx, select the address header sanitized by that proxy, and account for any additional trusted hops. Do not trust arbitrary client-provided headers or all networks. This is a deployment-specific configuration requirement, not behavior already supplied by the repository.

Separately, set `AUTH_TRUSTED_PROXY_CIDRS` to the immediate Nginx peer addresses as seen by Django, using narrow IPv4 `/32`, IPv6 `/128`, or dedicated proxy-network ranges. The application's authentication throttle reads `X-Real-IP` only from a trusted peer. This setting neither configures Nginx real-IP handling nor validates `X-Forwarded-Proto`. Trusting the corporate proxy address alone is insufficient when Django's immediate peer is the GovTIC Nginx container.

### TLS in GovTIC Nginx

Use `COMPOSE_FILE=compose.yml:compose.tls.yml` when GovTIC Nginx owns TLS. Set `TLS_CERT_PATH` and `TLS_KEY_PATH` to certificate/key files readable by the container-owning account, and normally use `HTTP_PORT=80` and `HTTPS_PORT=443`. The overlay mounts those files read-only, adds host HTTPS port `443` → container `8443`, and retains HTTP port `80` → container `8080` for HTTPS redirection. The supplied redirect assumes the standard HTTPS port. Nginx forwards HTTP to `web:8000`; no application-server certificate is required.

### Ingress validation

From the intended user network, verify the certificate, HTTP-to-HTTPS redirect, login/MFA, a state-changing form submission, static assets, and health routes. Confirm that generated URLs retain the public HTTPS host and that requests do not enter a redirect loop. For corporate termination, also verify that unauthorized sources cannot reach the backend HTTP port and that two distinct client IPs remain distinct at Nginx and in the application's authentication source handling. These checks require the actual network/proxy deployment; local application checks do not establish them.

## English URL and API cutover

English paths replace Portuguese routes directly. There are no redirects or compatibility aliases. Update bookmarks, API clients, webhook registrations, health probes, monitoring, scripts, and reverse-proxy rules in the same maintenance window as the application image. The API remains versioned at `/api/v1/`.

| Previous path | Canonical path |
| --- | --- |
| `/gestao/`, `/management/` | `/manage/` (entry), `/manage/<group>/overview/` (group overview) |
| `/conta/entrar/`, `/conta/sair/` | `/account/login/`, `/account/logout/` |
| `/conta/vivo/`, `/conta/pronto/`, `/conta/saude/` | `/account/live/`, `/account/ready/`, `/account/health/` |
| `/servicos/`, `/processos/`, `/fornecedores/`, `/contratos/` | `/services/`, `/processes/`, `/suppliers/`, `/contracts/` |
| `/documentos-direcionadores/`, `/planejamento/`, `/governanca/<slug>/` | `/guiding-documents/`, `/planning/`, `/governance/<slug>/` |
| `/contratos-publicados.csv` | `/published-contracts.csv` |
| `/api/v1/conformidade/`, `/api/v1/compliance/` | `/api/v1/management/compliance/` |
| `/api/v1/integrations/connections/` | `/api/v1/settings/integrations/connections/` |

Nested resources and actions are also English: for example `projetos` → `projects`, `avaliacoes` → `assessments`, `novo/nova` → `create`, `editar` → `edit`, and `aprovar` → `approve`. Generated project resource paths use `calendar`, `cycles`, `objectives`, `key-results`, `contributions`, `charter`, `stakeholders`, `costs`, `risks`, and `changes`. Release workspaces use English resource keys. Check the candidate's authenticated OpenAPI schema for exact API paths and operation names; update full paths rather than just their prefixes.

The restricted area uses `/manage/`, which redirects authenticated GET/HEAD requests to Tasks at `/manage/tasks/`. The former `/manage/overview/` address returns 404. Global tasks, notifications, help, and unit selection live directly under `/manage/`. Module resources use `/manage/governance/`, `/manage/management/`, `/manage/portfolio/`, `/manage/operation/`, and `/manage/settings/`. For example, Compliance programs are at `/manage/management/compliance/programs/`, guiding documents at `/manage/governance/guiding-documents/`, and projects at `/manage/portfolio/projects/`. Existing `/management/...` URLs return 404, including old write endpoints; update callers together with the application and worker images. HTML paths retain trailing slashes, and file endpoints retain their extensions. Public, account, admin, and integration transport paths are unchanged by this hierarchy cutover.

The API follows the same five groups under `/api/v1/<group>/<resource>/`. Global tasks use `/api/v1/tasks/`, with queue policies at `/api/v1/tasks/pool-policies/`. Projects and catalog resources belong to `portfolio/`; risks, releases, service management, and Compliance belong to `management/`; publications and imports belong to `operation/`. Architecture resources use `governance/architecture/`, strategy resources use `management/strategy/`, and shared planning and assurance resources use `management/planning/`. Integration configuration uses `settings/integrations/`. API resource names and actions are otherwise retained, as are Django route names and JSON format suffixes. Previous collection paths are removed outright, including write endpoints. Update external API clients alongside the web and worker images. The authenticated `/api/v1/` index links to all registered collections, including namespaced integration configuration; schema and Swagger remain at `/api/v1/schema/` and `/api/v1/docs/`. Incoming GLPI webhooks retain `/api/v1/integrations/glpi/...`, and release transports retain `/integrations/releases/...`.

The findings list now uses `internal_page` and `external_page` pagination parameters. Update consumers that previously supplied `internos` or `externos`. Generated report and export filenames also use English labels; clients should use response headers instead of constructing download filenames.

Re-register GLPI subscription callback URLs through the existing integration configuration using the new English integration prefix. The separate `/integrations/releases/...` artifact and callback endpoints were already English.

Account/organization language preferences, Portuguese and Spanish translations, record UUIDs, stored enum codes, and existing user slugs are preserved. Historical audit entries, notifications, snapshots, and user-authored URLs are not rewritten; links recorded before cutover may still contain obsolete paths. New links use named English routes. Rebuild assets and compile catalogs before collecting static files. Verify authentication, scoped reads/writes, downloads, health probes, and callbacks before reopening traffic.

## Configuration

| Variable | Purpose |
| --- | --- |
| `DJANGO_SECRET_KEY` | Django signing key; required outside debug. |
| `CREDENTIAL_ENCRYPTION_KEYS` | Ordered application credential encryption keys; preserve recovery custody and follow the rotation implementation. |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hosts. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Comma-separated complete HTTPS origins. |
| `DJANGO_SECURE_SSL_REDIRECT` | Enable when trusted forwarding correctly identifies HTTPS. |
| `AUTH_TRUSTED_PROXY_CIDRS` | Immediate proxy peers trusted by Django to supply `X-Real-IP` for authentication throttling; does not validate `X-Forwarded-Proto` or configure Nginx. |
| `COMPOSE_FILE` | Base stack plus selected overlays; see production ingress above. |
| `HTTP_PORT`, `HTTPS_PORT` | Published host ports; HTTPS is used only with the TLS overlay. |
| `TLS_CERT_PATH`, `TLS_KEY_PATH` | Host certificate/key files mounted only by the TLS overlay. |
| `POSTGRES_*` | Database owner and distinct runtime connection credentials. |
| `LDAP_*` | Connection, search, groups, TLS, and role mappings. |
| `SMTP_*`, `DEFAULT_FROM_EMAIL` | Notification delivery. |
| `JOB_*` | Polling, lock expiration, and attempt limits. |
| `PUBLIC_CACHE_SECONDS` | Public response TTL. |
| `GUNICORN_WORKERS`, `GUNICORN_THREADS` | Web process concurrency. |
| `PRIVATE_MEDIA_ROOT` | Private evidence/report storage; never expose directly through the proxy. |

## LDAP and emergency administration

`LDAP_GROUP_ROLE_MAP` is JSON indexed by normalized full group DN. A string grants a global role; an object with `role` and `unit` limits it to an existing unit. A group can also map to a list of roles:

```json
{
  "cn=govtic-viewers,ou=groups,dc=example,dc=gov": "VIEWER",
  "cn=govtic-ict-architects,ou=groups,dc=example,dc=gov": {
    "role": "SERVICE_ARCHITECT",
    "unit": "TIC"
  }
}
```

Set a stable `LDAP_PROVIDER_ID` and immutable unique `LDAP_SUBJECT_ATTRIBUTE` (`entryUUID` for OpenLDAP or `objectGUID` for Active Directory). Unknown roles, duplicate DNs, and nonexistent units fail synchronization. Use LDAPS or StartTLS with `LDAP_TLS_VALIDATE=true`; StartTLS applies to service and user-password binds.

Set `LOCAL_ADMIN_USERNAME` and a password of at least 14 characters, then run:

```bash
./.venv/bin/python manage.py bootstrap_admin
```

Supply `LOCAL_ADMIN_PASSWORD` only to that command, including container execution. It authorizes one MFA enrollment. First login stays restricted until the QR/manual key is enrolled and the first TOTP code confirmed. Rerunning preserves an existing credential. To recover a lost authenticator, reset the password and explicitly authorize enrollment:

```bash
./.venv/bin/python manage.py bootstrap_admin --reset-mfa
```

Enrollment/reset audit events exclude secrets, URIs, and codes. Password reset invalidates sessions. Remove the obsolete `LOCAL_ADMIN_TOTP_SECRET` when upgrading old installations. Existing accounts without individual MFA fail closed until explicitly reset; possession of the old password alone cannot replace the second factor.

## Observability

Web, worker, and operations export traces, metrics, and logs through verified-TLS OTLP HTTP/protobuf. Set `OTEL_SDK_DISABLED=false`, `OTEL_EXPORTER_OTLP_ENDPOINT`, authentication headers through `OTEL_EXPORTER_OTLP_HEADERS`, and `OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=production`. Signal-specific endpoints are supported. For a custom CA, mount the PEM into web/worker/maintenance and set `OTEL_EXPORTER_OTLP_CERTIFICATE`; the host monitor also needs a readable CA path.

Defaults are parent-based 10% sampling and 60-second metric export. Exporters initialize after Gunicorn fork, with bounded queues and a three-second timeout. Collector outages do not block requests; full queues may drop messages. Suggested backend retention is 30 days; business audit remains in PostgreSQL without automatic deletion.

JSON logs contain source location, level, exception type, and request/trace/span/job/release IDs. Free-text messages, arguments, stack traces, and exception messages are omitted to protect documents and credentials. Traces remove full URLs, SQL, bodies, headers, and free-form events. Correlate IDs and source locations with the restricted queue/audit interface rather than expanding sensitive production logging.

Import `deploy/observability/dashboard.json` into Grafana with a Prometheus source receiving OTLP. `deploy/observability/alerts.yml` assumes Prometheus-normalized OTLP names; verify actual backend names and production scoping. Other backends need equivalent signals and thresholds. These files do not provision a local backend.

Assign operational owners and alert recipients, configure an HTTPS probe outside the GovTIC host, and verify alert delivery. The local monitor cannot detect loss of its own host. Alerts cover availability/missing telemetry, errors above 1%, p95 above 1s, worker inactivity over 900s (coordinate with `JOB_LOCK_TIMEOUT_SECONDS`), late/dead jobs, backups older than 24h, audit/repository/drill failures, free space below 15%, and certificates expiring within 14 days.

## Scheduling

Supplied systemd units are user units run by the container-owning account. Adjust `WorkingDirectory`, `ExecStart`, and `GOVTIC_ENV_FILE` when needed, and enable user-manager linger according to host policy.

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now govtic-backup.timer govtic-repository.timer \
  govtic-audit.timer govtic-drill.timer govtic-monitor.timer
systemctl --user list-timers 'govtic-*'
```

Schedules use the host timezone: daily backup at 02:00, Sunday repository integrity at 04:00, daily audit at 05:00, isolated restore on day 1 at 06:00, and monitoring every minute. Calendar timers are persistent. All maintenance shares `~/.local/state/govtic/maintenance.lock`; do not operate the same host through independent accounts. Overlaps fail explicitly and must be rescheduled. Monitor exit codes and `journalctl --user -u 'govtic-operation@*'`.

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

## Isolated drills, upgrades, and rollback

Create `/etc/govtic/drill.env` with a distinct project ending in `-drill`, ports bound only to `127.0.0.1`, exclusive named volumes, and `COMPOSE_FILE=compose.yml:compose.tls.yml:compose.drill.yml`. Its internal network blocks restored jobs from reaching production LDAP/SMTP/GLPI. Set `GOVTIC_DRILL_ENV_FILE` in the primary environment and provide sufficient capacity, images, and certificates.

```bash
./.venv/bin/python -m deploy.operations drill
./.venv/bin/python -m deploy.operations verify-audit
./deploy/upgrade.sh REGISTRY/govtic@sha256:CANDIDATE_DIGEST
CONFIRM_RESTORE=govtic ./deploy/rollback.sh
```

Drills require a backup younger than 24 hours, use destination database credentials, verify recovery/permissions/health/audit, measure against four hours, and stop test services afterward. Volumes remain for inspection. Also validate login/TOTP, authorization, private downloads, public pages, API, and representative jobs. Small synthetic datasets cannot establish production-volume RTO.

Upgrade validates the candidate, captures a remote backup with writers stopped, records previous/candidate images and snapshot, migrates once, recreates containers, and checks image IDs before reopening the proxy. Failures remain in maintenance. Rollback restores both the previous image and snapshot with explicit confirmation; it does not reverse migrations. The selected image is persisted to the environment file. Avoid stale shell `GOVTIC_IMAGE` overrides. Preserve the local `localhost/govtic-rollback-PROJECT:previous` tag and recoverable registry digest; do not prune images still required by retained backups.

For PostgreSQL major upgrades, create another project and empty volume, then use `restore ID --allow-major-upgrade`; downgrade is refused. Revalidate extensions, permissions, data, and performance before switching traffic. Never attach the new major image to the old physical volume.

## Credential rotation and production release

Rotate runtime passwords in maintenance: update protected configuration, run `python -m deploy.provision_database` through maintenance, recreate web/worker, and run preflight. Existing owner passwords must be changed in PostgreSQL as well as configuration; updating `POSTGRES_PASSWORD` alone does not alter an initialized cluster. Update recovery custody and create a fresh backup after rotation. Rotate OTLP/RustFS tokens through their providers, validate connectivity, and then revoke old tokens. Changing `DJANGO_SECRET_KEY` invalidates sessions and requires login/TOTP again. Do not expose credentials in logged commands.

Before release, run `deploy/release_check.sh`, PostgreSQL tests, and a representative-volume restore drill. Verify HTTPS/hosts/CSRF, least privilege, recoverable snapshots, timers, backend telemetry, an external probe, and delivered alerts. Record RPO/RTO and upgrade/rollback evidence. Local test success alone does not approve production: real endpoints, certificates, alert recipients, and data require operator validation.
