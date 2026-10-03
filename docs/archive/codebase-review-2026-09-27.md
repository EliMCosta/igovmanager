# GovTIC application review — 2026-09-27

Review of commit `070f6c1` on `dev`. The initial index and working tree were clean.
The original review was read-only. The user subsequently authorized fixes for all findings; the repair status and validation appear below. Original finding locations refer to the reviewed commit.

## Scope and method

Reviewed authorization and organizational analysis scope, data visibility, workflow and API consistency, and selected server-rendered UI paths. Ran the complete default portable suite and isolated reproductions against disposable in-memory SQLite databases.

**Original result: 8 findings — 1 high priority (P1), 6 medium priority (P2), and 1 low priority (P3).** All eight now have implemented fixes.

## Repair status

| Finding | Correction |
| --- | --- |
| R1 | Export generation records the actual contract IDs and original units. Downloads check current read/export rights for both the stored units and current records. Explicit global audit authority is preserved; older files without a manifest require global access. |
| R2 | Compatible disjoint observations share a duration-weighted draft measurement for the date period. All source events and evidence remain stored. Manual, overlapping, or reviewed measurements are preserved; conflicting observations expose `measurement_pending` in the API and a localized reconciliation notice in their detail page. Indicator locks serialize concurrent ingestion. |
| R3 | Coverage completeness compares exact durations, independently of percentage rounding. |
| R4 | Release workspace tabs are classified as collections. The versions tab retains a reachable institutional-context partition. |
| R5 | Topology CSV applies analysis scope after export authorization. |
| R6 | Release relations and version targets use authorization independently of collection filters. Revoking the related record's actual read access still hides the release. |
| R7 | Malformed topology root UUIDs return HTTP 404. |
| R8 | Shared fixtures moved into `tests/support`; domain-aware filter handling moved into the approved navigation boundary. The five stale process attestations were reviewed, and service-level/export documentation was updated before recording current digests. The process browser test now extracts IDs from the URL path independently of scope parameters. |

Migration `governance.0018_service_observation_measurements` changes the observation-to-measurement relation to a foreign key. It preserves identity triggers after SQLite table reconstruction. Forward/reverse checks preserve existing one-to-one data; reversing after new shared measurements exist requires resolving those shared links first. No development or deployed database was migrated.

Process review: governance decisions, contract administration, identity/access, and durable-job sequencing remain consistent with their diagrams. Service-level and export task descriptions now document aggregation, preserved evidence, exact coverage, and download-time permission checks. Catalog version 1.1.1 marks the changed reference documentation. Source tracking now includes the aggregation helpers and export-download handler. All 59 BPMN artifacts were rebuilt and rendered; only the two intended diagrams changed.

Permanent regressions: `tests/integration/test_review_regressions.py` and `tests/migrations/test_service_observation_measurements.py`.

Validation after fixes:

- Targeted regression/process/migration checks: 78 passed; the final process and migration follow-up passed 67 checks after tightening labels and isolating seed data.
- PostgreSQL regression suite: **27 passed**, including simultaneous observations sharing one draft and migration forward/reverse identity protection. Evidence: `artifacts/tests/codebase-review-2026-09-27/fixes-postgres.log` and `fixes-postgres.xml`. The temporary database container was removed afterward.
- Analysis-scope browser test: passed across Chromium, Firefox and WebKit at 390, 768 and 1440 pixels, covering keyboard operation, independent tabs, history, locales, zoom, accessibility and no-JavaScript behavior.
- Ruff lint/format checks, Django checks, migration drift and OpenAPI validation passed.
- Process-adoption/measurement-monitoring browser check: passed, including diagram rendering, downloads, responsive layout and accessibility. Browser results: `artifacts/tests/codebase-review-2026-09-27/fixes-browser.xml` and `fixes-process-browser.xml`; screenshots and accessibility reports are in `artifacts/tests/analysis-scope/` and `artifacts/tests/process-reference/`.
- Full portable suite with slow checks: **4,549 passed**, 57 warnings, 221.06 seconds. All three originally failing release-gate checks pass. Evidence: `artifacts/tests/codebase-review-2026-09-27/fixes-full.log` and `fixes-full.xml`.
- No deployment, dependency/image audit or real external-service end-to-end tests were performed.

## Original confirmed findings

### R1 — P1: stored contract exports remain downloadable after unit access is revoked

**Location:** `governance/management_views/operations.py:384`–`:398`.

**Trigger:** a contract manager has grants in A and B and generates a CSV containing both units. Revoke the assignment in B while retaining A.

**Observed / impact:** a fresh contract API listing correctly excludes B, but downloading the previously generated export still returns HTTP 200 and B's contract data. The download checks only that the requester has some contract-export permission and owns the export; it does not revalidate current read/export rights over the contents. The stored file remains available until expiry (normally one day).

**Evidence:** `test_generated_contract_export_still_downloads_after_unit_access_revoked` generates the real CSV, deletes B's role assignment, verifies B disappears from the live API, then downloads B's data through the application endpoint.

**Correction direction:** retain the actual exported resource/unit scope and enforce current permissions at download, denying or regenerating artifacts whose contents exceed the requester's current access. Keep any explicit global audit-download authority separate.

### R2 — P2: valid observations within the same day collide and roll back ingestion

**Location:** `governance/services/service_management.py:417`–`:430`; `governance/models.py:7358`–`:7361`.

**Trigger:** submit complete measurements for the same agreement at 08:00–09:00 and 09:00–10:00 with different source event identifiers.

**Observed / impact:** the first interval is saved. The second is rejected because ingestion converts both timestamp ranges to the same date-only indicator period, which must be unique. The transaction rolls back the second observation as well. Routine hourly monitoring therefore cannot be ingested reliably, and a daily coverage timeline cannot be completed from separate intervals.

**Evidence:** `test_second_complete_observation_same_day_is_rejected` invokes the real ingestion service twice. The second call raises `ValidationError: Indicator measurement with this Plan indicator, Start of period and End of period already exists`; only one observation remains.

**Correction direction:** preserve distinct source observations and define an explicit aggregation into indicator reporting periods, rather than creating a conflicting date-only measurement for every observation.

### R3 — P2: rounding turns incomplete service coverage into a complete result

**Location:** `governance/services/service_outcomes.py:15`–`:16`, `:169`, and `:192`–`:196`.

**Trigger:** request coverage for a 24-hour window with one complete observation covering only 86,399 of 86,400 seconds.

**Observed / impact:** the percentage rounds to `100.0`, and the code uses that rounded value to return `quality="COMPLETE"` despite the uncovered second. Longer windows can conceal proportionally larger gaps. This misstates evidence completeness.

**Evidence:** `test_coverage_rounding_marks_missing_measurement_interval_complete` persists a real approved agreement and observation, then calls `agreement_coverage()`.

**Correction direction:** decide completeness from unrounded covered duration versus required duration; round only the displayed percentage.

### R4 — P2: changing release tabs silently drops the organizational filter

**Location:** `core/unit_scope.py:254`–`:262`; `governance/management_urls.py:196`–`:197`.

**Trigger:** create releases in units A and B, select A only, then use the release workspace's Releases tab. `/manage/management/releases/` is classified as a collection, but `/manage/management/releases/catalog/releases/` is classified as an object despite rendering the same collection.

**Observed / impact:** the first route lists only A; the tab lists both A and B while retaining A in the selector and URL. The same route classification affects the versions, documents, and targets tabs. Users receive incorrect results for the analysis scope displayed.

**Evidence:** `test_release_catalog_route_ignores_selected_unit` reproduces one row becoming two; both responses are HTTP 200.

**Correction direction:** explicitly classify the release workspace collection routes, with coverage for all resource tabs.

### R5 — P2: topology CSV includes units excluded from the displayed matrix

**Location:** `governance/management_views/topology.py:219`–`:221`; `core/unit_scope.py:254`–`:262`.

**Trigger:** a user with read/export grants in A and B selects A only on the dependency matrix and downloads CSV.

**Observed / impact:** the HTML matrix excludes B, but the CSV includes B's service and configuration-item relationship. The export route is classified as an object, so `active_unit_scope()` is disabled and `scoped_topology_nodes()` applies authorization only. This is a mismatch between the displayed analysis and the exported file; the reproduction does not bypass export grants.

**Evidence:** `test_topology_export_ignores_selected_unit` verifies the outside service is absent from the page and present in the CSV.

**Correction direction:** explicitly apply the selected analysis scope to the export after checking the resource's export permission.

### R6 — P2: filtering releases reuses the presentation filter as related-object authorization

**Location:** `governance/release_api.py:79`–`:83`; `governance/services/releases.py:84`–`:97`.

**Trigger:** release A contains a version from another unit the user is authorized to read. Select only the release's unit.

**Observed / impact:** the release is returned by the unfiltered API and its detail remains accessible, but disappears from the filtered collection even though its own unit matches. The exclusion of inaccessible versions calls `visible_versions()` with analysis enabled, treating an authorized version outside the selected analysis scope as inaccessible.

**Evidence:** `test_release_collection_reauthorizes_linked_items_with_analysis_filter` creates the relation through the API (HTTP 201) and verifies the list/detail discrepancy with three HTTP 200 responses.

**Correction direction:** authorize versions and their target records independently of analysis; apply the presentation filter to the release collection itself.

### R7 — P3: malformed topology root causes an unhandled server error

**Location:** `governance/management_views/topology.py:62`.

**Trigger:** an authenticated topology reader opens `/manage/management/topology/?scope_unit=all&root=not-a-uuid`.

**Observed / impact:** HTTP 500 from an uncaught Django `ValidationError` when the raw query parameter is used as a UUID primary key. An invalid user-supplied filter should produce a controlled 400/404 response.

**Evidence:** `test_malformed_topology_root_returns_server_error` captures the actual HTTP 500 with the test client's exception propagation disabled.

**Correction direction:** validate the root UUID before querying, as other management filters already do.

### R8 — P2: the default test suite and release gate are failing

**Observed:** the complete portable suite ended with **3 failed, 4,517 passed** in 194.20 seconds. `deploy/release_check.sh:9` runs pytest with `set -e`, so these failures stop the documented release check.

The failures are:

- `tests/unit/test_process_reference_contract.py::test_implementation_changes_require_process_review`: implementation digests are stale for governance decisions, contract administration, identity/access, imports/exports, and job processing. This confirms a missing review attestation; it does not by itself prove the BPMN diagrams are semantically wrong.
- `tests/architecture/test_structure.py::test_test_modules_are_not_imported_as_helpers`: the new analysis-scope security and acceptance tests import fixtures/helpers from `tests/security/test_unit_scope.py`, contrary to the enforced test isolation rule.
- `tests/architecture/test_structure.py::test_app_imports_follow_module_boundaries`: `core/unit_scope.py:346`–`:357` imports compliance, governance, and work domain modules from a core module outside the approved application-shell boundary.

**Evidence:** `artifacts/tests/codebase-review-2026-09-27/portable.log` and `portable.xml`.

**Correction direction:** move shared fixtures into test support; move domain-aware filter resolution behind the approved dependency boundary (or explicitly revise the architecture contract); review the five process workflows before updating their recorded digests.

## Original review verification and limitations

- Portable suite: 4,517 passed, 3 failed, 57 warnings, 194.20 seconds; evidence: `artifacts/tests/codebase-review-2026-09-27/portable.log` and `portable.xml`.
- Seven isolated probes reproduced the seven application defects. The probes assert the observed faulty behavior, so their passing result confirms reproduction, not a fix. Evidence: `artifacts/tests/codebase-review-2026-09-27/reproductions.log`, `reproductions.xml`, and `test_review_reproductions.py`.
- Ruff lint and format checks passed (541 files checked for formatting). Django system checks passed; `makemigrations --check --dry-run` reported no changes.
- PostgreSQL-specific behavior, slow migration replays, browser rendering/interaction, dependency vulnerability scanning, and real external integrations were not tested. The findings are demonstrated on the current checkout, not inferred from older review reports. This is not a claim that all remaining application paths are defect-free.
- At the end of the original review, this report was the only new file outside ignored review artifacts. Subsequent fixes are described above.

To repeat the historical defect probes against the original commit (they intentionally fail once the defects are fixed):

```bash
.venv/bin/python -m pytest -n0 -s \
  artifacts/tests/codebase-review-2026-09-27/test_review_reproductions.py
```

The probes use `tests.settings.sqlite` and an isolated in-memory database; they do not use the development or acceptance database.
