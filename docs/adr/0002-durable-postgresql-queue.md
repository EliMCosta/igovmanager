# ADR 0002: Durable PostgreSQL queue

- Status: Accepted
- Date: 2026-08-19

## Context

Imports, exports, notifications, and GLPI calls must not block web requests. The system already requires PostgreSQL, and initial load does not justify Redis, RabbitMQ, or another broker.

## Decision

Persist jobs in `BackgroundJob` and process them with `manage.py runworker`.

- Claim jobs transactionally using `SELECT ... FOR UPDATE SKIP LOCKED` where available.
- Use `unique_key` for enqueueing idempotency.
- Retry failures with exponential backoff capped at one hour.
- Mark exhausted jobs `DEAD`, requiring explicit administrative retry.
- Schedule periodic work under PostgreSQL advisory locks and recover expired job locks in the worker.

## Consequences

- No additional queue service needs installation or monitoring.
- Enqueueing and domain changes can share a transaction.
- Polling and retained jobs increase database load and storage.
- Handlers must be idempotent; payloads should contain references rather than secrets or large files.
- Scale, routing, or isolation requirements beyond this model require a new ADR and deliberate broker migration.
