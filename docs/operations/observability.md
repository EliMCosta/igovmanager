# Observability and scheduling

[Index](README.md) · [Documentation](../README.md)

## Observability

Web, worker, and operations export traces, metrics, and logs through verified-TLS OTLP HTTP/protobuf. Set `OTEL_SDK_DISABLED=false`, `OTEL_EXPORTER_OTLP_ENDPOINT`, authentication headers through `OTEL_EXPORTER_OTLP_HEADERS`, and `OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=production`. Signal-specific endpoints are supported. For a custom CA, mount the PEM into web/worker/maintenance and set `OTEL_EXPORTER_OTLP_CERTIFICATE`; the host monitor also needs a readable CA path.

Defaults are parent-based 10% sampling and 60-second metric export. Exporters initialize after Gunicorn fork, with bounded queues and a three-second timeout. Collector outages do not block requests; full queues may drop messages. Suggested backend retention is 30 days; business audit remains in PostgreSQL without automatic deletion.

JSON logs contain source location, level, exception type, and request/trace/span/job/release IDs. Free-text messages, arguments, stack traces, and exception messages are omitted to protect documents and credentials. Traces remove full URLs, SQL, bodies, headers, and free-form events. Correlate IDs and source locations with the restricted queue/audit interface rather than expanding sensitive production logging. A failed job's sanitized error text is on its page in the queue (`/manage/operation/queue/`, filter by the logged `job_id`), which also offers retry; dead jobs additionally open a task for the operations owners.

Import `deploy/observability/dashboard.json` into Grafana with a Prometheus source receiving OTLP. `deploy/observability/alerts.yml` assumes Prometheus-normalized OTLP names; verify actual backend names and production scoping. Other backends need equivalent signals and thresholds. These files do not provision a local backend.

Assign operational owners and alert recipients, configure an HTTPS probe outside the GovTIC host, and verify alert delivery. The local monitor cannot detect loss of its own host. Alerts cover availability/missing telemetry, errors above 1%, p95 above 1s, worker inactivity over 900s (coordinate with `JOB_LOCK_TIMEOUT_SECONDS`), late/dead jobs, backups older than 24h, audit/repository/drill failures, free space below 15%, and certificates expiring within 14 days.


## Scheduling

Supplied systemd units are user units run by the container-owning account. Adjust `WorkingDirectory`, `ExecStart`, and `GOVTIC_ENV_FILE` when needed, and enable user-manager linger (`loginctl enable-linger ACCOUNT`); the enterprise backup pre-process reaches the backup unit through that user manager.

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now govtic-audit.timer govtic-drill.timer govtic-monitor.timer
systemctl --user list-timers 'govtic-*'
```

Backups are scheduled by the enterprise backup platform through `govtic-operation@backup.service` (see [backup and recovery](backup-recovery.md#enterprise-backup-requirements)). Timers use the host timezone: daily audit at 05:00, isolated restore on day 1 at 06:00, and monitoring every minute. Calendar timers are persistent. All maintenance shares `~/.local/state/govtic/maintenance.lock`; do not operate the same host through independent accounts. Overlaps fail explicitly and must be rescheduled. Monitor exit codes and `journalctl --user -u 'govtic-operation@*'`.

## Recurring work and action execution

See [Flexible execution](../workflows/flexible-execution.md) for endpoints, authorization, calendar semantics, job metrics, failure recovery and migration safeguards.
