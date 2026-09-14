# ADR 0004: Publication through immutable snapshots

- Status: Accepted
- Date: 2026-08-19

## Context

The public portal must not reflect unreviewed operational changes or internal contract, service, or supplier fields. It must preserve evidence of the approved version and separate editing from approval.

## Decision

Use `Publication` for drafting/review and `PublishedSnapshot` for each approved public version.

Each resource type has an explicit allowlist of payload fields. A publisher other than the editor creates the snapshot, checksum, and revision. The portal reads only active snapshots. Approved content is immutable through model rules and PostgreSQL triggers; withdrawal changes only `withdrawn_at`.

## Consequences

- The portal remains stable while operational data changes or a new draft is reviewed.
- New fields are not accidentally public; they require explicit payload inclusion.
- Historical snapshots consume additional storage and must not be deleted by routine operations.
- Public corrections require a new revision; previous snapshots remain evidence.
- Cache and ETags can use the approved version's checksum.
