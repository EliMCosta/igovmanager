# GovTIC codebase and application-flow review

Started and completed: 2026-09-22. Status: **review complete; all 15 findings fixed on 2026-09-22** with regression tests (see each area's integration tests). The two broad-suite test failures below were also resolved (stale menu expectation updated; `management:process-reference-list` registered).

Result: **15 confirmed findings — 7 P1, 7 P2 and 1 P3**. All have executable reproductions. The reproductions assert the existing defects; passing them does not mean the defects are fixed.

| Priority | Findings | Main consequence |
| --- | --- | --- |
| P1: authorization and confidentiality | F002, F003, F004, F008, F014 | Editorial independence bypass; exports and tasks expose restricted data; task assignment bypasses source authority. |
| P1: blocked workflows | F010, F012 | Completed releases cannot be reactivated after supported deactivation; scoped planning users cannot open integrated assessment forms. |
| P2: scope, data consistency and normal flows | F001, F005, F006, F007, F009, F011, F013 | Export scope bypass, unusable email links, wrong alerts/totals/recipients, stranded GLPI writes and broken BPM control links. |
| P3: localization | F015 | Process-catalog filters and adoption labels retain their import-time language. |

## Scope and method

Reviewed the current working tree, including the process-reference catalog changes that were staged when the review began, across all first-party application areas. Findings were written as they were identified, then supplemented with runtime evidence. Application code changes, staging and commits were outside the requested report-only scope.

This is a broad engineering review, not a guarantee that every possible defect has been found or that every line has equal review depth. It combines existing tests, focused reproductions, authorization tracing, state-transition tracing, route/template inspection, migrations, workers and deployment configuration. Generated vendor bundles and third-party dependencies are assessed through their integration points rather than treated as first-party business logic.

Severity: **P1** = serious access/data-integrity failure or blocked core workflow; **P2** = materially incorrect behavior or missing normal flow; **P3** = limited-impact defect. Hypotheses and environment failures are not counted as confirmed application bugs.

## Coverage ledger

| Area | Status | Evidence / remaining work |
| --- | --- | --- |
| Repository baseline and test setup | Reviewed | Initial HEAD `ae17a7fb5db3a23898a850f63ebbb5abb955f572`; 89 staged files. Another workspace action committed that work as `66c2f40f2c0f086376222d65d53643fd3f0ccfc3` during review; no application edits by this review. |
| Core identity, access, unit scope, navigation, audit | Reviewed | Permission/action aliases, scope middleware, identity, MFA, LDAP, audit hooks, SemVer guards, module routing and job ownership. |
| Planning, governance decisions, publication, operational plans | Reviewed | Cycle/need visibility, submission, snapshots, plan decisions, outcomes, handover, integrated assessment and publication; F002, F008, F012, F014. |
| Architecture, topology, catalog, BPM and process references | Reviewed | Scoped repositories/graphs, immutable definitions, catalog import/adoption, BPM review/referral/adoption and related-object registries; F011, F012. |
| Risks, controls, compliance, evidence and findings | Reviewed | Risk scope, SCF ingestion/baselines, assessment workflow, independent review, evidence validation, dispositions, external audits, diligence and report generation; F013. |
| Projects, tasks, scheduling, Scrum and PPM | Reviewed | Task adapters/reconciliation, assignment, hierarchy, Scrum/PPM, calendars/dependencies and schedule/Gantt preview/apply; F004, F008, F014. |
| Acquisition, contracts, suppliers, service management | Reviewed | Acquisition scope, execution ledger, contract/API totals, alerts, supplier evaluation, service policies/benefits/outcomes; F001, F006, F007. |
| Releases, change management and execution | Reviewed | Approval, readiness, rollback, activation, dispatch/callback, transport and closure transitions; F010. |
| Integrations, imports/exports, webhooks and background jobs | Reviewed | Workers/retries, import/export scope, integration authorization, GLPI reconciliation/writeback, notifications and pinned outbound requests; F001, F003–F005, F009. |
| Routes, APIs, templates, frontend and localization | Reviewed | Cross-module entry points, scoped forms/API references, dashboard/task filtering, BPM/form-section/project frontend and translation loading; F015. All 244 templates compiled and JavaScript/CSS builds passed. Browser interactions were not exercised. |
| Migrations, configuration, deployment and operations | Reviewed | Django checks/migration drift passed; settings, compose/proxy, runtime privileges, backup/restore/bootstrap/upgrade/rollback, monitoring and health checks inspected. Historical migrations have partial runtime coverage only. No live deployment. |
| Broad tests and targeted reproductions | Reviewed; partial broad run | All 15 findings reproduced: 18 focused checks passed. Default SQLite suite interrupted after 44m10s: 4,332 passed, 2 failed, 1 setup error. The two failures reproduced separately; the migration passed in a fresh isolated database. See analysis below. |

## Confirmed findings

### F001 — P2 — Contract exports combine read scope with an export grant from a different unit

- **Location:** `governance/services/exports.py:39` (`_contract_rows`), `:108` (`_generate_export`) and `:149` (`request_export`).
- **Trigger:** Give one user contract read/export permission in unit A and contract read permission only in unit B. Request a contract export with no selected unit, or select B.
- **Observed code path:** `request_export()` and `_generate_export()` check export permission without a unit. `_contract_rows()` then uses `scope_queryset()` with the model's default **read** capabilities, so contracts from B enter the generated file although the user lacks export permission there.
- **Impact:** Unit-scoped export restrictions are bypassed across CSV, XLSX and PDF. The user can read these contracts interactively, but cannot legitimately perform the separately controlled export operation in B.
- **Verification:** Runtime reproduction generated a CSV containing both A and B while `has_action_capability(..., unit_id=B)` returned false for export. See `test_f001_export_includes_unit_without_export_permission` in the reproduction artifact.
- **Correction direction:** Intersect row selection with the units granting the exact export action, and validate an explicitly requested unit against that same action scope.

### F002 — P1 — Proxy submission lets the original editor approve their own publication

- **Location:** `governance/services/publication.py:156` / `:171` (reviewer validation), `:601` (submission) and `:803` (reassignment).
- **Trigger:** Editor A prepares a draft and also has review/approve/publish capabilities. User B, with update and reassign capabilities, submits A's draft and designates A as reviewer.
- **Observed code path:** Submission explicitly permits B to act for the current editor, but reviewer validation excludes only B (`submitted_by`). Approval likewise checks only the submitter; A remains `updated_by` and can approve the snapshot A prepared. Reassignment uses the same incomplete exclusion.
- **Impact:** The independent editorial review safeguard is bypassed. Custom roles legitimately allow the capability combination, so built-in role separation does not prevent this flow.
- **Verification:** Runtime reproduction prepared the draft as A, submitted it as B, and successfully approved it as A; the resulting snapshot's `approved_by_id` equals the publication's original `updated_by_id`. Existing self-approval tests cover direct submission only.
- **Correction direction:** Exclude both the actual draft editor and the submitter at reviewer selection, reassignment and final approval, retaining durable authorship for the draft under review.

### F003 — P1 — A unit-scoped audit export grant exposes other users' exports across all units

- **Location:** `governance/management_views/operations.py:331`, `:366` and `:378` (export list, detail and download).
- **Trigger:** User A has contract read/export and audit read/export grants in unit A only. User B generates an export containing contracts from unit B.
- **Observed code path:** `_can_export_contracts()` and the audit exception both use `unit_id=None` (any assignment). The audit exception removes the owner restriction entirely; there is no intersection with the export's units or the current contract authorization.
- **Impact:** A can list, inspect and download B's export even without read access to B's contracts. UUID knowledge is not required because the export list exposes the available records.
- **Verification:** An authenticated Django-client GET to `management:export-download` returned HTTP 200 and B's synthetic contract data for A, despite a false contract-read check for B.
- **Correction direction:** Restrict the all-users exception to an explicitly global audit grant, or persist the export's covered scope and authorize every covered unit at listing and download time. Recheck retained access for previously generated exports as well.

### F004 — P1 — Operational tasks bypass job-detail restrictions and copy unsanitized integration errors

- **Location:** `work/reconciliation.py:229` (raw error copy) and `work/source_adapters.py:110` (source access); compare job authorization and redaction in `governance/management_views/operations.py`.
- **Trigger:** A GLPI synchronization job reaches `DEAD` with business data or credential-bearing text in `last_error`. A user has global task read and queue read access but lacks synchronized-data/integration access.
- **Observed code path:** Reconciliation copies `job.last_error[:2000]` verbatim into a task description. That task's adapter checks only `operation.jobs.read`; `can_view_task()` grants access to operational tasks once that check succeeds. The original job page requires additional integration/data grants and sanitizes the error.
- **Impact:** The task list/detail/API becomes an alternate route to restricted integration error contents, including values deliberately redacted on the queue page.
- **Verification:** Runtime reproduction confirmed `_can_view_job(actor, job)` is false, but both `can_view_task()` and the task queryset authorize the derived task; its description retains the synthetic restricted error value.
- **Correction direction:** Delegate operational-task access to the source job's authorization and sanitize copied error text using the same policy as the job view. Apply this to existing task snapshots as well.

### F005 — P2 — Notification emails contain relative paths instead of usable application links

- **Location:** `governance/jobs.py:103` (email body), with relative-link producers in `governance/services/review_support.py`, `governance/services/contracts.py` and `work/services.py`.
- **Trigger:** A normal review, task assignment or contract alert is emailed.
- **Observed code path:** Producers store `reverse(...)` paths such as `/manage/.../`; the email handler inserts `notification.link` directly into a plain-text body without an application origin.
- **Impact:** Recipients cannot follow the notification from their email client to the relevant application record. This affects the ordinary notification-to-action flow across modules.
- **Verification:** The local-memory mail backend captured a generated email ending with `/manage/operation/queue/`, without an HTTPS origin. No real email was sent.
- **Correction direction:** Resolve internal paths against a configured canonical public application URL before composing email, preserving already absolute links.

### F006 — P2 — Closed and explicitly non-renewable contracts still generate renewal alerts

- **Location:** `governance/services/contracts.py:96` (scheduler selection), compared with `contract_renewal_state()` and `Contract.renewal_state`.
- **Trigger:** Keep the record active for consultation, set contract status to `CLOSED` or `WILL_NOT_RENEW`, and retain an end date inside an alert threshold plus an active manager/inspector assignment.
- **Observed code path:** The state helpers correctly return `NO_RENEWAL`, but the scheduler filters only the separate `active` flag and date, ignoring contract status.
- **Impact:** The system creates renewal notifications and email jobs for contracts whose renewal flow has explicitly ended, contradicting the dashboard and contract detail state.
- **Verification:** Both `CLOSED` and `WILL_NOT_RENEW` parameterized cases returned `NO_RENEWAL` from the model while `schedule_renewal_alerts()` created a notification. Closing does not clear the separate active flag.
- **Correction direction:** Apply the established no-renewal state rule in the scheduler before generating notifications.

### F007 — P2 — Moving a contract instrument leaves the original contract's value and expiry stale

- **Location:** `governance/signals.py:142` (single-parent refresh), `governance/api.py:718` (update), and `governance/serializers.py:733` (writable parent).
- **Trigger:** PATCH an existing instrument's writable `contract` field from contract A to contract B, with inspection update permission in both scopes.
- **Observed code path:** The serializer/model allow reparenting and the API checks both old and new access. After saving, the signal recalculates only `instance.contract` (B). Contract A retains `current_value` and `current_end_date` derived from the instrument that no longer belongs to it.
- **Impact:** Contract balances, dashboards, exports and renewal alerts can continue using incorrect values and dates indefinitely after an otherwise successful API edit.
- **Verification:** An authenticated DRF PATCH returned HTTP 200. A then had zero instruments, but both A and B still reported value 100 and expiry 2027-01-01 from the same moved instrument.
- **Correction direction:** Make the instrument's parent immutable, or capture and recalculate both old and new contracts atomically when moving an instrument.

### F008 — P1 — Source-backed tasks expose restricted planning-need titles

- **Location:** `work/source_adapters.py:76` (broad read gate), `work/reconciliation.py:80` (materialization) and `governance/services/responsibilities.py:1046` (source collection).
- **Trigger:** Reconcile the responsibilities of a requester who owns a restricted draft/returned planning need. Another user has task read/update and ordinary planning read in that unit, but no restricted-planning access.
- **Observed code path:** Reconciliation copies the need's code and title into a task. Its source adapter checks only a domain read grant; it never loads the need or applies `can_view_cycle(..., restricted=True)`. Task managers consequently pass both detail and queryset authorization even though the planning workspace filters out that need.
- **Impact:** Confidential planning titles and the existence of restricted needs leak through the task workspace/API. The same generic adapter should also be audited for other source-specific visibility rules.
- **Verification:** Real responsibility reconciliation created the restricted need's task. The second user failed `can_view_cycle(..., restricted=True)` but passed task detail/queryset authorization and could read the synthetic confidential title.
- **Correction direction:** Authorize against the actual source object, including restricted visibility, before exposing its task or copying sensitive fields into accessible lists.

### F009 — P2 — A failed GLPI preflight read permanently strands an unsent governance update

- **Location:** `integrations/operations.py:314` (persisting VERIFYING before preflight) and `:334` (retry rejection).
- **Trigger:** A queued update's first `client.list()` request fails temporarily, before `client.create()` has been attempted. Retry the background job after GLPI recovers.
- **Observed code path:** The handler persists `VERIFYING` before constructing the client or reading existing follow-ups. On retry, `can_send` is false. Even a successful empty reconciliation now raises “remote result remains unconfirmed” instead of sending the update. All later retries behave the same way.
- **Impact:** A temporary read/network failure prevents an otherwise valid governance writeback from ever being sent; automatic job retries cannot recover it.
- **Verification:** A fake GLPI client's first read failed and its retry returned an empty list. Both handler attempts failed, the update remained `VERIFYING`, and `create()` was never called. No external GLPI request was sent.
- **Correction direction:** Distinguish preflight failure (safe to retry sending) from an ambiguous POST outcome, persisting the uncertain-send state immediately before the write attempt.

### F010 — P1 — Deactivating a completed release strands the stage outside the reactivation flow

- **Location:** `governance/services/release_activation.py:40` (release-state gate), `:69` (start without reopening) and `:118` (completion).
- **Trigger:** Complete a release with an activation-required stage, deactivate that accepted stage, then attempt to activate it again during an otherwise valid window.
- **Observed code path:** Deactivation accepts an `ACCEPTED` stage even when its release is `COMPLETED`. Unlike `releases.start_execution()`, `start_activation()` never reopens the release or clears `completed_at`. Successful deactivation leaves the stage `DEPLOYED` and its version unavailable, while the release remains `COMPLETED`. `validate_activation(..., "ACTIVATE")` subsequently rejects the release because only `APPROVED`/`RUNNING` are accepted.
- **Impact:** A supported deactivation leaves contradictory release/stage state and blocks the corresponding reactivation workflow. This can prevent restoration of service availability through the same authorized stage.
- **Verification:** A fixture release completed deployment, acceptance and activation. A successful simulated deactivation callback left its release `COMPLETED`, stage `DEPLOYED` and availability unset; reactivation validation then rejected the release. No real deployment occurred.
- **Correction direction:** Reopen the release consistently when starting availability-changing operations, and derive completion from the resulting stage states; verify deactivate/reactivate and failure recovery paths.

### F011 — P2 — Linking a compliance control to a BPM cycle raises an uncaught field error

- **Location:** `governance/services/bpm.py:395` (invalid query) and `:412` (invalid scope attribute), reached by `governance/bpm_views.py:465` (`referral`) and cycle rendering.
- **Trigger:** Open the BPM referral form for a control (`kind=control`) or render a cycle containing a control reference.
- **Observed code path:** `related()` calls `ProgramControl.objects.filter(program__in=...)`. `ProgramControl` has a `baseline` foreign key; its program is `baseline.program`, with no `program` field or property. Django raises `FieldError` while constructing the queryset. The subsequent scope validation also incorrectly accesses `target.program.unit_id`.
- **Impact:** The advertised control-to-process traceability flow fails with HTTP 500. Existing control references can also break cycle/detail rendering when their access is checked.
- **Verification:** Calling `bpm.related(actor, ProgramControl)` raised `FieldError: Cannot resolve keyword 'program' into field`, before any control could be selected. The HTTP impact follows from the uncaught helper invocation in the view.
- **Correction direction:** Use `baseline__program` in the queryset and `target.baseline.program.unit_id` for the scope check, with coverage for opening, linking and displaying a control reference.

### F012 — P1 — Integrated planning assessment pages fail for users without global compliance scope

- **Location:** `governance/release_api.py:124` (invalid generic scope), `governance/services/planning_assurance.py:57` / `:96`, `governance/service_management_api.py:36`, and `governance/planning_assurance_views.py:22` (form entry point).
- **Trigger:** Open an integrated solution assessment form or its workspace as a planning-team member whose compliance access is unit-scoped (or absent), or apply an active unit filter.
- **Observed code path:** The assessment's `controls` relation is a `ProgramControl` queryset. The generic related-object chain falls through to `scope_queryset(..., field="unit_id")`; that model has no direct `unit_id`. Non-global authorization and active-unit filtering therefore construct an invalid query. `assessment_form()` always configures this field, and `visible_assessments()` always applies its source visibility check, even when no controls are selected.
- **Impact:** Normal scoped planning users receive HTTP 500 before they can prepare or view required integrated assessments. Global unfiltered fixture users hide the defect in existing service tests.
- **Verification:** Instantiating the actual integrated-assessment form as a user with scoped planning/compliance read grants raised `FieldError: Cannot resolve keyword 'unit_id'`. Registry smoke also reached the same failure through architecture, planning-value and service-management related-object helpers.
- **Correction direction:** Resolve controls through `baseline__program` and `compliance.permissions.scoped_programs()`, consistently with compliance authorization and the active-unit selector. Cover unit-scoped and zero-compliance-grant planning users.

### F013 — P2 — Compliance reviewer notifications combine permissions from unrelated unit assignments

- **Location:** `compliance/services/workflow.py:83` and `compliance/services/diligences.py:66` (separate capability and unit joins).
- **Trigger:** Give a user compliance review permission only in unit B and any unrelated role in unit A. Submit an unassigned assessment or trigger a reviewer/escalation notification in A.
- **Observed code path:** The capability predicate and unit predicate are applied in separate `.filter()` calls over the reverse `role_assignments` relation. Django creates separate joins, allowing the B reviewer assignment to satisfy one condition and the unrelated A assignment to satisfy the other.
- **Impact:** The user receives reviewer notifications for A despite failing `can_review_program()` there, disclosing workflow metadata and directing them to actions they cannot perform. The same mismatch affects diligence notifications.
- **Verification:** Runtime reproduction confirmed that both recipient querysets include the user while `can_review_program(user, unit_a_program)` is false. Only local recipient selection was exercised; no notifications were sent to real users.
- **Correction direction:** Constrain capability, active role and unit on the same assignment join, or use an `Exists` subquery; reuse the correctly scoped reviewer-query helper where appropriate.

### F014 — P1 — Central task reassignment bypasses source-module authorization and reviewer validation

- **Location:** `work/source_adapters.py:84` (direct source mutation), `work/permissions.py:281` and `work/services.py:802`; compare `governance/services/publication.py:803`.
- **Trigger:** Reconcile a publication awaiting review into a source-backed task. Give an actor task reassignment and publication read permissions, but no publication reassignment permission. Assign the task to an active user who is not an eligible publication reviewer.
- **Observed code path:** The central task checks task reassignment plus the source's broad read permission. Its generic adapter then directly sets `Publication.reviewer` and saves it. It does not call the source service, which requires publication-administrator scope, a justification and an eligible independent reviewer. The publication model does not implement those service-level checks.
- **Impact:** Task managers can change protected business responsibility assignments outside their source-module authority and leave the publication review assigned to someone unable to complete it. The generic adapter affects several other source models and needs a model-specific authorization audit.
- **Verification:** Runtime reproduction first confirmed that the publication service rejects the actor's reassignment. After real responsibility reconciliation, `assign_task()` successfully changed the publication's reviewer to an active user with no role grants. Log: `reproductions-14.log`.
- **Correction direction:** Delegate each assignment to the source module's authorized reassignment service, preserving reviewer eligibility, segregation, state rules, justification and transition history; reject unsupported assignments explicitly.

### F015 — P3 — Process-catalog filters and adoption labels ignore the user's language

- **Location:** `core/list_filters.py:45`, the `choice_filter()` default `empty_label=gettext("All")`, used without an override at `governance/management_views/catalog.py:311`; also `governance/process_reference_views.py:205`–207 (`AdoptionForm` labels).
- **Trigger:** Start/import the application in English, then open the process catalog or reference-adoption form under Portuguese or Spanish.
- **Observed code path:** The default argument and class-level field labels call eager `gettext()` at module import. Later requests reuse those already translated strings instead of resolving them in the request's active locale.
- **Impact:** The three catalogue filters display English “All”, and the adoption fields retain “Unit”, “Owner” and “Next revision” in otherwise localized pages. Any language active at import can become the stuck language.
- **Verification:** Authenticated GETs of the actual process catalog with Portuguese and Spanish user preferences returned HTTP 200, but all three filters (`classification_level`, `parent`, `owner`) contained `All` instead of `Todas` / `Todos`. Both parameterized cases also reproduced the English `AdoptionForm.base_fields` labels despite available translations; see `reproductions-final.log`.
- **Correction direction:** Use lazy translations for defaults and class-level labels, or resolve a `None` default with `gettext()` inside the filter function.

## Validation log

- Initial inspection: staged process-reference/catalog work exists; no unstaged application diff at review start.
- During review, another workspace action committed the original 89-file catalog change as `66c2f40f2c0f086376222d65d53643fd3f0ccfc3` (28,249 insertions, 18 deletions). This review made no commit; its tracked application files remain unchanged.
- First focused reproduction run: **7 passed** (F001–F006, including both F006 statuses), using an isolated SQLite database and local-memory email backend. Assertions reproduce the defective behavior; they are evidence, not fixed regression tests. Log: `artifacts/tests/codebase-review-2026-09-22/reproductions-2.log`.
- Ruff: passed. Django system check: no issues. Migration drift check: no changes detected.
- F007 and F008 runtime reproductions passed, including a real DRF PATCH for instrument reparenting and reconciliation of a restricted planning need into tasks. F009 passed with a fake GLPI client failing only the initial read; zero write requests occurred across both attempts. Logs: `reproductions-3.log` and `reproductions-5.log` in the same artifact directory. Intermediate reproduction harness failures (incorrect capability names and an omitted fixture status) were corrected; these were not application defects.
- Final combined F001–F015 reproduction run: **18 passed, 3 warnings in 9.17s**, comprising **17 defect cases** (F006 has two statuses; F015 has two locales) and one exploratory related-model registry check. The registry check records helper failures and is not a claim that every related-object flow works. Warnings concern Django's transitional URL setting and ldap3/pyasn1 deprecations.
- All **244 first-party HTML templates compiled** successfully. This checks template syntax/loading, not every rendering context or browser interaction.
- JavaScript/esbuild and Tailwind CSS builds passed with outputs redirected to the ignored review artifact directory, preserving tracked bundles.
- Bandit scanned **153,010 Python lines**, with no scan errors, and emitted **17 alerts** (15 low severity and 2 medium). The repository's medium-severity/medium-confidence gate would reject `core/semver_migration.py:40` (B608). Manual inspection found quoted table/column identifiers sourced from the fixed migration specification, not request input; this is retained as a tooling-gate issue, not counted as a demonstrated SQL-injection defect. The other alerts concern a lower-confidence migration query, XML imports with actual parsing delegated to `defusedxml`, empty/session-key constants, demo-only credentials, and operator subprocess calls. The SAST result must not be described as a clean pass.

### Broad-suite failures and validation gaps

The default run was deliberately interrupted after **44m10s** to inspect failures during its expensive historical-migration block. It recorded **4,332 passed, 2 failed, 1 error, 111 warnings**. This is a partial run, not a passing full-suite result. The error occurred before interruption; the final `KeyboardInterrupt` records the deliberate stop.

1. `tests/integration/test_it_processes.py::test_management_menu_and_process_crud` fails before its CRUD steps because it expects the service-architect persona to see three governance menu labels: guiding documents, decisions and organization. The current `governance_navigation_items()` hides those entries for this persona. An isolated HTTP check confirmed that the process list and reference catalog both return 200 and that the contextual catalog link exists. This is an outdated broad-menu expectation; the test's later CRUD steps remain unverified by that failing test.
2. `tests/integration/test_navigation_ui.py::test_every_html_list_route_has_a_registered_navigation_destination` identifies the new `management:process-reference-list` route missing from `NAVIGABLE_LIST_DESTINATIONS` at `core/navigation.py:389`. The route is present in the runtime `ROUTES` map and is reachable through `_process_catalog_tabs.html`; the omitted list registry is used by test coverage, not the runtime navigation path. Add it to the registry so generic list checks cover the new destination. Both integration failures reproduced in isolation (`broad-failures-isolated.log`).
3. `tests/migrations/test_process_reference_migration.py::test_process_identity_survives_reference_migration_roundtrip` errors during pytest/Django setup, before its migration body, while `serialized_rollback=True` restores `django_content_type`: duplicate `(app_label, model)`. A fresh-database isolated rerun **passed in 130.67s**, including the migration round trip and identifier-preservation assertions (`migration-isolated.log`). The broad failure is consistent with sequence-dependent fixture restoration; the exact predecessor sequence was not minimized. It is not evidence of a failed application migration.

These integration-test/registry and fixture issues are retained here separately from the 15 confirmed application findings.

### Reproduction artifacts and commands

Local evidence is retained under `artifacts/tests/codebase-review-2026-09-22/` (ignored by Git). The Markdown report is the durable requested deliverable; these local logs and the disposable harness are not staged application tests.

- `test_review_reproductions.py`: executable reproductions for every finding, plus one exploratory related-model registry check.
- `review_settings.py`: isolates reproductions in `/tmp/govtic_review_20260922.sqlite3`, separate from the broad suite and application databases.
- `reproductions-final.log` / `.xml`, `reproductions-15.log`: focused verification evidence.
- `portable.log` / `.xml`: interrupted default-suite evidence.
- `broad-failures-isolated.log`, `broad-triage.log`, `migration-isolated.log`: analysis of the default-suite failures.
- `ruff.log`, `django-check.log`, `migration-drift.log`, `template-compile.log`, `frontend-build.log`, `css-build.log`: supporting checks.
- `bandit.json` / `bandit.log`: complete static-security scan and its alerts.

Run the disposable reproductions from the repository root:

```sh
PYTHONPATH="$PWD/artifacts/tests/codebase-review-2026-09-22:$PWD" \
  .venv/bin/python -m pytest -n0 --ds=review_settings --reuse-db \
  artifacts/tests/codebase-review-2026-09-22/test_review_reproductions.py -s
```

The private reuse database is consumed sequentially only. The broad suite uses the repository's default fresh SQLite test databases with eight workers; it does not use `--reuse-db`:

```sh
.venv/bin/python -m pytest \
  --junitxml=artifacts/tests/codebase-review-2026-09-22/portable.xml
```

## Validation limits

- The default suite did not complete; remaining tests and historical migration cases are not claimed as validated. The observed failures are documented separately above.
- PostgreSQL-specific constraints, advisory locks, row-lock races and production privilege checks were inspected but not executed against PostgreSQL.
- Browser, real GLPI, SMTP, LDAP, release-executor and deployment scenarios were not run. External clients used by reproductions were faked or captured locally.
- No production data was accessed for reproductions. No bug fixes, staging, commits or deployment were performed by this review.
- The report captures confirmed reachable defects. Suspected issues without sufficient evidence are not counted; generated assets, reference datasets and third-party packages were not independently audited line by line.
