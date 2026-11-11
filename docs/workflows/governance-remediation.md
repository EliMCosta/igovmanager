# Governance remediation tracking

This work follows six phases. Findings from the initial static review are hypotheses until reproduced; a phase is not complete merely because one defect in it is fixed.

1. **Access and confidentiality:** first hardening batch implemented (publication drafts, supplier aggregates, BPMS identifiers, finance scope, GRC API reads).
2. **Workflow correctness:** verify historical commitment coverage, architecture process realization, SLA boundaries, continuity edits, BPMS start/recovery, simplified publication, and editorial correction lifecycle.
3. **Cross-app integrations:** verify GLPI webhook setup, operational synchronization/writeback, source-task reconciliation, and release execution authority.
4. **API/MCP parity and audit:** expose supported domain operations through the existing authorization and audit services; retain separation of duties.
5. **Performance:** remove demonstrated unbounded scans/N+1 queries and unstable pagination without weakening visibility.
6. **Discoverability:** expand scoped global-search providers using the destination pages' visibility rules.

## Implemented follow-up controls

| Phase | Changes |
| --- | --- |
| 2 | Annual commitment coverage excludes later-year transactions and releases commitments when prior recognition is reversed. Architecture realization accepts the matching process release. SLA windows are local, half-open, and measured in elapsed UTC time across DST. Identical continuity edits preserve approval. Simplified publication checks implementation referrals, current baseline, frozen criticality and closed task pools (including default responsibility pools). Standalone starts expose responsibilities and target dates; called processes inherit and validate shared holders. |
| 3 | Release approval creates its coordinator task synchronously; dispatch repairs missing projections before checking planning authority. Editorial full reconciliation repairs missing tasks and cancels requests whose source disappeared, without repeating notices. Missing/failed process-monitoring projections are repaired from retained tokens in bounded daily batches, marked partial/backfilled. Operational rules require the triggering event's priority and skip revoked rule owners without losing valid imported facts. Webhook setup uses signed routing or bound subscriptions; the management UI provisions a subscription with a one-time, non-cacheable secret. |
| 4 | REST/MCP supports change completion (`IMPLEMENTED`/`FAILED`), contract renewal-planning requests, and BPMS suspend/resume/responsibility changes through the existing domain authority and audit services. Instance detail protects responsibilities and target dates like variables. |
| 5 | Integration summaries select the latest job per connection in SQL instead of reading all job payloads. GRC lists scan permission metadata with request-local grant snapshots, then paginate full report bodies; API ordering includes a stable tie-break. Search no longer hides readable reports behind an arbitrary 50-row authorization cutoff. |
| 6 | Global search adds processes, changes, continuity plans, indicators, architecture elements and releases, using domain visibility and module/navigation gates. Permission snapshots are limited to one search, not cached between requests. |

The continuity submit-button finding was not reproduced: both the UI and service use `update` authority. It was left unchanged. GRC permission filtering still scans metadata; a fully SQL authorization predicate and broader cache/performance work are not claimed complete. Additional initial audit hypotheses (including editorial unit-transfer recovery and broader project/task-source coverage) need dedicated regression scenarios before behavior changes.

## Process-reference review

The changed implementation sources were checked against the catalog nodes, flows and rules before updating `reviewed_sources.json`:

- **Architecture transition:** matching a process deliverable strengthens the existing realization task; no new transition or actor.
- **Service levels:** timezone, half-open and DST corrections change the coverage calculation, not the evidence/review flow.
- **Release delivery:** synchronous coordination and the repaired planning gate enforce the already documented execution-authority rule.
- **Process improvement:** owner publication retains its simplified branch, but cannot bypass delivery, criticality, baseline or pool controls.
- **Service improvement:** unauthorized automation no longer runs, and low-priority records do not trigger a high-priority rule; independent verification is unchanged.
- **Publication:** source disappearance closes impossible correction work; corrections still do not publish content or block independent review.
- **Procurement flow / contract renewal:** the shared daily job also repairs observational monitoring; flow progress and domain authorization remain unchanged.

These are controls inside existing documented tasks, not changes to BPMN flow geometry. No diagram was implicitly regenerated.

## Verification limits

Portable tests use SQLite. PostgreSQL locks/concurrency, browser interaction, and real GLPI/executor delivery require their dedicated environments. No deployment, production-data repair, commit, or push is implied by these changes.
