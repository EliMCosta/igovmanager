# iGovManager
___

![iGovManager — Open ICT Governance, Risk, and Compliance Platform](docs/assets/readme-header.webp)


[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-3652cc?style=flat&labelColor=181c26)](LICENSE)
[![REST, OpenAPI, and MCP](https://img.shields.io/badge/API-REST%20%C2%B7%20OpenAPI%20%C2%B7%20MCP-3652cc?style=flat&labelColor=181c26)](docs/reference/README.md)

[Three Lines Model](#three-lines-model) · [Capabilities](#capabilities) · [Interface Preview](#interface-preview) · [Architecture & Stack](#architecture-and-stack) · [Get Started](#get-started) · [Documentation](#documentation) · [Contributing](#contributing-and-license)

---

**iGovManager** is a self-hosted, open-source ICT Governance, Risk, and Compliance (GRC) platform built with **Django** and **PostgreSQL**. It connects institutional strategy, IT strategic and tactical planning, ISO 31000 / COSO ERM risk management, updatable Secure Controls Framework (SCF) assurance, enterprise dependency topology, portfolios, contracts, projects, and tasks — paired with an approved public transparency portal, authenticated REST/OpenAPI API, and native Model Context Protocol (MCP) server.

## Three Lines Model

Separation of duties is enforced directly in code and database constraints across operational, oversight, audit, and public surfaces:

| Line | Role | Responsibilities | Built-in Guardrail |
| --- | --- | --- | --- |
| **1st Line** | **Operations** | Execute controls, reuse evidence, track indicators, and remediate findings from scoped work queues. | Cannot approve own work (`author ≠ reviewer`) |
| **2nd Line** | **GRC Oversight** | Set versioned risk policies, inherit compliance baselines, review assessments, and independently confirm corrections. | Mandatory independent reviewer sign-off |
| **3rd Line** | **Independent Audit** | Read-only inspection of frozen snapshots, committee referrals, audit requests, and the `SHA-256` audit trail. | Incompatible with 1st & 2nd line roles |
| **Public** | **Transparency** | Publish approved services, processes, contracts, policies, plans, and open CSV/JSON datasets via Editor → Publisher workflow. | Zero internal draft leakage; immutable snapshots |

## Capabilities

### Governance, Planning & Dependency Topology
- **Versioned guiding documents & institutional plans**: Normative revisions preserve source files, `SHA-256` hashes, validity windows, independent review, and direct SCF control mapping.
- **IT strategic & tactical planning**: Versioned common foundations and planning cycles linking institutional objectives → ICT objectives → goals → actions → needs, with semantic hashing, three frozen snapshot projections (`restricted`, `internal`, `public`), and automated PDF generation.
- **Collegiate decisions**: Record committee and CAB deliberations with named owners, deadlines, minutes/references, and post-implementation locks.
- **Acyclic dependency topology**: Directed acyclic graph (`TopologyEdge` + materialized reachability) tracing upstream and downstream blast radius across processes, services, applications, contracts, and suppliers.

### Risk Management (ISO 31000 & COSO ERM)
- **Versioned 5×5 risk matrix**: Policy-enforced probability and impact scales with risk appetite, capacity, category tolerances, and escalation thresholds that block passive acceptance above appetite.
- **Two-tier governance**: Separate operational IT risks (`RISCOS-TI`) from strategic exposures elevated to the enterprise matrix (`COSO ERM`), with bow-tie factors and priority weights.
- **Control-linked risk profiles**: Surface approved compliance outcomes, evidence, inherent vs. residual exposure, reassessment alerts, and IT plan coverage directly inside each risk.
- **Treatments & contingency**: Automatically sync finding remediation actions, track segregated committee referrals, and manage contingency playbooks and budgets.

### Continuous Compliance & SCF Assurance
- **Updatable SCF reference catalog**: Import and adopt new Secure Controls Framework (SCF) editions without disrupting existing baselines or frozen assessment snapshots, with manageable local translations and framework mappings.
- **Baselines & position-aware RASCI**: Inherit institutional Minimum Compliance Requirements (`MCR`) and Discretionary Security Requirements (`DSR`) into organizational units with staleness alerts and reusable test SOPs.
- **Objective assessments**: Structured *examine / interview / test* workflow with frozen criteria, private expiring evidence, strict second-line sign-off, and automatic finding generation.

### Audits, Reporting & Public Transparency
- **External audits & finding verification**: Coordinate external audit engagements, formal audit requests, deadline extension approvals, delivery protocols, and independent confirmation of corrective actions.
- **Executive GRC reports**: Freeze point-in-time snapshots with segregated preparer/validator approval, board homologation, and hash-verified PDF/CSV exports.
- **Tamper-evident audit trail**: Append-only `SHA-256` chained `AuditEvent` log protected against modification or deletion by PostgreSQL triggers, correlation IDs, and CLI verification (`manage.py verify_audit`).
- **Public portal & open data**: Independent Editor → Publisher flow serving approved services, processes, suppliers, contracts, guiding documents, and plans alongside open `/open-data/<list>.csv` and `.json` feeds, e-MAG accessibility shortcuts, and automatic unpublishing on repeal.

### Portfolios, Contracts, Operations & Integrations
- **Projects, portfolios & task pools**: Manage projects, management portfolios, personal/team tasks, role-based eligible pools, and derived responsibilities reconciled automatically with source modules.
- **Contracts, budget & service oversight**: Track contract instruments, obligations, monthly performance reviews, segregated financial execution (`BUDGET_MANAGER`, `FINANCIAL_EXECUTOR`, `PAYMENT_OFFICER`), supplier evaluations, change impact snapshots, and RTO/RPO continuity exercises.
- **GLPI 10/11 integration**: Read-only or bidirectional synchronization via legacy API tokens (GLPI 10) or OAuth `v2.3` (GLPI 11), explicit conflict reconciliation, and `HMAC-SHA-256` verified webhooks.
- **REST API & native MCP server**: Paginated, authenticated REST API (`/api/v1/`) with OpenAPI/Swagger docs, plus a stateless Streamable HTTP [Model Context Protocol (`/mcp`)](docs/reference/mcp.md) endpoint with OAuth 2.1 + PKCE, expiring per-user keys, strict RBAC scoping, and full audit logging.

## Interface Preview

Captured from the synthetic demo dataset (*Meridian Public Digital Agency*):

| Risks & Compliance Overview | ISO 31000 5×5 Risk Matrix |
| :---: | :---: |
| ![Risks and Compliance Overview](docs/assets/screenshots/grc-overview.webp) | ![ISO 31000 5x5 Risk Matrix and Risk Policies](docs/assets/screenshots/iso-31000-matrix.webp) |
| *Residual exposure, coverage, and unit-scoped priority queues.* | *Versioned probability × impact scales, appetite, capacity, and escalation gates.* |

| Compliance Posture | Dependency Topology |
| :---: | :---: |
| ![Compliance Posture and Approved SCF Coverage](docs/assets/screenshots/compliance-posture.webp) | ![Dependency Topology and Blast Radius Graph](docs/assets/screenshots/dependency-topology.webp) |
| *Real-time approved SCF coverage, conformity ratios, and target maturity.* | *Acyclic graph tracing blast radius across processes, services, apps, and contracts.* |

## Architecture and Stack

iGovManager is a modular Django monolith (`core`, `governance`, `compliance`, `work`, `integrations`) deployed as separate web, split worker (`realtime` / `heavy`), and scheduler processes backed by PostgreSQL and pooled via PgBouncer. There is **no external message broker**: durable background jobs, `LISTEN`/`NOTIFY` wakeups, retries, advisory locks, and idempotency keys live in PostgreSQL using `SELECT ... FOR UPDATE SKIP LOCKED`.

```mermaid
flowchart LR
    U[Users · REST API · MCP] --> E[HTTPS Entry Point]
    E --> N[Nginx Proxy & Public Cache]
    N -->|HTTP :8000| W[Django / Gunicorn Web]
    W --> B[PgBouncer]
    K[Workers · realtime / heavy & Scheduler] --> B
    B --> P[(PostgreSQL 15)]
    K --> G[GLPI 10/11]
    G -->|HTTPS HMAC Webhook| E
    W --> L[LDAP / Local + TOTP MFA]
    K --> M[SMTP]
```

| Layer | Technology & Technical Guarantees |
| --- | --- |
| **Backend** | Python 3.13 / 3.14, Django 5.2, Django REST Framework, `drf-spectacular` (OpenAPI 3), Gunicorn, WeasyPrint (PDF), OpenTelemetry |
| **Persistence & Queue** | PostgreSQL 15 (with PgBouncer transaction pooling), `SKIP LOCKED` durable job queues with `LISTEN`/`NOTIFY`, advisory locks, recursive CTE topology, and immutable audit triggers; optional S3 media storage |
| **Frontend** | Server-rendered Django templates, compiled Tailwind CSS, locally bundled HTMX, Cytoscape.js, and BPMN viewer/editor (zero external CDN dependencies) |
| **Security & Auth** | LDAP + local emergency superuser with mandatory TOTP MFA, Argon2 password hashing, Fernet-encrypted credentials, RBAC with unit scoping and role-incompatibility checks, CSP/HSTS headers |
| **Deployment** | Rootless Podman or Docker Compose (`proxy`, `web`, `worker-realtime`, `worker-heavy`, `scheduler`, `pgbouncer`, `postgres`, plus `operations` profile for `maintenance`/`media-init` and optional TLS/CA overlays) |

## Get Started

Choose the environment guide that fits your goal:

| Environment | Purpose | Guide |
| --- | --- | --- |
| **Local development** | Disposable PostgreSQL 15 container, `uv` + `npm` asset build, local admin TOTP enrollment, and worker startup. | [Local setup](docs/development/setup.md) |
| **Acceptance environment** | Full stack with disposable LDAP personas, GLPI, mail, S3 storage, and browser fixtures. | [Acceptance guide](docs/development/acceptance.md) |
| **Tester stack** | Lightweight single-VM Podman Compose stack with HTTPS for 1–5 manual testers. | [Tester stack](docs/development/testbed.md) |
| **Production operations** | Hardened deployment, reverse proxy/TLS, observability, backup/recovery, and upgrades. | [Operations index](docs/operations/README.md) |

### Application Surfaces

| Surface | Path | Description |
| --- | --- | --- |
| **Public portal** | `/` | Approved services, processes, suppliers, contracts, guiding documents, plans, and open CSV/JSON feeds |
| **Management area** | `/manage/` | Authenticated workspace for Tasks, Governance, Risks & Compliance, Management, Portfolio, Operation, and Settings |
| **REST API & Docs** | `/api/v1/` | Paginated collection index with OpenAPI schema (`/api/v1/schema/`) and Swagger UI (`/api/v1/docs/`) |
| **MCP server** | `/mcp` | Streamable HTTP Model Context Protocol endpoint with OAuth 2.1 + PKCE and personal expiring keys |
| **Health probes** | `/account/live/` · `/account/ready/` | Liveness and database readiness endpoints |

## Documentation

The [technical documentation index](docs/README.md) organizes every authoritative guide:

- **Architecture**: [Overview](docs/architecture/README.md) · [User stories](docs/architecture/user-stories.md) · [Data model](docs/architecture/data-model.md) · [Security](docs/architecture/security.md) · [ADRs](docs/adr/README.md)
- **Workflows**: [Workflow index & lifecycle diagrams](docs/workflows/README.md)
- **Reference**: [REST API](docs/reference/api.md) · [MCP server](docs/reference/mcp.md) · [Integrations (GLPI)](docs/reference/integrations.md) · [Configuration](docs/reference/configuration.md)
- **Operations**: [Deployment](docs/operations/deployment.md) · [Observability](docs/operations/observability.md) · [Backup & recovery](docs/operations/backup-recovery.md) · [Releases](docs/operations/releases.md)

### Language Policy

English is canonical for maintained documentation, source messages, and fixed routes; **Portuguese** and **Spanish** remain maintained interface translations. Legacy deployments should consult the [URL and API migration guidance](docs/operations/releases.md#english-url-and-api-cutover).

## Contributing and License

- Read [contribution conventions](docs/development/contributing.md) and the [testing guide](docs/development/testing.md) before opening changes.
- Keep secrets, institutional data, database backups, and generated validation artifacts out of version control.

Copyright (C) 2026 EliMCosta

iGovManager is licensed under **[AGPL-3.0-only](LICENSE)**.
