# ADR 0003: Topology with materialized transitive closure

- Status: Accepted
- Date: 2026-08-19

## Context

Impact analysis repeatedly queries ancestors and descendants of services, components, contracts, and suppliers. A separate graph database would add operational cost and synchronization between sources of truth. Recursive queries on every read would also make cost less predictable.

## Decision

Store canonical edges in `TopologyEdge` and materialize shortest paths in `TopologyReachability`.

The graph is directed and acyclic. Validate node-type rules and cycles before saving edges. Inserts expand the closure; updates and deletions rebuild it. PostgreSQL uses recursive CTEs and advisory locks; SQLite uses breadth-first search in tests.

## Consequences

- Impact, graph, and matrix reads use simple relational queries.
- Writes cost more; updates may rebuild the entire closure.
- Consistency requires all edge mutations to pass through application signals.
- Measure concurrency and large-graph performance on PostgreSQL. Response limits protect the interface but do not replace load tests.
- Adopt a graph database only after evidence that this approach cannot handle real volumes.
