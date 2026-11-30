# ADR 0005: PgBouncer, split PostgreSQL worker pools, and private media offload

- Status: Accepted
- Date: 2026-11-30

## Context

ADR 0001 and ADR 0002 chose a PostgreSQL-only deployment with a single `runworker` process and application-streamed media downloads. Under sustained multi-user traffic and large workloads (WeasyPrint PDF reports, 25–300 MiB SCF/acquisition spreadsheets, GLPI synchronization, and periodic reconciliation), three structural bottlenecks emerged:

1. **Head-of-line blocking in the single worker:** Long-running PDF/import/reconciliation jobs block interactive notifications, BPMS token signals, and GLPI webhooks for minutes, and stall periodic scheduling and stale-lease recovery.
2. **PostgreSQL backend memory & connection fan-out:** Gunicorn threads (`workers × threads`) plus workers open persistent PostgreSQL backends even while idle or waiting on HTTP/WeasyPrint I/O.
3. **Private media streaming through Gunicorn:** Streaming large attachments, CSV catalogs, and database-stored export `BinaryField` blobs through Python threads consumes worker concurrency and doubles I/O.

We explicitly retain PostgreSQL as the sole stateful datastore (no Redis, Valkey, RabbitMQ, or external search daemon).

## Decision

1. **Split PostgreSQL worker pools and dedicated scheduler:**
   - Partition `BackgroundJob` rows into `realtime` (notifications, BPMS steps/timers/HTTP, webhooks, alerts, releases) and `heavy` (exports, PDF reports, bulk imports, SCF installation, GLPI sync, full task reconciliation, purges) via a partial-indexed `queue` column.
   - Run separate compose services: `worker-realtime` (`runworker --queues realtime --concurrency 4 --no-scheduler`), `worker-heavy` (`runworker --queues heavy --concurrency 1 --max-jobs 50 --no-scheduler`), and `scheduler` (`runscheduler`).
   - Wake idle workers immediately with PostgreSQL `LISTEN`/`NOTIFY` (`govtic_jobs_<queue>`) over a dedicated direct connection, falling back to bounded polling when unavailable.
   - Renew active job leases via a background heartbeat thread (`BackgroundJob.heartbeat_at`) so long `heavy` jobs never trigger false stale-lock recovery.
2. **Transaction-mode connection pooling with PgBouncer:**
   - Place `pgbouncer` (`pool_mode = transaction`, persistent client connections `CONN_MAX_AGE = 60` + `CONN_HEALTH_CHECKS = True`, and `DISABLE_SERVER_SIDE_CURSORS = True`) between `web`/`worker-*`/`scheduler` and `postgres`, while keeping `maintenance` migrations and `LISTEN` sockets on the direct `postgres` host. Database provisioning sets `jit=off` for the runtime role in the application database, including upgrades that retain the running PostgreSQL container.
   - Use transactional database leases for GLPI synchronization. GLPI reconciliation uses a session advisory lock on a direct PostgreSQL connection so a killed sender releases the lock and its durable decision can be read back immediately.
3. **Private media offload and file-backed exports:**
   - Bootstrap, backup, upgrade, and restore prepare the mounted local media root for the runtime user and create the export directory if needed. The export directory keeps Podman from reassigning the root owner when Nginx mounts a fresh volume.
   - Enable Nginx internal `X-Accel-Redirect` with `MEDIA_X_ACCEL_PREFIX=/_protected_media` after confirming the proxy can traverse and read the mounted private media volume with GID `101`. Authorized local files stream through Django by default, including on retained volumes restored under older permissions. Browser-reachable S3 can also opt in to presigned URLs when the response needs no CSP sandbox.
   - Store newly generated `ExportRequest` payloads in private media storage (`ExportRequest.file`) instead of `bytea` database rows.

## Consequences

- Interactive notifications and BPMS transitions execute in sub-second latency even while heavy reports and imports run.
- PostgreSQL backend counts stay bounded by PgBouncer's transaction pool regardless of Gunicorn thread concurrency.
- Offloaded private downloads release Gunicorn worker threads immediately while preserving Django authorization checks and security headers.
- Every new migration and privilege provisioning step still runs directly against `postgres` via `maintenance`.
