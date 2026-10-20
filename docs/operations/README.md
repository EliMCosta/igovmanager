# Operations

[Documentation index](../README.md)

Follow this order for a new deployment:

1. [Production deployment](deployment.md): host, ingress, initialization, and capacity assumptions.
2. [Configuration](../reference/configuration.md) and [security model](../architecture/security.md): credentials and trust boundaries.
3. [Observability and scheduling](observability.md): health, telemetry, alerts, and maintenance timers.
4. [Backup and recovery](backup-recovery.md): recovery sets, enterprise backup integration, restoration, and isolated drills.
5. [Upgrades and releases](releases.md): validation, migration, rollback, and credential rotation.
6. [Troubleshooting](troubleshooting.md): diagnostic checks and recovery paths.

Production runs on Podman (rootless, with podman-compose) or Docker Engine with the Compose plugin: PostgreSQL, separate web/worker processes, and Nginx. LDAP, SMTP, OTLP collection, and backup storage are external services. [Acceptance](../development/acceptance.md) is a separate local environment with public fixture credentials.

Run host commands from the checkout under the container-owning account, with consistent project/overlays and a protected environment file. Perform backups, restores, upgrades, and drills in the intended maintenance window and retain recovery evidence. Local test or image-build success does not establish production readiness.
