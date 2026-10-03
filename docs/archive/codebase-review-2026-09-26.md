# GovTIC review: permissions, data flows, workflows and test suite

Date: 2026-09-26. Branch `dev`, commits `2f5c983`..`49014a5` (one per phase).

## Result

| Status | Count | Items |
| --- | --- | --- |
| Fixed, with regression test | 10 | A1–A7, W1–W2, H1 |
| P3, reported only | 5 | R1–R5 |
| Needs a product/policy decision | 2 | D1, D3 (D2 and D4 resolved) |

## Fixed

| ID | Area | Defect | Regression test |
| --- | --- | --- | --- |
| A1 | Risks | `risk_policy_list` only required login; it now requires global governance management. | `tests/security/test_authorization_regressions.py` |
| A2 | Topology | The matrix export checked export permission in *any* unit, then exported every readable node. It now exports only units where the user may export. | same |
| A3 | Releases | Version artifact download (HTML and API) required `read`; it now requires `export`. | same |
| A4 | Releases | Release create/edit forms and the version create form opened without a write capability and listed the user directory. | same, plus route sweep |
| A5 | GRC reports | The report create form opened for users without roles and listed every active user and unit. | route sweep |
| A6 | API scope | `release_api.scoped()` filtered `InstitutionalObjective` by a missing `unit_id`: HTTP 500 for any non-global user (API schema, forms relating to objectives). | route sweep |
| A7 | API routing | Every custom `@action` returned 500 on its `.json` suffix URL. Suffixes are now generated only for list/detail routes (`core.api.Router`). | route sweep |
| W1 | Planning | Automatic need ranks were compared against the *active* language, so after a language change rank overrides failed as "position occupied" and re-consolidation treated automatic ranks as manual. | `test_planning_execution_flows.py` |
| W2 | Releases | The rollback job's authorization error was not translated. | — (one-line) |
| H1 | Projects | Project listing now always excludes the ADMIN role (hardening; ADMIN cannot normally hold business capabilities). | `test_authorization_regressions.py` |

`can_handle_diligence` had a no-op owner clause; it was simplified to the rule it already enforced (coordinators only), not changed.

## P3, not fixed

| ID | Location | Issue |
| --- | --- | --- |
| R1 | `governance/process_reference_views.py:217` | Snapshot download needs `read`, not `export` (content is the generic catalog). |
| R2 | `governance/management_views/planning.py:1267`, `work/views.py:474/501/518`, `compliance/views.py:1176`, `governance/grc_views.py` `_report` | Unscoped fetch then service denial: 403 instead of 404 reveals existence. |
| R3 | `compliance/services/workflow.py:725` | Exception withdrawal does not re-check program access. |
| R4 | `governance/signals.py:212` | `validate_governance_body_members` skips reverse adds (`user.governance_bodies.add`); no code path uses them today. |
| R5 | service-management `*/coverage/` API | Query validation runs before the permission check (400 instead of 403 for users without roles). |

## Decisions needed

- **D1, resolved** — `GOVERNANCE_READ_CAPABILITIES` (`core/permissions.py:102`) let Editor, Publisher and Auditor read institutional (unit-less) records. Auditor keeps it (`audit.view`); the page and publication capabilities were removed, since editors and publishers reach plans, guiding documents and pages through the publication source list and review queue, which have their own scoping.
- **D2, resolved** — the service-management API authorized updates only inside serializer validation; it now checks the stored record in the viewset first, like the HTML view (unit is immutable, so no cross-unit write was possible).
- **D3, declined** — Accepted acquisition receipts never reach `planning_value.execution_evidence` or `planning_tactical.budget_execution`; both read only project costs / reported periods, by design ("evidence, never summed automatically"). Feeding the ledger into planning would be a new feature.
- **D4 (performance), resolved** — saving a responsibility source re-synced every open item of its users at ~10 queries per item: one risk save by an owner with 2,000 open items took 5.8 s / 20,124 queries on PostgreSQL. Unchanged tasks now skip the lock/savepoint/re-read, empty follower sets skip the audited insert, and the risk policy and read checks are computed once per call: constant 130 queries, 373 ms at 2,000 items (`tests/performance/bench_reconcile.py`; guard in `tests/performance/test_reconciliation_queries.py`). Synchronous semantics are unchanged.

## Test suite

| | Before | After |
| --- | --- | --- |
| Default lane (`uv run pytest`) | 4,833 items, 309 s | 4,470 items, 183 s |
| Slow lane (`--run-slow -m slow`) | — | 3 items, 45 s |
| PostgreSQL lane (`-m 'postgres or migration' --run-slow`, `-n0`) | 2 known failures | 52 passed, 519 s |
| Line coverage (core, governance, compliance, work, integrations) | 83% | 83% (52,769 statements) |

What changed:

- **Speed** — `planning_world` builds the planning case once per module (savepoint per test); `deferred_responsibility_sync` batches reconciliation while seeding (two modules: 21 s → 1.4 s, 24 s → 2 s).
- **Slow lane** — migration-executor and full-seed checks are deselected unless `--run-slow`; `deploy/release_check.sh` runs them.
- **Removed** — a duplicate Postgres pool-claim test and two tests for a removed dashboard.
- **Added** — `tests/security/test_route_access_sweep.py`: every named `/manage/` and `/api/v1/` route (~1,900) as anonymous and as a user without roles, 4 xdist chunks, ~11 s. It asserts no 5xx, anonymous always rejected, no listed data and no create/edit forms for a user without roles. Also authorization regressions and ~30 workflow tests (rollback job, revoked-policy dispatch, scheduler idempotency and handler registry, export failure/retry, BPM revision/unlink, reassignment delegation to seven source services, protection signals, rank override, public PDF withdrawal, lot award to acceptance).
- **Planned but dropped after measuring or reading** — collapsing large parametrize lists (item count doesn't drive wall time), mocking WeasyPrint (2.4 s total), merging the three cancel-destination tests (they cover different rules), converting modules to `setUpTestData` (`planning_world` covered it).

Checks: `ruff check`, `ruff format --check`, `makemigrations --check`, `manage.py check` and `spectacular --validate` (slow lane) pass.
