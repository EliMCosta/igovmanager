# Production deployment

[Index](README.md) · [Documentation](../README.md)

## Production preparation and startup

Copy `.env.example` into a protected environment file, restrict it to mode 0600, and replace example values. Configure distinct strong passwords, `DJANGO_SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEYS`, public hostname, and CSRF origin. Configure certificates at the chosen HTTPS entry point as described below. Do not version environment files, certificates, keys, backups, or real spreadsheets.

Use one Podman service account on the host and install the checkout at `/opt/govtic`, or adjust the supplied unit paths. The host requires Podman, podman-compose, and the project virtual environment (`uv sync --frozen`). The account must be able to read `/etc/govtic/production.env`.

Set `GOVTIC_IMAGE` to a verified, downloaded `repository@sha256:...` reference. `POSTGRES_USER`/`POSTGRES_PASSWORD` identify the database owner; distinct `POSTGRES_RUNTIME_USER`/`POSTGRES_RUNTIME_PASSWORD` are used exclusively by web/worker. Only the one-shot `maintenance` service receives owner credentials.

Set `COMPOSE_PROJECT_NAME` and `COMPOSE_FILE` in that file: use `COMPOSE_FILE=compose.yml` behind a corporate HTTPS proxy, or `COMPOSE_FILE=compose.yml:compose.tls.yml` for TLS in GovTIC Nginx. Preserve any additional integration overlays required by the installation. All operations use the same project and overlays. Do not load the file with shell `source`.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

Bootstrap refuses an already migrated database. It migrates as the owner, provisions minimum runtime permissions, reconciles tasks, publishes static assets, and verifies deployment. Restarting web does not apply migrations; startup rejects pending migrations. Databases migrated before the 2026-09-24 consolidated history need a fresh install ([releases](releases.md)). For an existing installation, first create a recovery copy using the previous version/procedure, stop proxy/web/worker, run migrations and `deploy.provision_database` through maintenance, publish static files, and run preflight before resuming runtime services.

### Object-storage media (optional)

Private media defaults to the `private_media` volume. To use an S3-compatible store such as RustFS, create a private bucket with versioning enabled and a key limited to that bucket, then set the `MEDIA_S3_*` variables (see [configuration](../reference/configuration.md)). For a private certificate authority, set `MEDIA_S3_CA_BUNDLE` to the host PEM path and add `compose.s3-ca.yml` to `COMPOSE_FILE`. `production_check` verifies that the bucket is reachable. To switch an existing installation, stop web/worker, copy the current files, then start with the new configuration:

```bash
podman compose run --rm --no-deps -T --entrypoint tar web -C /app/private-media -cf - . > media.tar
mkdir media && tar -C media -xf media.tar
aws s3 sync media/ s3://BUCKET/ --endpoint-url https://rustfs.example.gov.br
```

Health endpoints `/account/live/` (process), `/account/ready/` (database), and `/account/health/` (readiness alias) bypass session/LDAP queries and HTTPS redirection. Database failure returns 503 without details. Never cache these endpoints. Compose without local TLS requires a trusted upstream HTTPS terminator and restricted access to the proxy HTTP port.


### Go-live access

A fresh installation has no users. After `bootstrap.sh`, create the first administrator with `manage.py bootstrap_admin` (see [commands](../reference/commands.md)), create the organizational units, and assign built-in roles, locally or through `LDAP_GROUP_ROLE_MAP`:

- `PROJECT_MANAGER` creates and manages projects, programs, management portfolios and tasks.
- `SERVICE_ARCHITECT` maintains services and products; `VIEWER` reads them.
- `GOVERNANCE_MANAGER` organizes procurement lots and publishes the acquisition catalogs. `CONTRACT_MANAGER` awards the lots under supplier selection of the units where it manages contracts (listed on the contracts page), and on contract items formalizes supply conditions and the shared ceiling, records reversals and operational events, and records the definitive acceptance. `CONTRACT_INSPECTOR` (the contract reviewer) records the provisional receipt; nobody can accept a receipt they recorded. A governance manager awarding a lot also needs contract management on the contract's unit.
- Other business roles participate in tasks assigned to them or claimed from pools.

Until these first steps are done, the Settings page lists them under Getting started for the people who can do them: the organization profile (name, currency and time zone), units, modules, role assignments, and the optional directory sign-in.

Tasks created without an assignee (reconciliation pools, GRC decisions, failed jobs) can be claimed only after a task manager of the unit, or an administrator under Settings → Task pool policies, configures a pool policy for the unit and role or permission; that page (also at Tasks → Pool policies) lists the module tasks still waiting for a policy, each with a link that prefills it with self-claim enabled, and keeps a pool listed while its policy leaves self-claim off. `ADMIN` manages access configuration and the task pool policies (the `settings.flows.manage` permission) and holds no other business capability; through the integration settings it follows the integration jobs (not the rest) in the processing queue.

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

## Capacity and sizing

### Recommended hardware for up to 50 simultaneous users

Start with **4 dedicated vCPUs, 8 GiB RAM, and SSD storage** for a single host running GovTIC web, PostgreSQL, the background worker, and Nginx. This is a provisional sizing recommendation for 50 active users following a mixed browsing, editing, and report workload; sustained latency targets still require validation on the deployment hardware.

| Resource | Recommendation |
| --- | --- |
| CPU | 4 dedicated vCPUs with sustained capacity. |
| Memory | 8 GiB host RAM: a 4 GiB application container budget plus room for the OS, container runtime, filesystem cache, and operational tasks. |
| Storage | SSD; size for the database, growing audit history, uploaded files, PostgreSQL WAL, temporary files, and retained container images. Disk capacity and IOPS were not benchmarked. |
| Backups and integrations | Local recovery sets (about two uncompressed dumps plus two media copies, plus rollback sets; no media copies when using object storage, which is sized on the object store) protected by enterprise backup software; size separately for GLPI, LDAP, SMTP, and telemetry services if colocated. |

Monitor free disk space, including WAL growth, following [PostgreSQL disk usage guidance](https://www.postgresql.org/docs/current/diskusage.html). Keep backups outside the application host through the [enterprise backup platform](backup-recovery.md#enterprise-backup-requirements) and verify restores using the operations workflow.

The tested application allocation was:

| Service | CPU quota | Memory limit |
| --- | ---: | ---: |
| Web (Gunicorn, 4 workers × 2 threads) | 2.8 | 2,048 MiB |
| PostgreSQL | 0.8 | 1,280 MiB |
| Background worker | 0.3 | 640 MiB |
| Nginx | 0.1 | 128 MiB |
| **Total** | **4.0** | **4,096 MiB** |

These are benchmark settings, not automatically applied production defaults. The benchmark used container quotas on a larger host; an actual 4 vCPU / 8 GiB host has not been validated.

**Measurement status (2026-09-15):** after pagination optimizations, a 120-second measurement at 50 concurrent users recorded zero failures across 2,862 business operations. The synthetic dataset contained 100 projects, 10,000 tasks, 1,000 catalog items, 100 contracts, and about 100,000 initial audit events. Dashboard, Gantt, and Kanban p95 were 200, 350, and 220 ms; comment writes were 130 ms and asynchronous contract reports 1.4 seconds. Telemetry was disabled; the load generator and SMTP fixture were outside the application budget.
