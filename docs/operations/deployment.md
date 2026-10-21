# Production deployment

[Index](README.md) · [Documentation](../README.md)

Runbook for a homologation or production host behind the institution's own domain and reverse proxy. Run every step from the checkout as the container-owning account.

## 1. Prerequisites

- **Host:** Linux VM, 4 dedicated vCPUs, 8 GiB RAM, SSD (sized for about 50 simultaneous users; see [capacity](#capacity)).
- **Container runtime:** Podman 4+ with podman-compose (rootless recommended), or Docker Engine with the Compose v2 plugin. Membership of the `docker` group is root-equivalent; prefer rootless Docker or a dedicated host.
- **Checkout** at `/opt/govtic` (the supplied systemd units assume it) and the host virtual environment for operations: `uv sync --frozen`.
- **DNS name and reverse proxy** that terminates TLS with the institution's certificate.
- **SMTP relay**. Optional: LDAP, GLPI, S3-compatible media storage, OTLP collector, enterprise backup platform.

## 2. Image

`GOVTIC_IMAGE` must be an immutable `repository@sha256:` reference. Build once and promote the same digest from homologation to production:

```bash
podman build -t registry.example.gov.br/govtic:2026.10 .
podman push --digestfile govtic.digest registry.example.gov.br/govtic:2026.10
echo "GOVTIC_IMAGE=registry.example.gov.br/govtic@$(cat govtic.digest)"
# on the server
podman pull registry.example.gov.br/govtic@sha256:DIGEST
```

With Docker, use `docker build`/`docker push`/`docker pull`; `docker image inspect --format '{{index .RepoDigests 0}}' IMAGE` prints the reference. Without a registry, transfer the image with `podman save`/`docker save` and `load`; both engines resolve `repository@sha256:DIGEST` for the loaded image, using the digest that `podman image inspect --format '{{.Digest}}'` or `docker images --digests` show.

## 3. Environment file

```bash
sudo install -d -o govtic -m 0700 /etc/govtic
install -m 0600 .env.example /etc/govtic/production.env
```

Edit it, never load it with shell `source`, and keep it out of version control. The minimum to set:

| Variable | Value |
| --- | --- |
| `GOVTIC_IMAGE` | Digest from step 2. |
| `CONTAINER_ENGINE` | `podman` or `docker`. |
| `GOVTIC_PUBLIC_URL`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | `https://NAME`, `NAME`, `https://NAME`. |
| `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `POSTGRES_RUNTIME_PASSWORD` | Distinct random values (`openssl rand -base64 48`). |
| `CREDENTIAL_ENCRYPTION_KEYS` | A Fernet key (command in the file). Losing it makes stored integration credentials unreadable; keep it in the recovery custody. |
| `HTTP_BIND`, `HTTP_PORT`, `UPSTREAM_PROXY_CIDR` | See [reverse proxy](#5-reverse-proxy-and-client-addresses). |
| `SMTP_*`, `DEFAULT_FROM_EMAIL`, `TZ` | Institutional relay and time zone. |

Everything else is optional and described in [configuration](../reference/configuration.md). Telemetry stays off until `OTEL_SDK_DISABLED=false` and a collector endpoint are set ([observability](observability.md)).

## 4. Initialize

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/bootstrap.sh
./.venv/bin/python -m deploy.operations preflight
```

Bootstrap refuses an already initialized database. It migrates as the PostgreSQL owner, provisions the least-privilege runtime role used by web and worker, publishes static files, runs `production_check`, and starts web, worker and proxy only after they are healthy. Restarting web never migrates; later versions go through [upgrades](releases.md).

Create the emergency administrator ([commands](../reference/commands.md#emergency-administrator)) and sign in to enroll TOTP. Settings → Getting started then lists the remaining steps: organization profile, units, modules, role assignments, and optional directory sign-in (`LDAP_GROUP_ROLE_MAP`). Built-in roles are described under [access scope](../architecture/README.md#access-scope).

## 5. Reverse proxy and client addresses

The iGovManager `proxy` service (Nginx) serves static files, caches the public portal and applies rate limits. The institutional reverse proxy terminates TLS in front of it and must:

- redirect HTTP to HTTPS;
- forward the public `Host`;
- **overwrite** `X-Forwarded-Proto` with the real scheme (`https`);
- **append** the client address to `X-Forwarded-For`.

```nginx
server {
    listen 443 ssl;
    server_name governanca.example.gov.br;
    # ssl_certificate ...; ssl_certificate_key ...;
    client_max_body_size 257m;
    location / {
        proxy_pass http://127.0.0.1:8084;   # or http://GOVTIC_SERVER_IP:8084
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 90s;
    }
}
```

iGovManager Nginx takes the client address from `X-Forwarded-For` when the connection comes from the Compose subnet (`GOVTIC_SUBNET`) or from `UPSTREAM_PROXY_CIDR`. Its limits, its access log (`client` field) and the `X-Real-IP` used by the login throttle then see each user separately. Django trusts `X-Real-IP` only from `AUTH_TRUSTED_PROXY_CIDRS`, which must equal `GOVTIC_SUBNET`.

| Proxy location | Settings |
| --- | --- |
| Same host | `HTTP_BIND=127.0.0.1` (default). Nothing else is needed. |
| Another server, rootless Podman | `HTTP_BIND=SERVER_IP` and a host firewall rule that admits only the proxy to `HTTP_PORT`. The port forwarder hides the source address, so the firewall is what prevents forged headers. |
| Another server, Docker | As above, plus `UPSTREAM_PROXY_CIDR=PROXY_IP/32`, since Docker keeps the proxy's own address. Docker's published ports bypass ufw/firewalld input rules; filter in the `DOCKER-USER` chain. |

Traffic between the proxy and iGovManager is plain HTTP and must stay on a controlled network. Web and database ports are never published.

Without an institutional proxy, iGovManager Nginx can terminate TLS itself: set `COMPOSE_FILE=compose.yml:compose.tls.yml`, `HTTP_BIND=0.0.0.0`, `HTTP_PORT=80`, `HTTPS_PORT=443`, `TLS_CERT_PATH` and `TLS_KEY_PATH`. Rootless Podman needs `net.ipv4.ip_unprivileged_port_start=80` to publish them.

## 6. Scheduling and backups

Install the systemd user units and enable linger ([scheduling](observability.md#scheduling)). The daily audit check always runs; the minute monitor only with an OTLP collector. Configure an external HTTPS probe of `/account/ready/`.

Backups are off by default (`BACKUP_ENABLED=false`) and recommended for production. To enable them, set `BACKUP_ENABLED=true`, `BACKUP_CONFIG_PATHS` and `BACKUP_DIR`, then enable the monthly drill timer and either `igovmanager-backup.timer` or the enterprise backup platform's trigger. Recovery sets must be copied off the host ([backup and recovery](backup-recovery.md)). Upgrades capture a rollback set in `BACKUP_DIR` either way.

## 7. Homologation

Homologation uses this same runbook on its own VM with:

- its own DNS name, certificate, env file and secrets (never production's);
- `OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=homologation` when telemetry is on;
- no production data unless the institution's data policy allows it; `ACCEPTANCE_MODE` and the [testbed](../development/testbed.md) are never used for homologation.

Accept the release in homologation, then deploy the **same `GOVTIC_IMAGE` digest** to production. Later releases follow [upgrades](releases.md) in homologation first.

## 8. Go-live checklist

Run from the users' network:

- [ ] `preflight` passes and `podman ps`/`docker ps` shows web, worker and postgres healthy.
- [ ] The certificate is valid, `http://` redirects to `https://`, and there is no redirect loop.
- [ ] Sign-in with TOTP works, and a form saves (CSRF) without errors.
- [ ] `manage.py sendtestemail ADDRESS` delivers (run it through `exec web`, like `bootstrap_admin`).
- [ ] Two users on different machines show different `client` addresses in `logs proxy`.
- [ ] `HTTP_PORT` is unreachable from any host other than the reverse proxy.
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

Private media defaults to the `private_media` volume. To use an S3-compatible store such as RustFS, create a private versioned bucket and a key limited to it, then set the `MEDIA_S3_*` variables; for a private CA, set `MEDIA_S3_CA_BUNDLE` and add `compose.s3-ca.yml` to `COMPOSE_FILE`. `production_check` verifies that the bucket is reachable. To migrate an existing installation, stop web and worker, copy the files, and restart with the new configuration:

```bash
podman compose run --rm --no-deps -T --entrypoint tar web -C /app/private-media -cf - . > media.tar
mkdir media && tar -C media -xf media.tar
aws s3 sync media/ s3://BUCKET/ --endpoint-url https://rustfs.example.gov.br
```
