# Configuration reference

[Reference index](README.md) · [Local setup](../development/setup.md) · [Production deployment](../operations/deployment.md)

## Loading and precedence

The application reads process environment in [settings](../../config/settings.py); `manage.py` does not read `.env`. Local examples explicitly use `uv run --env-file .env --frozen`. Host [operations](../../deploy/operations.py) read `GOVTIC_ENV_FILE` (or `--env-file`), require mode `0600`, and let existing process variables override file values. Clear stale exported image/database settings before changing environments. Never shell-source dotenv files; loaders may also interpret dotenv substitutions.

Compose interpolates its configuration and passes only declared environment entries to containers. A variable supported by Python is not automatically forwarded from a host file. Defaults below are application defaults unless a Compose difference is stated. The example file contains placeholders and overrides; it is not a source of production secrets or a runnable local setup.

`env_bool` treats `1`, `true`, `yes`, and `on` case-insensitively as true. Numeric settings are parsed on startup. Missing and explicitly empty values can differ; omit optional numeric values rather than setting them to an empty string. Required credential keys and positive import/upload bounds are validated on startup.

## Application and database

These values are consumed by web, worker, and application management commands.

| Variable | Default / requirement | Purpose |
| --- | --- | --- |
| `DJANGO_DEBUG` | `false`; production Compose fixes false | Local debug, static backend, cookie/HSTS defaults, and production-check mode. Never enable in production. |
| `DJANGO_SECRET_KEY` | Required, non-placeholder | **Secret:** Django signing and session integrity; separate from encryption keys. |
| `CREDENTIAL_ENCRYPTION_KEYS` | Required unless file alternative supplied | **Secret:** comma-separated Fernet keys, newest first. Production Compose requires inline value. |
| `CREDENTIAL_ENCRYPTION_KEYS_FILE` | Unset; mutually exclusive with inline | Read keys from a readable file; custom container configuration must mount/forward it. |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,testserver`; Compose omits testserver | Comma-separated hosts; production requires explicit real hosts. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Empty | Complete trusted origins; production checks require HTTPS origins. |
| `DJANGO_SECURE_SSL_REDIRECT` | `not DEBUG`; Compose fallback `false` | Require HTTPS after correct trusted forwarding. Example production file sets true. |
| `AUTH_TRUSTED_PROXY_CIDRS` | Empty; required by production Compose | Immediate peers trusted for authentication-throttle `X-Real-IP`: the iGovManager Nginx container, so set it to `GOVTIC_SUBNET`. Not Nginx/proto trust configuration. |
| `TZ` | `UTC` | Django timezone; set the organization's zone. Host systemd schedules use the host timezone. |
| `PRIVATE_MEDIA_ROOT` | Repository `private-media`; Compose fixes `/app/private-media` | Private evidence/report files; must be writable and backed up. Unused when `MEDIA_S3_BUCKET` is set. |
| `MEDIA_S3_BUCKET` | Empty (filesystem storage) | Non-empty switches private media to S3-compatible object storage; backups then exclude media. |
| `MEDIA_S3_ENDPOINT_URL` | Empty (AWS) | S3 endpoint for RustFS/MinIO-style stores, e.g. `https://rustfs.example.gov.br`. With S3 enabled, a custom endpoint must use HTTPS when `DJANGO_DEBUG=false`; HTTP is allowed for local development/acceptance with debug enabled. Path-style addressing is used. |
| `MEDIA_S3_REGION` | `us-east-1` | Bucket region. |
| `MEDIA_S3_ACCESS_KEY_ID` | Empty | **Secret:** access key limited to the media bucket. |
| `MEDIA_S3_SECRET_ACCESS_KEY` | Empty | **Secret:** matching secret key. |
| `MEDIA_S3_CA_BUNDLE` | Empty (system CAs) | PEM CA file for a private endpoint; startup rejects an unreadable path. The S3 CA overlay (`compose.s3-ca.yml`) mounts the configured absolute host path. |
| `LOG_LEVEL` | `INFO` | Root structured-log level; not forwarded by stock production Compose. |
| `POSTGRES_DB` | `govtic` | Application database and bootstrap database name. |
| `POSTGRES_HOST` | `127.0.0.1`; Compose fixes `postgres` | Database host as seen by the process. |
| `POSTGRES_PORT` | `5432` | Port; local host mapping can differ. Not forwarded by stock production Compose. |
| `POSTGRES_USER` | `govtic` | Direct application user; Compose owner for PostgreSQL/maintenance, runtime user for web/worker. |
| `POSTGRES_PASSWORD` | Required except debug fallback `govtic` | **Secret:** direct database password; production Compose owner password. Generate a strong local value too. |
| `POSTGRES_RUNTIME_USER` | Compose `govtic_app` | Restricted role provisioned for production web/worker; not a Django setting itself. |
| `POSTGRES_RUNTIME_PASSWORD` | Required by production Compose/provisioning | **Secret:** distinct restricted-role password, passed to web/worker as `POSTGRES_PASSWORD`. |
| `POSTGRES_SSLMODE` | Empty (required for remote hosts in production) | PostgreSQL TLS mode (`require`, `verify-ca`, or `verify-full` for remote hosts; ignored for local sockets/hosts). |
| `POSTGRES_SSLROOTCERT` | Empty (system CAs) | Path to a PEM CA certificate bundle used when verifying a remote PostgreSQL server certificate. |
| `DB_CONN_MAX_AGE` | `60` seconds | Persistent database connection lifetime; direct/custom-container setting. |
| `DB_CONNECT_TIMEOUT` | `5` seconds | PostgreSQL connect timeout; direct/custom-container setting. |
| `PGOPTIONS` | `-c jit=off` | PostgreSQL session options for Django connections. Set `-c jit=on` to enable compilation for analytical workloads. |
| `DJANGO_TEST_SQLITE` | `false` | Explicit local demonstration database `.test.sqlite3`; never production. |
| `DJANGO_SETTINGS_MODULE` | `config.settings` from manage.py | Alternate settings entry point; pytest defaults to `tests.settings.sqlite`. |
| `DJANGO_MFA_REQUIRED_FOR_LOCAL_ADMINS` | `false` until rollout | Enforce TOTP for local accounts that manage users, access roles, or integrations. Enroll the affected accounts before enabling. Enrolled local users and the emergency administrator already require MFA. See [enrollment](commands.md#mfa-rollout-for-local-administrators). |

Production checks require PostgreSQL 15+, nonadministrative runtime privileges, applied migrations, writable storage, strong secrets, secure hosts/origins, an HTTPS `GOVTIC_PUBLIC_URL`, a non-loopback SMTP relay, and valid telemetry. See [production_check](../../core/management/commands/production_check.py). Changing a PostgreSQL environment password does not update an already initialized role.

Before an administrator saves a module selection, the application enables GRC (Governance, Risks and Compliance, and Audit), Suppliers, and Contracts. The shared Tasks inbox is available for GRC and contract follow-up. Administrators can change availability under **Settings → Modules**. Saved selections take precedence over the initial release defaults.

## LDAP

Web/authentication consumes these settings; workers may also initialize the same settings module. See [LDAP mapping](integrations.md#ldap-identity-and-roles).

| Variable | Default / requirement | Purpose |
| --- | --- | --- |
| `LDAP_URI` | Empty disables directory configuration | `ldap://` or `ldaps://` server URL without embedded credentials. |
| `LDAP_BIND_DN` | Empty | Service account DN; requires its password when configured. |
| `LDAP_BIND_PASSWORD` | Empty | **Secret:** service bind password, paired with bind DN. |
| `LDAP_USER_BASE_DN` | Empty | User search base. |
| `LDAP_USER_FILTER` | `(uid={username})`, also when empty | Login lookup filter. |
| `LDAP_GROUP_BASE_DN` | Empty | Group search base. |
| `LDAP_GROUP_FILTER` | `(member={user_dn})`, also when empty | Membership lookup filter. |
| `LDAP_PROVIDER_ID` | URI plus user-base DN | Stable provider identity; set explicitly to avoid accidental identity changes. |
| `LDAP_SUBJECT_ATTRIBUTE` | `entryUUID` | Immutable unique subject attribute; commonly `objectGUID` for AD. |
| `LDAP_GROUP_ROLE_MAP` | `{}` | Normalized group DN → role/unit mapping JSON. |
| `LDAP_GROUP_ROLE_MAP_FILE` | Unset | Mutually exclusive readable JSON file. Acceptance mounts one; production needs a custom mount/forwarding. |
| `LDAP_START_TLS` | `false` | StartTLS for service and user binds on LDAP. |
| `LDAP_TLS_VALIDATE` | `true` | Certificate validation; disabling it is rejected in production. |

## Mail, queue, imports, and HTTP runtime

| Variable | Default / requirement | Consumer and purpose |
| --- | --- | --- |
| `EMAIL_BACKEND` | Console locally; SMTP in production Compose | Application notification delivery backend. |
| `SMTP_HOST`, `SMTP_PORT` | `localhost`, `587` | Application SMTP destination. `production_check` rejects a loopback host with the SMTP backend. |
| `SMTP_USER`, `SMTP_PASSWORD` | Empty | SMTP authentication; password is **secret**. |
| `SMTP_USE_TLS` | `true` | SMTP StartTLS. |
| `EMAIL_ALLOW_INSECURE_SMTP` | `false` | Explicitly permit SMTP without TLS in production. |
| `SMTP_ALLOW_ARBITRARY_PORTS` | `false` | Permit admin-configured SMTP ports outside 25, 465, 587, and 2525. |
| `SMTP_ALLOWED_HOSTS`, `SMTP_ALLOWED_PRIVATE_CIDRS` | Empty | Optional comma-separated destination constraints for admin-configured SMTP. |
| `SMTP_TIMEOUT` | `10` seconds | Bounded delivery; production permits 1–60 seconds. |
| `DEFAULT_FROM_EMAIL` | `govtic@localhost` | Sender address (used by server-environment transport or when no admin sender override is set). |
| `EMAIL_API_ALLOWED_ORIGINS` | Empty | Optional comma-separated HTTPS origin allowlist for admin-configured transactional e-mail REST APIs. When empty, verified public HTTPS destinations are permitted (private/loopback IPs remain blocked). |
| `EMAIL_API_ALLOWED_PRIVATE_ORIGINS` | Empty | Optional comma-separated HTTPS origins permitted to resolve to private or loopback networks for internal transactional e-mail REST APIs. |
| `EMAIL_API_CA_BUNDLE` | Empty uses system trust | Optional PEM CA bundle for private transactional e-mail REST API endpoints. With Compose, set the absolute host file path and add `compose.email-ca.yml` to `COMPOSE_FILE` to mount it in web, worker and maintenance. |
| `GOVTIC_PUBLIC_URL` | Empty keeps relative paths | Canonical public HTTPS origin prefixed to notification e-mail links; also used by the host monitor. Required by `production_check`. |
| `JOB_POLL_SECONDS` | `1` | Worker poll interval, seconds. |
| `JOB_LOCK_TIMEOUT_SECONDS` | `900` | Job lease/stale recovery and active worker health allowance, seconds. |
| `JOB_MAX_ATTEMPTS` | `8` | Maximum durable-job attempts before dead state. |
| `WORKER_HEARTBEAT_FILE` | `/tmp/govtic-worker.json` | Worker/checker path; separate it when running multiple host workers. Not forwarded by stock Compose. |
| `PUBLIC_CACHE_SECONDS` | `60` | Application public response TTL; review proxy policies separately. |
| `MAX_IMPORT_ROWS` | `1000`, positive | Contract import row bound. |
| `IMPORT_MAX_SECONDS` | `120`, positive | Contract import staging and confirmation time bound, seconds; these run in worker jobs. A 1000-row file confirms in about 50 s on reference hardware. The commit and the task sync after it are not counted. |
| `LEDGER_IMPORT_MAX_ROWS` | `2500`, positive | Ledger (financial entry) CSV import row bound. |
| `LEDGER_IMPORT_MAX_SECONDS` | `45`, positive | Ledger CSV import time bound, seconds. The import runs in the web request, so keep it, plus the task sync after the commit, under the proxy's 60 s read timeout; about 15 ms per row on reference hardware. |
| `ACQUISITION_UPLOAD_MAX_BYTES` | `268435456`, positive | Acquisition upload limit; not forwarded by stock production Compose. Proxy limits also apply. |
| `GUNICORN_WORKERS`, `GUNICORN_THREADS` | `4`, `4` | Container web concurrency from start-web.sh. |
| `GUNICORN_TIMEOUT` | `60` seconds | Gunicorn request/worker timeout. |
| `GUNICORN_GRACEFUL_TIMEOUT` | `90` seconds | Gunicorn graceful shutdown; coordinate with Compose stop grace. |

Sources: [worker](../../core/management/commands/runworker.py), [heartbeat](../../core/worker_health.py), [web entrypoint](../../deploy/start-web.sh).

## GLPI and release automation

| Variable | Default / requirement | Consumer and purpose |
| --- | --- | --- |
| `GLPI_ALLOWED_ORIGINS` | Empty | Application outbound GLPI origin allowlist. |
| `GLPI_ALLOWED_PRIVATE_ORIGINS` | Empty | Additional explicit permission for private-network GLPI origins. |
| `GLPI_CA_BUNDLE` | Empty uses system trust | Application CA file; the GLPI CA overlay mounts the configured absolute host path. |
| `GLPI_MAX_RESPONSE_BYTES` | `5242880` | Maximum GLPI response bytes. |
| `GLPI_SYNC_MAX_PAGES` | `500` | Synchronization page bound. |
| `GLPI_SYNC_MAX_ITEMS` | `50000` | Synchronization item bound. |
| `GLPI_SYNC_MAX_SECONDS` | `300` | Synchronization duration bound. |
| `RELEASE_ALLOWED_ORIGINS` | Empty | Application executor origin allowlist. |
| `RELEASE_ALLOWED_PRIVATE_ORIGINS` | Empty | Additional private executor origin permission. |
| `BPMS_ALLOWED_ORIGINS` | Empty | HTTPS origins process connectors may call (service tasks and sends). |
| `BPMS_ALLOWED_PRIVATE_ORIGINS` | Empty | Process connector origins that may resolve to private or loopback addresses. |
| `BPMS_RETENTION_DAYS` | `365` | Days (at least 8; startup refuses less, because a date event starts a record once only while the finished jobs of its first start are kept, and the daily scan looks for them during the seven days after the event) a finished process instance keeps its variables, incident details and wait correlation keys, and the engine keeps its finished jobs and notices; a daily purge then clears them. State, history and the audit trail stay; backups keep their own copies under their own retention. See [retention](../workflows/executable-processes.md#retention-of-finished-instances). |
| `RELEASE_CALLBACK_BASE_URL` | Empty | Public base URL used for release callbacks/artifact links. |

Connection/executor tokens and webhook secrets live in encrypted application records, not a single global environment token. See [integration contracts](integrations.md).

## Telemetry

Web, worker, and host monitoring/operations use [telemetry](../../core/telemetry.py). Telemetry is opt-in (`OTEL_SDK_DISABLED=true` by default) and recommended in production; when enabled, production checks require verified HTTPS OTLP. Optional blank OTLP entries are removed before exporter initialization.

| Variable | Default / requirement | Purpose |
| --- | --- | --- |
| `OTEL_SDK_DISABLED` | `true` | Set `false` to export telemetry to an OTLP collector (recommended); the production check then validates the endpoint settings below. |
| `OTEL_SERVICE_NAME` | `govtic` | Service identity; process kind is added by the implementation. |
| `OTEL_RESOURCE_ATTRIBUTES` | Empty in Compose | Resource labels, e.g. `deployment.environment.name=production`. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf`; fixed in Compose | Only HTTP/protobuf accepted. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Required when enabled unless all signal endpoints supplied | HTTPS collector base endpoint without credentials/query/fragment. |
| `OTEL_EXPORTER_OTLP_HEADERS` | Empty | **Secret when authenticated:** collector headers. |
| `OTEL_EXPORTER_OTLP_CERTIFICATE` | Unset | Readable custom CA PEM; mount consistently for application and host monitoring. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` | Fall back to base endpoint | Signal-specific full endpoints. |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS`, `OTEL_EXPORTER_OTLP_METRICS_HEADERS`, `OTEL_EXPORTER_OTLP_LOGS_HEADERS` | SDK signal overrides | Signal-specific authentication; **secret**; custom Compose forwarding required. |
| `OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE`, `OTEL_EXPORTER_OTLP_METRICS_CERTIFICATE`, `OTEL_EXPORTER_OTLP_LOGS_CERTIFICATE` | SDK signal overrides | Readable signal CA overrides; custom Compose forwarding required. |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`, `OTEL_EXPORTER_OTLP_METRICS_PROTOCOL`, `OTEL_EXPORTER_OTLP_LOGS_PROTOCOL` | `http/protobuf` | Other protocols rejected; custom forwarding required. |
| `OTEL_TRACES_SAMPLER` | `parentbased_traceidratio`; fixed in Compose | Required sampler. |
| `OTEL_TRACES_SAMPLER_ARG` | `0.1` | Trace ratio, 0–1. |
| `OTEL_METRIC_EXPORT_INTERVAL` | `60000` milliseconds | Accepted range 1000–300000 ms. |
| `GOVTIC_RELEASE` | Runtime image from Compose; otherwise `unknown` | Release label; normally derived from `GOVTIC_IMAGE`. |
| `HOSTNAME` | Container/OS environment | Runtime instance identity; normally provided by the runtime. |

Exporter timeouts/queues and privacy filtering are implementation-controlled. Do not assume arbitrary SDK variables override those controls. See [observability](../operations/observability.md).

## Production Compose and host operations

| Variable | Default / requirement | Consumer and purpose |
| --- | --- | --- |
| `GOVTIC_ENV_FILE` | Operations CLI: repository `.env`; monitor: `/etc/govtic/production.env` | Host protected dotenv file; set explicitly in production. CLI `--env-file` takes precedence. |
| `COMPOSE_PROJECT_NAME` | Operations `govtic` | Shared project identity for deployment and recovery; drills use a distinct `-drill` project. |
| `COMPOSE_FILE` | Operations `compose.yml` | Colon-separated base/overlay files, resolved by host operations; append `compose.tls.yml` when iGovManager Nginx owns TLS, `compose.glpi-ca.yml` for `GLPI_CA_BUNDLE`, `compose.email-ca.yml` for `EMAIL_API_CA_BUNDLE`, `compose.s3-ca.yml` for `MEDIA_S3_CA_BUNDLE`, and `compose.drill.yml` in drill environments. |
| `CONTAINER_ENGINE` | `podman` when installed, else `docker` | Host operations drive `podman-compose` or `docker compose`. |
| `LOG_DRIVER` | Compose `k8s-file`; operations use `json-file` with Docker | Container log driver; set `LOG_DRIVER=json-file` in the environment file when running `docker compose` commands directly. |
| `GOVTIC_IMAGE` | Required immutable digest | Application image for web, worker, maintenance, and backup manifest identity. |
| `POSTGRES_IMAGE`, `NGINX_IMAGE` | Reviewed digest defaults in compose.yml | Infrastructure images; choose reviewed digests and coordinate database major changes. |
| `HTTP_BIND` | `127.0.0.1` | Host address the proxy HTTP port is published on: loopback for a reverse proxy on the same host, the server address (plus a firewall rule) for one on another server, `0.0.0.0` with the TLS overlay. |
| `HTTP_PORT` | `8084` | Host HTTP port → proxy 8080. |
| `UPSTREAM_PROXY_CIDR` | `10.89.240.0/24` | Extra peer CIDR whose `X-Forwarded-For` iGovManager Nginx trusts, besides `GOVTIC_SUBNET`: a remote centralized proxy reached through Docker (which keeps its source IP) or an upstream WAF hop when the centralized proxy forwards the full chain instead of normalizing `X-Forwarded-For` to `$remote_addr`. |
| `GOVTIC_SUBNET` | `10.89.240.0/24` | Fixed subnet of the Compose network; iGovManager Nginx trusts `X-Forwarded-For` from it (published-port traffic arrives from inside it). Change it if it overlaps another network; drill projects need a different one. |
| `HTTPS_PORT` | `443` | TLS-overlay host port → proxy 8443. |
| `TLS_CERT_PATH`, `TLS_KEY_PATH` | Required by TLS overlay | Host certificate and **secret key** mounts; unused for corporate termination. |
| `BACKUP_ENABLED` | `false` | Opt-in for recovery sets and drills: `backup` and `drill` refuse to run and the monitor omits their age while it is off. Upgrades still capture their rollback set. |
| `BACKUP_DIR` | Repository `backups` | Restricted recovery sets (`sets/`, `rollback/`) protected by enterprise backup software, plus operation state. |
| `BACKUP_CONFIG_PATHS` | Required when `BACKUP_ENABLED=true` | Colon-separated extra configuration/certificate/secret paths; symlinks rejected. Upgrade rollback sets include them as well, so set it even with backups off. |
| `GOVTIC_PUBLIC_URL` | Required by host monitor | Public HTTPS endpoint for checks; the application also uses it for e-mail links. |
| `GOVTIC_DRILL_ENV_FILE` | Required for drill | Separate isolated destination's protected configuration. |
| `CONFIRM_RESTORE` | Unset; must equal target project | Explicit restore/rollback authorization; supply per invocation. |

Use the appropriate [deployment](../operations/deployment.md), [recovery](../operations/backup-recovery.md), and [release](../operations/releases.md) procedure. Shell variables override configuration, including the image updated by an upgrade; stale exports can undo the intended selection.

## One-shot administrator inputs

| Variable | Default / requirement | Purpose |
| --- | --- | --- |
| `LOCAL_ADMIN_USERNAME` | `admin` | Account selected by `bootstrap_admin`. |
| `LOCAL_ADMIN_PASSWORD` | Required, at least 14 characters | **Secret:** command-only input; never permanent web/worker configuration. |
| `LOCAL_ADMIN_TOTP_SECRET` | Obsolete | Removed from `.env.example`; remove from maintained environments. Current MFA requires individual enrollment, not a shared secret. |

## Acceptance and test environments

These are disposable fixture settings, not production defaults. See [acceptance](../development/acceptance.md), [test settings](../../tests/settings), and [suite commands](../development/testing.md).

| Variable | Default / requirement | Consumer and purpose |
| --- | --- | --- |
| `GOVTIC_ACCEPTANCE_IMAGE` | `localhost/govtic-acceptance:local` | Acceptance build/runtime image. |
| `GOVTIC_PLAYWRIGHT_IMAGE` | `localhost/govtic-playwright:1.62.1` | Acceptance browser runner image. |
| `ACCEPTANCE_HTTP_PORT`, `ACCEPTANCE_GLPI_PORT` | `8084`, `8081` | Loopback application/GLPI ports. |
| `ACCEPTANCE_LDAP_PORT`, `ACCEPTANCE_MAILPIT_PORT` | `10389`, `8025` | Loopback directory/mail UI ports. |
| `ACCEPTANCE_SCF_SOURCE` | `./fixtures/scf.csv` | Host CSV mounted for version/hash/structural validation. |
| `LOAD_SYNTHETIC_DATA` | `true` | Initializer loads or verifies the synthetic scenario. |
| `ACCEPTANCE_BASE_URL` | Compose runner `http://proxy:8080` | Browser target as seen from runner; host tests need a host-reachable URL. |
| `ACCEPTANCE_MODE` | Fixed `true` inside acceptance stack | Permits test-only startup; production_check rejects it. |
| `GLPI10_E2E_URL` | Explicit external fixture URL | Official GLPI integration test destination. |
| `GLPI10_E2E_APP_TOKEN`, `GLPI10_E2E_USER_TOKEN` | Public Compose fixture tokens | Keep provisioning and external tests consistent; tokens are fixture-only. |
| `PLAYWRIGHT_WEBKIT_WS_ENDPOINT` | Unset | Optional remote WebKit for seeded browser fixtures. |
| `POSTGRES_TEST_DB` | Required for PostgreSQL tests; `test_govtic_` prefix | Disposable test database; also set all PostgreSQL host/port/user/password inputs. |
| `TRIVY_IMAGE` | Required immutable digest for release image checks | Security scanner image used by release/audit tooling. |

## Disposable performance stack

The [performance Compose](../../compose.performance.yml) has its own fixed database and telemetry choices. Use existing [workload tooling](../../tests/performance) and record actual limits rather than inferring capacity from defaults.

| Variable | Compose default | Purpose |
| --- | --- | --- |
| `PERF_IMAGE` | `localhost/govtic-performance:baseline` | Measured application image. |
| `PERF_WORKERS`, `PERF_THREADS` | `4`, `4` | Gunicorn concurrency. |
| `PERF_WEB_CPU`, `PERF_WEB_MEMORY` | `1.0`, `2048m` | Web CPU/memory allocation. |
| `PERF_DB_CPU`, `PERF_DB_MEMORY` | `0.6`, `1280m` | PostgreSQL allocation. |
| `PERF_WORKER_CPU`, `PERF_WORKER_MEMORY` | `0.3`, `640m` | Worker allocation. |
| `PERF_PROXY_CPU`, `PERF_PROXY_MEMORY` | `0.1`, `128m` | Proxy allocation. |
| `GOVTIC_PERFORMANCE` | Stack sets `disposable` | Explicit performance-settings guard; requires `POSTGRES_DB=govtic_performance`. |

Source files are the final authority: [application settings](../../config/settings.py), [example configuration](../../.env.example), [production Compose](../../compose.yml), [TLS](../../compose.tls.yml), [GLPI CA](../../compose.glpi-ca.yml), [e-mail CA](../../compose.email-ca.yml), [S3 CA](../../compose.s3-ca.yml), [acceptance Compose](../../compose.acceptance.yml), and [host operations](../../deploy/operations.py). Runtime files must not be committed.
