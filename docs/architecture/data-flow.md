# Data flow

[Index](README.md) · [Documentation](../README.md)

This guide describes where data enters, is validated, persisted, and consumed. It complements [workflows](../workflows/README.md), the [data model](data-model.md), and [architecture](README.md).

## Context and storage

```mermaid
flowchart LR
    U[Authenticated user / API client] -->|HTTPS form, JSON, or upload| E[HTTPS entry point]
    C[Citizen] -->|HTTPS public query| E
    E --> N[iGovManager Nginx]
    N -->|HTTP| W[Django web]
    W <-->|Identity and groups| L[LDAP]
    W <-->|Data and queue| DB[(PostgreSQL)]
    W <-->|Authorized files| F[(Private media: volume or S3 bucket)]
    K[Django worker] <-->|Jobs, data, and results| DB
    K <-->|Evidence and generated files| F
    K <-->|Synchronization| G[GLPI]
    G -->|HTTPS signed webhook| E
    K -->|Notifications| S[SMTP]
    N -->|CSS, JavaScript, and images| A[(Static files)]
```

Production traffic, including authenticated requests and webhooks, enters through the proxy. The HTTPS entry point is a logical boundary: with corporate TLS termination it is the external proxy forwarding HTTP to iGovManager Nginx; with local termination it is iGovManager Nginx itself. Both paths forward HTTP to Django. See [deployment and network boundaries](README.md#deployment-and-network-boundaries).

Web and worker share the database and private media but run separately. Scheduling is part of the worker. Static assets are public; evidence, attachments, and private reports are served only through authorized routes. Private media uses the local volume by default, or an S3-compatible bucket when `MEDIA_S3_BUCKET` is set; files are always streamed through Django, never served from the bucket directly. With the volume, database and private media form one recovery set; with a bucket, media is protected by the object store's versioning and replication.

## Management request

1. Middleware establishes sessions, HTTP protections, request IDs, and locale. Protected routes require authentication.
2. Views/APIs scope objects to the user; forms and serializers validate inputs.
3. Services enforce permissions, participation, segregation, and domain transitions. Models, signals, and constraints add validation.
4. Atomic operations use transactions and, where required, row locks. Domain data, events, and jobs are persisted according to the workflow.
5. Responses return HTML pages/fragments, JSON, or errors. Asynchronous work has separate status: accepting a request does not mean processing has completed.

Validation is distributed across layers; not every rule belongs to a serializer or Model.clean(). Sources: [URLs](../../config/urls.py), [permissions](../../core/permissions.py), [work services](../../work/services.py), [compliance workflow](../../compliance/services/workflow.py).

## Inputs, transformations, and outputs

| Input | Transformation and persistence | Output |
| --- | --- | --- |
| LDAP login | Bind, identity/group lookup, user and assignment synchronization. | Authenticated session and scoped permissions. |
| Processes, services, contracts | Validate records, canonical nodes/edges, and transitive closure. | Catalogs, graph, matrix, and impact analysis. |
| Institutional plans and needs | Document revisions, alignments, scores, and decisions. | Approved IT strategic and tactical plans, snapshots, and PDFs. |
| Execution updates | Period records, frozen snapshots, and review decisions. | Official dashboard for the latest approved period. |
| Module responsibilities | Reconcile by source key; update or close tasks. | Task lists and work monitoring. |
| SCF catalog and requirements | Validate imports, releases, baseline composition, and activation. | Effective controls and assessment campaigns. |
| Tests and evidence | File validation, private media, assessment, and review. | Approved results, findings, and reports. |
| Editorial content | Submission and independent approval; immutable snapshot. | Public portal and cache validators. |
| Contract CSV | Batch, staged validation, confirmation, atomic application. | Updated contracts and row-level results. |
| Export/report request | Job generates a file and records state/metadata. | Authorized download subject to resource validity rules. |
| GLPI API/webhook | Authentication/signature, normalization, mapping, baseline comparison. | Local updates or conflicts awaiting reconciliation. |

## From internal data to publication

```mermaid
sequenceDiagram
    actor E as Editor
    participant W as Web / publication
    participant DB as PostgreSQL
    actor P as Independent publisher
    participant V as Public portal
    E->>W: Prepare and submit content
    W->>DB: Persist Publication under review
    P->>W: Approve revision
    W->>W: Validate scope and segregation
    W->>DB: Create checksummed PublishedSnapshot
    V->>DB: Read non-withdrawn snapshot
    DB-->>V: Approved content
```

Changing the source record does not change its snapshot. New disclosure requires approval; withdrawal preserves history while removing exposure. Planning publishes a projection with omission markers for internal/restricted content and requires a ready public artifact. Authenticated responses are private, no-store; public cache/ETags depend on route and session.

Sources: [publication](../../governance/services/publication.py), [public views](../../governance/public_views.py), [snapshot ADR](../adr/0004-immutable-publication-snapshots.md).

## Queue and failures

```mermaid
flowchart LR
    R[Request or scheduler] --> Q[(BackgroundJob)]
    Q --> C[Worker claims job]
    C --> H[Domain handler]
    H -->|Success| O[Persist result / SUCCEEDED]
    H -->|Failure with attempts remaining| B[RETRY with backoff]
    B --> Q
    H -->|Attempts exhausted| D[DEAD]
```

Claiming uses transactional locks and PostgreSQL SKIP LOCKED. Expired locks are recovered; failures retry with increasing delay. Enqueueing idempotency is not exactly-once execution: handlers must consider repeated external effects and persistence. Exhausted failures remain visible for operational handling.

The scheduler enqueues contract/document/planning/work alerts, compliance routines, task reconciliation, and GLPI synchronization. Daily/window keys prevent duplicate periodic enqueueing. Sources: [jobs](../../core/jobs.py), [scheduler](../../core/scheduler.py), [worker](../../core/management/commands/runworker.py).

## GLPI and derived tasks

Webhook handling verifies connection, timestamp, and HMAC before persisting and enqueueing a delivery. The connection/subscription context and digest of exact body plus timestamp deduplicate repeated signed deliveries; a caller-supplied delivery ID is not the deduplication identity. The worker normalizes objects, reads ExternalMapping, and applies type-specific rules. Suppliers can require reconciliation when both sides change; configuration items and links have their own rules. Contracts are not synchronized. GLPI retains transactional tickets.

Work tasks are another projection: responsibilities and outstanding work are reconciled by source key. Save signals synchronize monitored sources, and periodic reconciliation rebuilds the view. Assignment actions can update permitted source fields through adapters. Managed task completion follows source status; comments and attachments do not replace formal domain evidence or decisions.

Sources: [webhooks](../../integrations/views.py), [synchronization](../../integrations/sync.py), [reconciliation](../../work/reconciliation.py), [signals](../../work/signals.py), [adapters](../../work/source_adapters.py).

## Protection, language, and traceability

Personal data, integration secrets, and evidence remain in authenticated/private storage. Publication explicitly transforms approved fields. Audit events chain hashes; request IDs in logs do not replace domain history. Job status, HTTP responses, email delivery, and external confirmation are distinct outcomes.

English fixed paths and source messages are stable across locales. Language selection changes presentation and translated outputs, not identifiers, route structure, or user-authored content. Existing snapshots and audit records retain their original content.

[User stories](user-stories.md) reference coverage by area; [development](../development/README.md) explains execution. PostgreSQL concurrency and immutability guarantees require tests on PostgreSQL.
