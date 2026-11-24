# Production deployment

[Index](README.md) · [Documentation](../README.md)

Runbook for a homologation or production host behind the institution's own domain and reverse proxy. Run every step from the checkout as the container-owning account.

## 1. Prerequisites

- **Host:** Linux VM, 4 dedicated vCPUs, 8 GiB RAM, SSD (sized for about 50 simultaneous users; see [capacity](#capacity)).
- **Container runtime:** Podman 4+ with `podman-compose` (rootless recommended), or Docker Engine with the Compose v2 plugin. Membership of the `docker` group is root-equivalent; prefer rootless Docker or a dedicated host. Rootless Podman has no system daemon: enable user linger and `podman-restart.service` in [step 6](#6-scheduling-and-backups) so `restart: unless-stopped` containers resume after a host reboot.
- **Checkout and host Python:** checkout at `/opt/govtic` (the supplied systemd units assume it), Python 3.13 or 3.14, `uv`, and the host virtual environment for operations and monitoring: `uv sync --frozen --no-dev`.
- **DNS name, centralized reverse proxy, WAF, and network firewalls** that terminate TLS with the institution's certificate and isolate the application VLAN (or local TLS in iGovManager Nginx; see [step 5](#5-reverse-proxy-and-client-addresses)).
- **SMTP relay**. Optional: LDAP, GLPI, release executors, HTTPS process connectors, S3-compatible media storage, OTLP collector, enterprise backup platform.

## 2. Image

`GOVTIC_IMAGE` must be an immutable `repository@sha256:` reference. Build once and promote the same digest from homologation to production:

```bash
podman build -t registry.example.gov.br/govtic:2026.11 .
podman push --digestfile govtic.digest registry.example.gov.br/govtic:2026.11
echo "GOVTIC_IMAGE=registry.example.gov.br/govtic@$(cat govtic.digest)"
# on the server
podman pull registry.example.gov.br/govtic@sha256:DIGEST
```

With Docker, use `docker build`/`docker push`/`docker pull`; `docker image inspect --format '{{index .RepoDigests 0}}' IMAGE` prints the reference. Without a registry, transfer the image with `podman save`/`docker save` and `load`; both engines resolve `repository@sha256:DIGEST` for the loaded image, using the digest that `podman image inspect --format '{{.Digest}}'` or `docker images --digests` show. On air-gapped hosts, also pre-load or mirror the pinned `postgres` (15.19) and `nginx` (1.30.6) images declared in `compose.yml` (`POSTGRES_IMAGE`, `NGINX_IMAGE`).

## 3. Environment file

```bash
sudo install -d -o govtic -m 0700 /etc/govtic
install -m 0600 .env.example /etc/govtic/production.env
```

Edit it, never load it with shell `source`, and keep it out of version control. The minimum to set:

| Variable | Value |
| --- | --- |
| `GOVTIC_IMAGE` | Digest from step 2. |
| `CONTAINER_ENGINE`, `LOG_DRIVER` | `podman` or `docker`. With `docker`, also uncomment `LOG_DRIVER=json-file` (`deploy.operations` sets it automatically, but direct `docker compose` commands read `compose.yml`, whose `k8s-file` default is Podman-only). |
| `COMPOSE_FILE` | `compose.yml` behind an institutional proxy. Append `:compose.tls.yml` when iGovManager Nginx terminates TLS, `:compose.glpi-ca.yml` when `GLPI_CA_BUNDLE` is set, `:compose.email-ca.yml` when `EMAIL_API_CA_BUNDLE` is set, and `:compose.s3-ca.yml` when `MEDIA_S3_CA_BUNDLE` is set. |
| `GOVTIC_PUBLIC_URL`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://NAME`, `NAME`, `https://NAME` (keep `DJANGO_SECURE_SSL_REDIRECT=true`). |
| `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `POSTGRES_RUNTIME_PASSWORD` | Distinct random values of at least 20 characters (`openssl rand -base64 48`), without placeholder words. |
| `CREDENTIAL_ENCRYPTION_KEYS` | A Fernet key (`./.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`). Losing it makes stored MFA and integration credentials unreadable; keep it in recovery custody. |
| `HTTP_BIND`, `HTTP_PORT`, `GOVTIC_SUBNET`, `AUTH_TRUSTED_PROXY_CIDRS`, `UPSTREAM_PROXY_CIDR` | See [reverse proxy](#5-reverse-proxy-and-client-addresses). |
| `SMTP_*`, `DEFAULT_FROM_EMAIL`, `TZ` | Institutional relay (`SMTP_HOST` cannot be loopback) and organization time zone (`TZ` defaults to `UTC`). |
| `BACKUP_CONFIG_PATHS` | `/etc/govtic` (colon-separated regular files/directories, no symlinks; included in upgrade rollback sets even while `BACKUP_ENABLED=false`). |

Everything else is optional and described in [configuration](../reference/configuration.md). Telemetry stays off until `OTEL_SDK_DISABLED=false` and a collector endpoint are set ([observability](observability.md)).

## 4. Initialize

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

Bootstrap refuses an already initialized database. It runs offline `preflight`, starts PostgreSQL, migrates as the PostgreSQL owner (installing PostgreSQL audit/immutability triggers, built-in roles, and the bundled SCF 2026.3 control, assessment-objective, risk, and threat catalogs—no SCF file upload is required or supported), provisions the least-privilege runtime role (`govtic_app`) used by web and worker, reconciles work, publishes static files, runs live `production_check`, and starts `web`, `worker`, and `proxy` only after health and image-ID checks pass. Restarting web never migrates; later versions go through [upgrades](releases.md).

Create the emergency administrator ([commands](../reference/commands.md#emergency-administrator), passing `--env-file /etc/govtic/production.env -f compose.yml` and any active overlays) and sign in to enroll TOTP. **Settings → Getting started** then lists the remaining steps:

- organization profile (including currency) and institutional calendar;
- organizational units (assigning a head to the root unit creates the built-in **Procurement** and **Contract renewal** processes owned by that head; review and adapt their steps on each process page);
- enabled modules, role assignments, and task pool policies (see [access scope](../architecture/README.md#access-scope) and [financial permissions](../financial-permissions.md) for explicit per-unit financial execution and payment roles);
- optional directory sign-in (`LDAP_GROUP_ROLE_MAP`) and **Settings → API and MCP access** (MCP access at `/mcp` is on by default; turn it off there if AI assistant connections are not permitted).

## 5. Reverse proxy and client addresses

In institutional deployments, traffic typically traverses an edge WAF, a centralized reverse proxy/load balancer in a DMZ or ingress tier, and network firewalls before reaching the iGovManager VM. Keep the iGovManager `proxy` container (Nginx) in place: it serves hashed static files, caches only anonymous public snapshots, compresses responses, and applies per-route rate limits.

The centralized reverse proxy (and any WAF in front of it) terminates TLS and must:

- redirect HTTP to HTTPS;
- forward the public `Host` and preserve `Origin` and `Referer` (required by HTTPS CSRF checks and `/mcp`);
- **overwrite** `X-Forwarded-Proto` with the real client scheme (`https`);
- establish a trustworthy `X-Forwarded-For` chain from the outermost trusted edge (never trusting client-supplied `X-Forwarded-For` or `X-Real-IP`);
- bypass any upstream cache for `/manage/`, `/account/`, `/api/`, `/mcp`, `/oauth/`, `/integrations/`, and `/.well-known/`, and pass upstream status codes and headers through without replacing `401`/`403`/`404`/`204` responses with proxy HTML error pages.

```nginx
server {
    listen 443 ssl;
    server_name governanca.example.gov.br;
    # ssl_certificate ...; ssl_certificate_key ...;
    client_max_body_size 257m;
    location / {
        proxy_pass http://GOVTIC_SERVER_IP:8084;   # or http://127.0.0.1:8084 on the same host
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 90s;
    }
}
```

iGovManager Nginx restores the client address from `X-Forwarded-For` (`real_ip_recursive on` in [nginx/real_ip.conf.template](../../nginx/real_ip.conf.template)) across peers in `GOVTIC_SUBNET` and `UPSTREAM_PROXY_CIDR`. Its rate limits, access log (`client` field), and the `X-Real-IP` read by Django's authentication throttle then see each user separately. Django trusts `X-Real-IP` only from `AUTH_TRUSTED_PROXY_CIDRS`, which must equal `GOVTIC_SUBNET`.

| Ingress topology | Settings |
| --- | --- |
| Centralized proxy on the same host | `HTTP_BIND=127.0.0.1` (default). Nothing else is needed. |
| Centralized proxy on another server, rootless Podman | `HTTP_BIND=SERVER_IP` and network + host firewall rules admitting only the centralized proxy to `HTTP_PORT`. Rootless Podman's port forwarder hides the TCP peer inside `GOVTIC_SUBNET`, so the firewall is what prevents forged headers. |
| Centralized proxy on another server, Docker | As above, plus `UPSTREAM_PROXY_CIDR=PROXY_IP/32` (or proxy subnet), since Docker preserves the proxy's source IP. Filter in iptables/nftables `DOCKER-USER` as well as the network firewall (Docker DNAT bypasses `ufw`/`firewalld` host input rules). |
| Multi-hop (`Client → WAF → Centralized proxy → iGovManager`) | **Recommended:** restore the real client IP at the centralized reverse proxy (`set_real_ip_from <WAF_CIDRs>` on that proxy) and overwrite `proxy_set_header X-Forwarded-For $remote_addr;` toward iGovManager so iGovManager sees a single verified hop regardless of how many WAF edge ranges exist. **If passing the full chain instead:** with rootless Podman set `UPSTREAM_PROXY_CIDR=<WAF_CIDR>`; with Docker or multiple WAF/proxy CIDRs, add the additional `set_real_ip_from` ranges in `nginx/real_ip.conf.template`. If any upstream hop is missing from the trust chain, every user appears with the WAF/proxy IP and shares one `5r/m` login rate limit and 20-attempt authentication throttle. |

Traffic between the centralized proxy and iGovManager is plain HTTP and must stay on a controlled server VLAN. Web (`8000`) and database (`5432`) ports are never published.

### Web Application Firewall (WAF)

When a WAF inspects traffic in front of iGovManager:

- **Upload size and timeouts:** allow request bodies up to `257 MiB` (`ACQUISITION_UPLOAD_MAX_BYTES` defaults to `256 MiB` plus multipart overhead) and an upstream read timeout of at least `90s` (covering synchronous ledger CSV imports up to `LEDGER_IMPORT_MAX_SECONDS=45` plus task sync, PDF generation, and Gunicorn's `60s` timeout), or lower the application import/upload settings to match institutional WAF caps.
- **Methods and headers:** allow `GET`, `HEAD`, and `POST`, plus `PUT`, `PATCH`, and `DELETE` under `/api/v1/`. Preserve request headers `Authorization` (`Bearer`), `Cookie`, `Origin`, `Referer`, `X-CSRFToken`, `HX-Request`, `HX-Current-URL`, `HX-Target`, `HX-Trigger`, `MCP-Protocol-Version`, `X-GLPI-Timestamp`, `X-GLPI-Signature`, `X-GLPI-Delivery`, `X-GovTIC-Timestamp`, `X-GovTIC-Signature`, and optional UUID `X-Request-ID` (adopted into application logs and audit events when valid). Preserve response headers `Content-Security-Policy`, `WWW-Authenticate` (required on `401` for MCP OAuth discovery), `HX-Redirect` (used on `204` when HTMX detects session expiry), and `X-Request-ID`.
- **No script injection or interstitial challenges:** iGovManager enforces `Content-Security-Policy: default-src 'self'; script-src 'self'; connect-src 'self' ...`. Disable WAF HTML rewriting, RUM/analytics/bot script injection, Rocket Loader, and e-mail obfuscation, which CSP blocks. Never apply CAPTCHA or JavaScript interstitial challenges to `/account/live/`, `/account/ready/`, `/account/health/`, `/account/csrf/`, `/account/session/status/`, `/api/`, `/mcp`, `/oauth/`, `/.well-known/`, `/integrations/releases/`, or HTMX (`HX-Request: true`) requests.
- **Exact raw body bytes on signed webhooks:** GLPI webhooks (`/api/v1/integrations/glpi/...`) and release callbacks (`/integrations/releases/...`) verify HMAC-SHA256 over the **exact request body bytes** and a 300-second timestamp window. Do not reformat, re-encode, or normalize JSON bodies on those routes.
- **Managed-ruleset false positives (OWASP CRS / ModSecurity):** saving BPMN 2.0 process models and gateway conditions under `/manage/portfolio/processes/` and `/api/v1/portfolio/processes/` submits XML (`<bpmn:definitions ...>`) and comparison expressions (`amount > 1000`), which iGovManager parses safely with `defusedxml`; editorial pages, guiding documents, compliance findings, and LDAP DN maps (`cn=...,ou=...,dc=...`) submit structured Markdown and technical text. Add targeted rule exclusions by route/parameter if generic XSS/SQLi/XXE signatures block authorized saves.

### Network and host firewalls

Ensure `GOVTIC_SUBNET` (`10.89.240.0/24` by default, matched in `AUTH_TRUSTED_PROXY_CIDRS`, with a distinct CIDR for `drill.env`) does **not** overlap any corporate VLAN, VPN, or proxy network. In default-deny application VLANs, open only the required flows:

| Direction | Source → Destination | Port / Protocol | Purpose |
| --- | --- | --- | --- |
| Inbound (public/corp) | Users, API/MCP clients, GLPI webhook senders, release executors → WAF / Centralized proxy | `443/tcp` (`80/tcp` redirect only) | Institutional HTTPS entry point. |
| Inbound (app VLAN) | Centralized reverse proxy **only** → iGovManager host (`HTTP_BIND`) | `HTTP_PORT/tcp` (`8084/tcp`) | Reverse-proxied HTTP to iGovManager `proxy`. Enforce in both network and host/`DOCKER-USER` firewalls. |
| Inbound (admin/backup) | Bastion / enterprise backup server → iGovManager host | `22/tcp` + backup agent ports | SSH administration and off-host recovery transport. |
| Outbound (core) | iGovManager host → DNS and NTP | `53/udp`, `53/tcp`, `123/udp` | Name resolution and clock sync (required for TOTP MFA and 300s webhook/connector HMAC windows). |
| Outbound (mail) | iGovManager host → `SMTP_HOST` | `SMTP_PORT/tcp` (`587/tcp`) | Notification e-mail delivery (StartTLS). |
| Outbound (self-probe) | iGovManager host → `GOVTIC_PUBLIC_URL` VIP | `443/tcp` | Required when `igovmanager-monitor.timer` runs: `deploy.monitor` probes `/account/ready/` and TLS expiry directly (`trust_env=False`, ignoring HTTP proxy env vars). Provide split-DNS or hairpin HTTPS reachability and install any internal PKI root CA in the host OS trust store. |
| Outbound (optional) | iGovManager host → configured endpoints | `636/tcp` or `389/tcp` (LDAP), `443/tcp` (OTLP, S3, GLPI, release executors, process connectors, internal registry) | Open only for integrations enabled in `/etc/govtic/production.env`. |

### Alternative: TLS in iGovManager Nginx

Without an institutional proxy, iGovManager Nginx can terminate TLS itself: set `COMPOSE_FILE=compose.yml:compose.tls.yml`, `HTTP_BIND=0.0.0.0`, `HTTP_PORT=80`, `HTTPS_PORT=443`, `TLS_CERT_PATH` and `TLS_KEY_PATH`. Place the certificate and key as dedicated regular files (never symlinks) under `/etc/govtic/tls/` so SELinux `:ro,Z` relabeling and `BACKUP_CONFIG_PATHS` validation succeed, and recreate `proxy` (`up -d --no-deps --force-recreate proxy`) after atomic certificate renewals. Rootless Podman needs `net.ipv4.ip_unprivileged_port_start=80` to publish privileged ports, and its bridge port forwarder hides remote client addresses when `compose.tls.yml` faces clients directly (causing users to share rate limits and login throttling); on a single VM with rootless Podman, run a host-network reverse proxy in front of `127.0.0.1:8084` or use Docker Engine.

## 6. Scheduling and backups

Install the systemd user units and enable linger ([scheduling](observability.md#scheduling)); with rootless Podman, also enable `systemctl --user enable --now podman-restart.service` so containers restart after a host reboot. The daily audit check always runs; the minute monitor only with an OTLP collector. Configure an external HTTPS probe of `/account/ready/`.

Backups are off by default (`BACKUP_ENABLED=false`) and recommended for production. To enable them, set `BACKUP_ENABLED=true`, `BACKUP_CONFIG_PATHS` and `BACKUP_DIR`, then enable the monthly drill timer and either `igovmanager-backup.timer` or the enterprise backup platform's trigger. Recovery sets must be copied off the host ([backup and recovery](backup-recovery.md)). Upgrades capture a rollback set in `BACKUP_DIR` either way.

## 7. Homologation

Homologation uses this same runbook on its own VM with:

- its own DNS name, certificate, env file and secrets (never production's);
- `OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=homologation` when telemetry is on;
- no production data unless the institution's data policy allows it; `ACCEPTANCE_MODE` and the [testbed](../development/testbed.md) are never used for homologation.

Accept the release in homologation, then deploy the **same `GOVTIC_IMAGE` digest** to production. Later releases follow [upgrades](releases.md) in homologation first.

## 8. Go-live checklist

Run from the users' network:

- [ ] `preflight` passes, `podman ps`/`docker ps` shows `web`, `worker`, and `postgres` healthy with `proxy` running, and reboot persistence is enabled (`podman-restart.service` for rootless Podman or `docker.service` for Docker).
- [ ] The certificate is valid, `http://` redirects to `https://`, and there is no redirect loop.
- [ ] Sign-in with TOTP works, and a form saves (CSRF) without errors.
- [ ] `manage.py sendtestemail ADDRESS` delivers (run via `podman compose --env-file /etc/govtic/production.env -f compose.yml exec web python manage.py sendtestemail ADDRESS`, or `docker compose` with the deployed overlays).
- [ ] Two users on different machines show different real `client` addresses (never the WAF or centralized proxy IP) in `logs proxy`.
- [ ] `HTTP_PORT` is unreachable from any host other than the centralized reverse proxy, and `GOVTIC_SUBNET` does not overlap corporate routes.
- [ ] Through the WAF and centralized proxy, saving a BPMN process diagram, uploading a large attachment, calling `/api/v1/` with a bearer token (verifying JSON `401` + `WWW-Authenticate` pass-through), and any enabled webhooks work without false-positive blocks or injected scripts.
- [ ] **Settings → API and MCP access** matches institutional policy.
- [ ] With backups enabled: the first set is complete, has been copied off the host, and one restore drill succeeded.
- [ ] Timers are listed by `systemctl --user list-timers 'igovmanager-*'`, and the external probe alerts someone.

## Capacity

| Service | CPU quota | Memory limit |
| --- | ---: | ---: |
| Web (Gunicorn, 4 workers) | 2.8 | 2,048 MiB |
| PostgreSQL | 0.8 | 1,280 MiB |
| Worker | 0.3 | 640 MiB |
| Nginx | 0.1 | 128 MiB |

This allocation served 50 concurrent users with zero failures and p95 latencies under 350 ms on a synthetic dataset (100 projects, 10,000 tasks, 100,000 audit events; 2026-09-15). The figures are benchmark values, not defaults applied by Compose. Validate them on the target hardware and monitor disk growth from the database, WAL, audit history, media and local recovery sets.

## Object-storage media (optional)

Private media defaults to the `private_media` volume. To use an S3-compatible store such as RustFS, create a private versioned bucket and a key limited to it, then set the `MEDIA_S3_*` variables; for a private CA, set `MEDIA_S3_CA_BUNDLE` to a regular host PEM file and append `:compose.s3-ca.yml` to `COMPOSE_FILE`. `production_check` verifies that the bucket is reachable. To migrate an existing installation, stop ingress and writers, copy the files, recreate the services with the new configuration, and capture a fresh backup set (restores require matching `media_storage`):

```bash
podman compose --env-file /etc/govtic/production.env -f compose.yml stop proxy worker web
podman compose --env-file /etc/govtic/production.env -f compose.yml run --rm --no-deps -T \
  --entrypoint tar web -C /app/private-media -cf - . > media.tar
mkdir media && tar -C media -xf media.tar
aws s3 sync media/ s3://BUCKET/ --endpoint-url https://rustfs.example.gov.br
# Update MEDIA_S3_* (and :compose.s3-ca.yml if needed) in /etc/govtic/production.env, then:
podman compose --env-file /etc/govtic/production.env -f compose.yml up -d --force-recreate web worker proxy
./.venv/bin/python -m deploy.operations preflight
```

With Docker, use `docker compose` (and include `-f compose.s3-ca.yml` or `-f compose.tls.yml` when configured).
