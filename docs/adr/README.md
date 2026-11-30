# Architecture decision records

[Documentation index](../README.md) · [Architecture](../architecture/README.md)

Read 0001 for system shape, then 0002–0004 for queue, topology, and publication decisions.

| ADR | Status | Decision |
| --- | --- | --- |
| [0001](0001-modular-django-postgresql-monolith.md) | Accepted | Modular Django monolith with PostgreSQL. |
| [0002](0002-durable-postgresql-queue.md) | Accepted | Durable queue and scheduling in PostgreSQL. |
| [0003](0003-topology-transitive-closure.md) | Accepted | Adjacency list with materialized transitive closure. |
| [0004](0004-immutable-publication-snapshots.md) | Accepted | Public portal backed by approved, immutable snapshots. |
| [0005](0005-pgbouncer-split-workers-media-offload.md) | Accepted | PgBouncer transaction pooling, split PostgreSQL worker pools, and private media offload. |

Use the next available number for new decisions. To supersede a decision, create another ADR and mark the earlier one superseded while preserving its history.
