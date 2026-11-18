# Architecture

[Documentation index](../README.md)

Read this overview first, then [glossary](glossary.md), [user stories](user-stories.md), [data model](data-model.md), [data flow](data-flow.md), and [security](security.md). Continue with [workflows](../workflows/README.md) for transitions and [ADRs](../adr/README.md) for architectural decisions.

## Overview

iGovManager is a modular Django monolith. The same image runs two independent processes: the web server and asynchronous worker. PostgreSQL is the production source of truth. Nginx runs as a separate Compose service, serves static assets, and caches only public portal responses. It receives HTTP from a corporate TLS terminator or terminates HTTPS itself with the optional TLS overlay. Its connection to Django/Gunicorn uses HTTP in both cases.

```mermaid
flowchart LR
    U[Users and API clients] --> E[HTTPS entry point]
    E --> N[iGovManager Nginx]
    N -->|HTTP port 8000| W[Django / Gunicorn web]
    W --> P[(PostgreSQL)]
    K[Django worker] --> P
    K --> G[GLPI]
    G -->|HTTPS / HMAC webhook| E
    W --> L[LDAP]
    K --> M[SMTP]
```

There is no external broker: jobs, attempts, locks, and results live in PostgreSQL. See [user stories](user-stories.md), [data model](data-model.md), [data flow](data-flow.md), and [workflows](../workflows/README.md).

## Deployment and network boundaries

The HTTPS entry point above is either the corporate reverse proxy or the iGovManager Nginx itself. It is a logical boundary, not an additional required service.

| Deployment | Request path | Compose files and certificate owner |
| --- | --- | --- |
| Corporate TLS termination | Client → HTTPS corporate proxy → HTTP iGovManager Nginx → HTTP Gunicorn. | `compose.yml`; the corporate proxy holds the certificate. |
| Local TLS termination | Client → HTTPS iGovManager Nginx → HTTP Gunicorn. | `compose.yml:compose.tls.yml`; the certificate and key are mounted into `proxy`. |

The corporate option fits installations that already centralize certificates and routing. Keep the application Nginx service for static files, cache, and route policies; it can remain in the same Compose project as the application.

`compose.yml` runs `proxy`, `web`, `worker`, and `postgres`, plus an `operations` profile containing `maintenance` for administrative commands. Only `proxy` publishes host ports. Its HTTP mapping defaults to `127.0.0.1:8084` → container `8080` (`HTTP_BIND` and `HTTP_PORT`); the TLS overlay adds host `443` → container `8443` (`HTTPS_PORT`) and redirects the HTTP listener to HTTPS (`HTTP_BIND=0.0.0.0` and `HTTP_PORT=80`). Gunicorn listens on `8000` and PostgreSQL on `5432` within the Compose network, without published host ports.

With corporate termination on the same host, `HTTP_BIND=127.0.0.1` restricts the port to loopback; when the corporate proxy is on another server, set `HTTP_BIND` to the server address and restrict `HTTP_PORT` to the corporate proxy through host/network firewall controls. This HTTP hop carries unencrypted application traffic and requires a controlled server network. The corporate proxy must preserve the public host and set trustworthy forwarding headers; Django still uses secure session/CSRF cookies because the original client connection is HTTPS.

The supplied Nginx configuration preserves `X-Forwarded-Proto: https` and restores the client address from the reverse proxy's `X-Forwarded-For` (peers in `GOVTIC_SUBNET` or `UPSTREAM_PROXY_CIDR`), so request limits and the `X-Real-IP` used by authentication throttling apply per user. `AUTH_TRUSTED_PROXY_CIDRS` controls the application's use of `X-Real-IP`; it does not authenticate `X-Forwarded-Proto`. See [reverse proxy](../operations/deployment.md#5-reverse-proxy-and-client-addresses) for configuration and validation.

## Modules and interfaces

| Module | Responsibility |
| --- | --- |
| `config` | Django settings, URLs, WSGI, and ASGI. |
| `core` | Organization settings, organizational units, RBAC, LDAP/local authentication, audit, notifications, and jobs. |
| `governance` | Services, guiding documents, IT strategic and tactical planning, institutional and ICT objectives, decisions, risks, indicators, changes, continuity, suppliers, contracts, topology, publication, imports, and exports. |
| `compliance` | SCF catalog, programs, baselines, controls, campaigns, assessments, evidence, findings, external audits, diligences, and reports. |
| `work` | Projects, teams, manual and derived tasks, role/capability task pools, collaboration, and planning execution links. |
| `integrations` | GLPI 10/11 clients, webhooks, mappings, synchronization, and conflict reconciliation. |
| `templates`, `static` | Public and management interfaces with compiled Tailwind CSS and locally bundled HTMX/Cytoscape. |

The public portal uses `/`, `/services/`, `/processes/`, `/suppliers/`, `/contracts/`, `/guiding-documents/`, `/governance/<slug>/`, and `/planning/`. Published services, processes, suppliers and contracts are also available as open data at `/open-data/<list>.csv` and `.json`, and `/accessibility/` describes the e-MAG shortcuts present on every public page (1 content, 2 menu, 4 footer, and 3 search on pages with a search box). The header and footer show the organization name and logo from the settings (the management shell and sign-in pages too; the logo is served publicly at `/organization-logo/`, and without one the mark is the name's initial), and the footer links the access to information service and the ombudsman when their addresses are configured. Public indicator routes are registered but disabled by the application and proxy. The restricted area starts at `/manage/`, redirecting to Tasks at `/manage/tasks/`. Modules follow the Governance, Management, Portfolio, Operation, and Settings groups under `/manage/<group>/`; Compliance programs are at `/manage/management/compliance/programs/`; projects and tasks at `/manage/portfolio/projects/` and `/manage/tasks/`. Authentication and health endpoints use `/account/`. The authenticated, paginated API mirrors the page paths under `/api/v1/`: a resource with its own pages uses the same path as under `/manage/`, and a record edited inside another page lives within that page's module; global tasks use `/api/v1/tasks/`, and integration configuration uses `/api/v1/settings/integrations/`. Its root is a complete collection index, with schema and Swagger at `schema/` and `docs/`. GLPI webhooks use `/api/v1/integrations/glpi/<connection_id>/webhook` and subscription-specific routes. Publication payloads and the open data carry choice values (status, service type, criticality, lifecycle) as codes; the pages and the contracts CSV render them as labels in the reader's language, and an older snapshot that stored a label still reads the same.

English is the source language and all fixed paths are English in every locale. Portuguese and Spanish remain interface translations. Account, cookie, browser, and organization preferences resolve the response language, with English as the final fallback.

## Source organization and maintenance

Production apps do not import test support. Automated suites, browser scenarios, scan runners,
workload profiles, and disposable provisioning live under `tests/`; only test settings register
its support app. Deployment definitions remain in `deploy/` and the root Compose files.

Governance retains its public model facade while topology, publication, and import/export models
live in focused sibling modules. Compliance catalog/import views share presentation helpers with
the remaining views. These boundaries preserve application labels, schema history, and URL names.

Module dependencies follow [ADR 0001](../adr/0001-modular-django-postgresql-monolith.md):
`core` does not import domain apps except from its app-shell modules, and domain-to-domain edges
are pinned by `tests/architecture/test_structure.py`. Job handlers register by defining a
`jobs` module in their app; the worker discovers them automatically.

New domain areas inside an app use flat, prefixed sibling modules (`<area>_models.py`,
`<area>_views.py`, `<area>_api.py`, `<area>_forms.py`) with business logic in the app's
existing service layout (`services/<area>.py` in governance and compliance,
`<area>_services.py` in work). New models are re-exported from the app's `models.py` facade. Older
governance areas under `management_views/` stay where they are; move them only when a change
already touches them.

Implementation proposals belong in separately identified plans or ADRs. The historical [UI redesign proposal](../archive/ui-ux-redesign-plan.md) is not a current architecture specification.

## Domain and persistence

Most entities use UUIDs. Audit events, import rows, and webhook deliveries use sequential identifiers where arrival ordering matters.

| Area | Entities and guarantees |
| --- | --- |
| Access | `OrganizationUnit`, `AccessRole`, `Capability`, and `RoleAssignment`; global or unit-scoped capability assignments. |
| Catalog | Services, products, applications, configuration items, suppliers, and contracts; signals maintain canonical topology nodes. |
| Contracts | Instruments, assignments, obligations, financial entries, and monthly performance reviews; current value and term derive from instruments. |
| Guiding documents | Document revisions preserve source, hash, validity, and approval. Institutional plans version mission, vision, values, themes, objectives, and annual indicator targets without SCF; other document types require controls from the same SCF catalog. |
| Governance | ICT objectives, decisions, risks, and indicators with organizational scope, owners, deadlines, and evidence. Institutional objectives can be indicator scopes and reuse measurement workflows. |
| Planning | `PlanningCycle` provides stable identity. Foundation and plan revisions preserve institutional document → institutional objective → ICT objective → goal → action → need alignment, lineage, semantic hashes, approved snapshots, decisions, artifacts, and monitoring periods. Consolidated cycles have one plan; separate cycles require an IT strategic plan and IT tactical plans with validated precedence and validity. IT strategic objectives expose key results; institutional objectives carry annual indicator targets. Work projects may declare a primary institutional objective. |
| Changes | GLPI references with immutable impact, risk, conflicting windows, and decision snapshots. |
| Continuity | Service/process plans with strategy, approval, review, and RTO/RPO exercises. |
| Suppliers | Periodic quality, timeliness, support, compliance, and improvement assessments. |
| Reference data | Units, responsible people, roles, and configurable lists populate selection fields. |
| Compliance | Versioned SCF catalog, programs/baselines, independent assessment review, private evidence, findings, diligences, and reports. |
| Work | Projects, membership, personal/project tasks, eligible pools, and derived responsibilities reconciled with source modules. |
| Topology | Canonical `TopologyEdge` and derived `TopologyReachability`; cycles and invalid type combinations are rejected. |
| Publication | Editorial `Publication` and immutable public `PublishedSnapshot`; drafts never feed the portal. |
| Integration | `ExternalMapping` preserves local/GLPI identity, baselines, and conflicts; deliveries are deduplicated through `WebhookEvent`. |
| Asynchronous processing | `BackgroundJob` stores priority, status, attempts, lock, result, and idempotency key. |
| Audit | SHA-256 chained `AuditEvent`, protected against modification/deletion by PostgreSQL controls. |

## Access scope

Protected built-in roles include `ADMIN`, `GOVERNANCE_MANAGER`, `COMPLIANCE_MANAGER`, `COMPLIANCE_EXECUTOR`, `SERVICE_ARCHITECT`, `CONTRACT_MANAGER`, `CONTRACT_INSPECTOR`, `PROJECT_MANAGER`, `BUDGET_MANAGER`, `FINANCIAL_EXECUTOR`, `PAYMENT_OFFICER`, `EDITOR`, `PUBLISHER`, `AUDITOR`, and `VIEWER`. `PROJECT_MANAGER` manages projects, programs, management portfolios and tasks; `BUDGET_MANAGER` manages appropriations and projections without ledger writes, while `FINANCIAL_EXECUTOR` and `PAYMENT_OFFICER` separate commitments/obligations from payments ([financial permissions](../financial-permissions.md)); `COMPLIANCE_EXECUTOR` is the compliance first line: it runs the assessments assigned to it (`compliance.programs.execute`) without the program and campaign administration held by `GOVERNANCE_MANAGER`; the other business roles participate in tasks (read, create, execute, claim) without managing them, and `VIEWER` reads. Custom roles compose protected capabilities. Incompatible role combinations (including audit versus compliance management or compliance execution, and `PAYMENT_OFFICER` versus `FINANCIAL_EXECUTOR` or `CONTRACT_INSPECTOR`) are rejected.

Assignments without a unit are global. Unit-scoped assignments follow the capability's unit-scope rules. Read and write scopes are calculated separately: read access in one unit must not extend write authority assigned elsewhere. Administration of configuration does not itself grant business workflow permissions.

Editorial submission and approval must be performed by different people. Suppliers, institutional pages, imports, integrations, and audit operations without their own unit require the corresponding global capabilities.

Guiding documents distinguish management and review capabilities. Planning adds manage, contribute, approve, and monitor operations. Institutional cycles require global drafting/decision scope; partial cycles require coverage of all selected units. Contributors must belong to the formal cycle team and operate only within their authorized unit. Restricted content is limited to the formal team, designated decision recorders, and authorized administrators.

## Asynchronous processing

The worker runs `manage.py runworker`:

1. Every minute it checks scheduling for contracts, documents, planning, work, compliance, reconciliation, and GLPI. Daily/window keys and PostgreSQL advisory locks prevent duplicate scheduling.
2. It recovers jobs with expired locks.
3. It claims ready jobs transactionally using `SELECT ... FOR UPDATE` and PostgreSQL `SKIP LOCKED`.
4. It executes the registered handler and persists the result.
5. Failures receive exponential backoff from 30 seconds to one hour; exhausted jobs become `DEAD`.

Unique keys deduplicate periodic scheduling, notifications, imports, exports, planning PDFs, and webhook deliveries. Authorized global administrators can explicitly retry dead jobs. Handlers must tolerate repeated execution.

## IT strategic and tactical planning

The versioned common foundation contains preparation, diagnosis, campaigns, and the needs inventory. Preparation selects approved, valid institutional plan revisions; only their objectives may align needs and ICT objectives. Plans have independent document revisions.

Approval freezes three projections of one snapshot: full `restricted`, `internal` without restricted items, and `public` containing only explicitly public items with omission markers. SHA-256 verifies the exact snapshot; semantic hashes independent of revision IDs determine which approvals can carry forward during annual revision.

Formal gates are the work plan, consolidated inventory, and final draft. Accepted needs require justification and an institutional objective. Every ICT objective derives from institutional objectives and retains an indicator and measurable outcome. Actions cover accepted needs sharing an institutional objective with their ICT objective.

Each decision identifies a governing body, a recorder other than the submitter, opinion, date, reference, and safe PDF minutes or URL. Approved revisions and decisions are immutable. In separate-plan mode, tactical plan submission requires an approved strategic plan revision covering its validity period. Changed strategic plan content invalidates dependent tactical plan approval; semantically identical revisions that pass the submission checks carry the decisions with audited lineage, including a tactical draft realigned with a carried strategic revision. New institutional plan revisions preserve previously approved plans but flag pending updates and block new submissions based on superseded sources.

The worker generates internal and public PDFs after approval. Externally signed counterparts are new immutable artifacts; withdrawal requires justification. Editorial `PLAN` publication requires a ready public PDF and separate editor/publisher. The portal reads active snapshots, applies validators/cache, and prefers the current signed public PDF.

Monitoring does not alter approved documents. Owners update provisional action, indicator, budget, and risk data. Coordination closes periods into snapshots; a designated recorder approves or returns them. Official dashboards use only the latest approved period. Deduplicated daily alerts cover campaigns, overdue actions/milestones, period closure, and annual revision.

## Topology and publication

Topology is a directed acyclic graph. Inserts expand the materialized closure incrementally in PostgreSQL; updates and deletions rebuild it using recursive CTEs. SQLite uses portable breadth-first search for tests. Graph responses are limited to 500 nodes and depth 1–6; matrix axes to 50 items, with truncation indicated.

Only approved, non-withdrawn snapshots are public. Each stores checksum, revision, approver, and publication time. Model rules and PostgreSQL triggers protect content; only `withdrawn_at` may change. Anonymous responses use public cache and HTTP validators. Authenticated responses use `private, no-store`; Nginx bypasses cache for session cookies or `Set-Cookie`.

## GLPI and oversight

GLPI 10 uses App-Token, User-Token, and legacy API sessions. GLPI 11 uses configured OAuth and the pinned `v2.3` API. Connections may be read-only or bidirectional. Simultaneous local/external edits become explicit conflicts; reconciliation chooses one side. Webhooks require HMAC-SHA-256 and a timestamp within five minutes, and are deduplicated before enqueueing.

GLPI remains the transactional ticket source. iGovManager indicators and performance reviews consume consolidated governance measurements and evidence rather than replicating tickets for calculation. Change assessments retain the GLPI reference and the impact snapshot used for the decision.

Measurement creators cannot approve their own measurements; approved measurements are immutable. Approved contract execution monitoring records freeze measurements, deductions, and acceptance recommendations. Change requesters/assessors cannot decide the same change. Editing approved continuity plans returns them to review. Supplier assessors cannot approve their own assessments. Referenced list values can be disabled while historical references remain intact.

## Security and operational limits

Production requires debug disabled, valid signing/encryption keys, distinct database credentials, allowed hosts, correctly forwarded HTTPS, and verified LDAP TLS. Session/CSRF cookies are secure outside debug; CSP, Permissions-Policy, framing protection, HSTS, and Django security headers apply.

The emergency local superuser requires a password and individually enrolled TOTP. Enrollment requires explicit administrative authorization; protected functionality remains unavailable until confirmation. TOTP and integration credentials are encrypted using the configured application credential keys and are excluded from API and audit output. Database backups and encryption-key custody remain sensitive recovery assets.

The default SQLite suite cannot demonstrate PostgreSQL advisory locks, `SKIP LOCKED`, immutable triggers, extensions, or recursive CTE behavior. Validate them on disposable PostgreSQL before production release. The database queue fits current scale but lacks the isolation and routing features of a dedicated broker.
