# ADR 0001: Modular Django monolith with PostgreSQL

- Status: Accepted
- Date: 2026-08-19

## Context

The product combines a catalog, contracts, topology, publication, audit, and GLPI integration. These capabilities share identity, unit-scoped authorization, and business transactions. Independent services would add distributed coordination, internal contracts, and operations without a demonstrated need.

PostgreSQL-specific requirements include advisory locks, `SKIP LOCKED`, recursive CTEs, immutable triggers, and `pg_trgm` indexes.

## Decision

Adopt a modular Django monolith, initially divided into `core`, `governance`, and `integrations`, with PostgreSQL as the only production database.

The same image serves independently scalable web and worker processes. Asynchronous communication uses persisted database records. SQLite is permitted only as portable automated-test infrastructure.

## Consequences

- Transactions, authorization, and deployment remain simple.
- Module boundaries remain explicit in code without internal network calls.
- Web and worker share code and schema versions.
- PostgreSQL is an architectural component, not an interchangeable production dependency.
- Any future service extraction must demonstrate the operational limit and record a new ADR first.

## Amendment (2026-09-24)

The monolith now has five apps: `core`, `governance`, `work`, `compliance`, and `integrations`. `core` is the base layer and owns organization settings; outside its app-shell modules (navigation, scheduler, context processors) it does not import domain apps. Domain apps may depend on each other only through the edges listed in `tests/architecture/test_structure.py`; adding an edge is an architecture decision reviewed with that change.
