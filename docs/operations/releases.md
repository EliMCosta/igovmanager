# Upgrades and releases

[Index](README.md) · [Documentation](../README.md)

## Upgrades and rollback

Complete an [isolated restore drill](backup-recovery.md#isolated-restore-drills) before accepting a release.

```bash
export GOVTIC_ENV_FILE=/etc/govtic/production.env
./deploy/upgrade.sh REGISTRY/govtic@sha256:CANDIDATE_DIGEST
CONFIRM_RESTORE=govtic ./deploy/rollback.sh
```

Upgrade validates the candidate, captures a local rollback set under `BACKUP_DIR/rollback` with writers stopped, records previous/candidate images and the set path, migrates once, recreates containers, and checks image IDs before reopening the proxy. Failures remain in maintenance. Rollback restores both the previous image and the rollback set with explicit confirmation; it does not reverse migrations. The selected image is persisted to the environment file. Avoid stale shell `GOVTIC_IMAGE` overrides. Preserve the local `localhost/govtic-rollback-PROJECT:previous` tag and recoverable registry digest; do not prune images still required by retained backups.

Recovery sets from before the split worker migration start the legacy `worker` with direct PostgreSQL. If manually recreating those services after a rollback, keep PostgreSQL running, enable the `legacy` Compose profile, and target only `web worker proxy` with `up -d --no-deps`. Set `POSTGRES_POOL_HOST=postgres`, `POSTGRES_POOL_PORT=5432`, and `PGBOUNCER_ENABLED=false` for that invocation and include the deployed Compose overlays.

Releases from 2026-09-24, and again from 2026-10-20, ship a consolidated migration history. A database migrated with an earlier release cannot be upgraded in place: `upgrade` stops before any backup or migration with "Fresh install required". Install on an empty database with `deploy/bootstrap.sh` and recreate the data; the earlier releases held only synthetic data.

Regional defaults are neutral: `TZ` defaults to `UTC` (it was `America/Sao_Paulo`), and a new installation leaves the organization currency unset until an administrator picks it in the organization profile; amounts show as plain numbers meanwhile. Set `TZ` in the environment file if a deployment relied on the old default. Existing organization settings keep their currency.

For PostgreSQL major upgrades, create another project and empty volume, then use `restore SET_PATH --allow-major-upgrade`; downgrade is refused. Revalidate extensions, permissions, data, and performance before switching traffic. Never attach the new major image to the old physical volume.

## Bundled SCF 2026.3 catalog, financial roles, and session lifetime

- **Bundled SCF 2026.3 catalog and retired uploads (`compliance.0005`–`0010`):** `migrate` installs the built-in SCF 2026.3 control catalog, assessment objectives, and risk/threat reference catalogs while preserving existing catalog releases, baselines, assessments, and institutional links. Web and API SCF CSV upload and confirmation routes are retired; read-only import history remains, and any queued legacy catalog jobs drain without mutating catalogs.
- **Separated financial roles and budget exceptions (`core.0005`, `governance.0008`):** `BUDGET_MANAGER` is renamed to **Budget manager** without ledger write permissions, and `FINANCIAL_EXECUTOR` (commitments and obligations) and `PAYMENT_OFFICER` (payments) are added with default segregation incompatibilities (`PAYMENT_OFFICER` versus `FINANCIAL_EXECUTOR`, and `PAYMENT_OFFICER` versus `CONTRACT_INSPECTOR`). Resolve any custom role using those two reserved codes before upgrading, and assign the new roles explicitly per unit afterward ([financial permissions](../financial-permissions.md)).
- **Browser session lifetime:** browser sessions expire after 30 minutes of inactivity and at most eight hours after login ([browser sessions](../architecture/security.md#browser-sessions)). Existing browser sessions created before this policy lack the server lifetime timestamps and require signing in again once after upgrading.

## Systemd unit-name migration

The iGovManager rename changes the supplied user units to `igovmanager-audit.timer`, `igovmanager-backup.timer`, `igovmanager-drill.timer`, `igovmanager-monitor.timer`, `igovmanager-monitor.service` and `igovmanager-operation@.service`. Timer schedules and maintenance behavior are unchanged.

Before installing them on an existing host, record which former `govtic-*` timers are enabled or active with `systemctl --user list-unit-files 'govtic-*'` and `systemctl --user list-timers --all 'govtic-*'`. Wait for any running maintenance operation to finish, then disable the installed old timers with `systemctl --user disable --now TIMER_NAME`. Copy the new units from `deploy/systemd/` and transfer any local overrides to their corresponding new unit names, including overrides for individual operation instances.

Run `systemctl --user daemon-reload`, then enable only the replacement timers whose predecessors were enabled. Change enterprise backup triggers to `igovmanager-operation@backup.service` and external monitoring references to the new unit names. Remove the old unit files only after their replacements have been verified, and reload the user manager again. Do not leave both sets of timers enabled.

The existing checkout and environment-file paths in the supplied units remain valid for installed hosts; adjust `WorkingDirectory`, `ExecStart` and `GOVTIC_ENV_FILE` together if using another location. The Compose project name, volumes, database identities, environment-variable names, backup-format identifiers, BPMN namespaces and process classification codes retain their compatibility contracts. Renaming the product does not move or recreate stored data.


## Client addresses, loopback port and fixed subnet

From 2026-10-20, update the environment file before upgrading, from the [reverse proxy table](deployment.md#5-reverse-proxy-and-client-addresses):

- The HTTP port is published on `HTTP_BIND`, `127.0.0.1` by default. A reverse proxy on another server needs `HTTP_BIND=SERVER_IP`, and the TLS overlay `HTTP_BIND=0.0.0.0`; without it they stop reaching iGovManager.
- Set `GOVTIC_SUBNET`, `AUTH_TRUSTED_PROXY_CIDRS` (the same value) and, with Docker and a remote proxy, `UPSTREAM_PROXY_CIDR`.

Compose keeps an existing network, so the fixed subnet applies only once the network is recreated. Until then Nginx and Django do not recognise their peers and every user shares one login-throttle limit. After the upgrade, in a maintenance window (volumes are kept):

```bash
podman compose --env-file /etc/govtic/production.env -f compose.yml down
podman compose --env-file /etc/govtic/production.env -f compose.yml up -d
podman network inspect govtic_default | grep -i subnet   # must show GOVTIC_SUBNET
```

Add `-f compose.tls.yml` with the TLS overlay; use `docker compose` (with `LOG_DRIVER=json-file` set in `/etc/govtic/production.env`) and `docker network inspect` with Docker. Then check that the `client` field of the proxy access log shows user addresses.

## MCP access on by default

From 2026-10-20, MCP access is on by default, and migration `core.0004` turns it on once in existing installations, recording the change in the audit trail. An installation where an administrator had switched it off keeps it off. Keys stay personal, expire, and are read-only unless **Allow changes** is ticked. An administrator who does not want assistants connecting turns it off again in **Settings → API and MCP access** after upgrading.

## Read inheritance and one read rule per page

From 2026-09-26, an assignment at a unit also reads every unit below it; other actions still need an assignment at the unit itself or a global one. Before upgrading, review assignments made at units that have subordinate units, because they gain read access to the whole subtree. List them in the Django shell with `RoleAssignment.objects.filter(unit__children__isnull=False).distinct()`.

List pages of modules the user cannot read now answer 403 instead of an empty list, and the menu hides them. Administrator and superuser accounts without business roles are included. The JSON API is unchanged and still answers with an empty list.

## Credential rotation and production release

Rotate runtime passwords in maintenance: update protected configuration, run `python -m deploy.provision_database` through maintenance, recreate web/worker, and run preflight. Existing owner passwords must be changed in PostgreSQL as well as configuration; updating `POSTGRES_PASSWORD` alone does not alter an initialized cluster. Update recovery custody and create a fresh backup after rotation. Rotate OTLP tokens through their providers, validate connectivity, and then revoke old tokens. Changing `DJANGO_SECRET_KEY` invalidates sessions and requires login/TOTP again, and changes the keyed digests the audit trail keeps of process instance data once (the hash chain is unaffected). Do not expose credentials in logged commands.

Before release, run `deploy/release_check.sh`, PostgreSQL tests, and a representative-volume restore drill. Verify HTTPS/hosts/CSRF, least privilege, recoverable sets in the backup platform, timers, backend telemetry, an external probe, and delivered alerts. Record RPO/RTO and upgrade/rollback evidence. Local test success alone does not approve production: real endpoints, certificates, alert recipients, and data require operator validation.

## API paths mirror the pages

Each API collection now lives at the path of its management pages, or within the module of the page that edits it. Acquisition pages move from `/manage/acquisition-catalogs/` and `/manage/acquisition-items/` to `/manage/portfolio/acquisition-catalogs/` and `/manage/portfolio/acquisition-items/`, matching their Portfolio menu group; stored notification links are rewritten by migration `core.0028`. There are no redirects or compatibility aliases: the previous paths return 404, including write endpoints. Django route names, actions, payloads, and JSON format suffixes are unchanged. Update API clients in the same maintenance window as the web and worker images.

Paths below are relative to `/api/v1/`; the planning cycle collection moves from `management/planning/` itself.

| Previous path | Current path |
| --- | --- |
| `governance/guiding-documents/institutional-targets/` | `governance/guiding-documents/goals/` |
| `governance/guiding-documents/institutional-themes/` | `governance/guiding-documents/themes/` |
| `management/acquisition-catalog-items/` | `portfolio/acquisition-catalogs/items/` |
| `management/acquisition-catalogs/` | `portfolio/acquisition-catalogs/` |
| `management/acquisition-classifications/` | `portfolio/acquisition-catalogs/classifications/` |
| `management/acquisition-compatibilities/` | `portfolio/acquisition-items/compatibilities/` |
| `management/acquisition-items/` | `portfolio/acquisition-items/` |
| `management/acquisition-profiles/` | `portfolio/acquisition-catalogs/profiles/` |
| `management/acquisition-versions/` | `portfolio/acquisition-catalogs/versions/` |
| `management/compliance/audit-diligence-documents/` | `management/compliance/diligence-documents/` |
| `management/compliance/audit-diligence-extensions/` | `management/compliance/diligence-extensions/` |
| `management/compliance/audit-diligence-responses/` | `management/compliance/diligence-responses/` |
| `management/compliance/audit-diligences/` | `management/compliance/diligences/` |
| `management/compliance/catalogs/` | `management/compliance/catalog/` |
| `management/compliance/finding-actions/` | `management/compliance/actions/` |
| `management/continuity/plans/` | `management/continuity/` |
| `management/deployment-states/` | `management/releases/deployment-states/` |
| `management/deployment-targets/` | `management/releases/targets/` |
| `management/finance/direct-entries/` | `management/finance/entries/` |
| `management/grc-report-profiles/` | `management/report-profiles/` |
| `management/planning/` | `management/planning/cycles/` |
| `management/planning/foundation-revisions/` | `management/planning/base/` |
| `management/planning/periods/` | `management/planning/monitoring/` |
| `management/planning/plan-revisions/` | `management/planning/revisions/` |
| `management/release-deliveries/` | `management/releases/deliveries/` |
| `management/release-executions/` | `management/releases/executions/` |
| `management/release-executors/` | `management/releases/executors/` |
| `management/release-items/` | `management/releases/items/` |
| `management/release-stage-items/` | `management/releases/stage-items/` |
| `management/release-stages/` | `management/releases/stages/` |
| `management/risk-policies/` | `management/risks/policies/` |
| `management/risk-programs/` | `management/risks/program/` |
| `management/risk-referrals/` | `management/referrals/` |
| `management/supplier-evaluations/` | `management/suppliers/assessments/` |
| `management/technical-documents/` | `management/releases/documents/` |
| `management/topology/nodes/` | `management/topology/inventory/` |
| `management/version-dependencies/` | `management/releases/dependencies/` |
| `management/version-projects/` | `management/releases/projects/` |
| `management/versions/` | `management/releases/versions/` |
| `portfolio/consolidated-management/` | `portfolio/portfolio-management/` |
| `portfolio/contract-assignments/` | `portfolio/contracts/responsible-people/` |
| `portfolio/contract-obligations/` | `portfolio/contracts/obligations/` |
| `portfolio/contract-performance-reviews/` | `portfolio/contracts/performance-reviews/` |
| `portfolio/financial-entries/` | `portfolio/contracts/financial-entries/` |
| `portfolio/instruments/` | `portfolio/contracts/instruments/` |
| `portfolio/management-portfolios/` | `portfolio/portfolio-management/portfolio/` |
| `portfolio/project-programs/` | `portfolio/portfolio-management/program/` |
| `settings/capabilities/` | `settings/roles/capabilities/` |
| `settings/integrations/connections/` | `settings/integrations/glpi/` |
| `settings/positions/` | `settings/units/positions/` |

## English URL and API cutover

This section records the historical route cutover for upgrades from older installations. Use [current API discovery](../reference/api.md) and [URL registration](../../config/urls.py) for the current contract.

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

Account/organization language preferences, Portuguese and Spanish translations, record UUIDs, stored enum codes, and existing user slugs are preserved. Audit entries, snapshots, and user-authored URLs preserve history. Targeted data migrations update selected internal notification/task links for later navigation moves, preserving external URLs and query/fragment components. Do not assume every historical URL has been rewritten. New links use named English routes. Rebuild assets and compile catalogs before collecting static files. Verify authentication, scoped reads/writes, downloads, health probes, and callbacks before reopening traffic.

## Flow templates removed

Configurable flows (flow templates and their runs) are gone: procurements and contract renewals run only as organizational processes, the default process of their kind ([flows of records](../workflows/record-flows.md)). Migration `work.0025` first cancels each running flow as **Cancel** did (its open steps are cancelled, a renewal it marked on its contract is unmarked, and the audit records `FLOW_CANCELLED`), then drops the flow template and flow run tables with their rows; the tasks of their steps stay as ordinary tasks. Their flow notifications lead to the record, calendar links to the new address, start alerts already sent for the same deadline are not repeated, and queued `Flow maintenance` jobs are closed. Start the flow again from the record. `FLOW_ENGINE`, `migrate_flow_templates` and the daily `Flow maintenance` job no longer exist; **Settings → Configurable flows** is gone, and the institutional calendar is under **Settings → Institutional calendar**. After `migrate`, an installation whose root unit has a head gets the built-in **Procurement** and **Contract renewal** processes (owned by that head); otherwise they are created when a root unit gets its head. Review their generic steps and adapt them on each process page. A built-in process always runs for its kind and is never retired (migration `governance.0107` marks the ones already installed); another process may become the kind's default.

