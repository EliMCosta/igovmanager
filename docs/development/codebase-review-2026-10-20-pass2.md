# Application code review, second pass — 2026-10-20

Continuation of [codebase-review-2026-10-20.md](codebase-review-2026-10-20.md) (findings F01–F06). Finding numbers continue from F07 so the two reports can be merged.

## Review baseline

- Repository: GovTIC, commit `222de4abeea793a07b349ab6bc902204b6ce9134`, `dev` branch.
- Method: eleven area reviews (core; governance acquisition/finance, planning, BPMS/process, GRC/operations, API/forms; compliance; work services; work views/API; integrations/deploy; templates/frontend). Each reviewer read the risky code of its area, tested hypotheses against existing guards, and recorded a finding only with executable evidence (a disposable test asserting the correct behavior that fails on the current code) or, where execution is impossible, a complete call-path trace labelled "traced only". I re-ran every reproducer before adding the finding here.
- Neither the reviewers nor I changed application code. While the reviews ran, a separate session applied uncommitted fixes for F01–F06 to the same working tree (see [codebase-fixes-2026-10-20.md](codebase-fixes-2026-10-20.md)). Only F18 sits in a file those fixes changed (`work/task_query.py`, the same `condition()` function as the F04 repair); the other findings are in code they do not touch. I re-ran every reproducer below against the tree as it stood at 08:12 on 2026-10-20, after those edits (all still fail; the control tests pass), so the findings hold on the tree with those fixes, and F18's negation logic is not part of what the fixes changed. F15 is the exception: the reviewer ran it on PostgreSQL and I checked its code path without re-running it.
- Reproducers live under `artifacts/codebase-review-2026-10-20/pass2/<area>/` (git-ignored).

## Confirmed findings

36 findings, **13 P2** and **23 P3**, no P1. Each was added when its reproducer had been re-run.

| ID | P | Behavior | Location |
| --- | --- | --- | --- |
| F07 | P2 | Anonymous forged callback completes a manual release execution | `integrations/release_transport.py:433-516` |
| F08 | P3 | Failed `rollback` erases the state a second `rollback` needs | `deploy/operations.py:404,658` |
| F09 | P2 | Unit program's inherited central control stays "retest due" | `compliance/services/programs.py:211` |
| F10 | P3 | Report API returns the export content without the export permission | `compliance/api.py:1561` |
| F11 | P3 | Non-numeric reviewer id gives 500 (procedures, GRC, supplier evaluation) | `compliance/review_api.py:72` and others |
| F12 | P2 | Service with a live public page can be retired after a re-draft | `governance/services/portfolio.py:117` |
| F13 | P2 | Capacity ingest crashes on a steady fractional metric | `governance/services/service_management.py:817` |
| F14 | P3 | NUL byte in public search `q` gives 500 on PostgreSQL | `governance/public_views.py:46` |
| F15 | P2 | Login failure with a username over 64 characters gives 500 on PostgreSQL | `core/signals.py:115` |
| F16 | P2 | Required custom fields not enforced when completing a project task | `work/services.py:1409` |
| F17 | P2 | Dates plus estimated hours in one save gives 500 | `work/scheduling.py:210` |
| F18 | P3 | Negated custom-field filters drop tasks without a value | `work/task_query.py:213` |
| F19 | P3 | Routine `interval` and `due_after_days` unbounded | `work/routine_models.py:166` |
| F20 | P3 | `isdigit()` then `int()` gives 500 on superscript digits | `governance/management_views/process_steps.py:409` |
| F21 | P3 | Null message-correlation expression becomes the key "None" | `governance/services/bpms_engine.py:1959` |
| F22 | P2 | Slow indicators cannot be recorded, so the period cannot close | `governance/services/planning.py:4861` |
| F23 | P2 | Daily regularization alerts for regularized authorizations | `governance/services/pdca.py:1117` |
| F24 | P3 | Overdue alerts ignore updates approved under earlier revisions | `governance/services/planning.py:6428` |
| F25 | P3 | Urgent-authorization API gives 500 for decision fields | `governance/pdca_api.py:131` |
| F26 | P3 | Monitoring periods drift; 13th sliver period | `governance/services/planning.py:4799` |
| F27 | P2 | Undated addendum ignored for the contract's current value | `governance/models/contracts.py:265` |
| F28 | P3 | Money form fields give 500 for ~27-digit amounts | `core/fields.py:20` |
| F29 | P3 | Ledger import cannot address a contract number containing "/" | `governance/services/finance_imports.py:154` |
| F30 | P3 | Ledger import gives 500 on a 4,300+ digit fiscal-year cell | `governance/services/finance_imports.py:180` |
| F31 | P3 | Finance pages give 500 for a settlement dated near 9999-12-31 | `governance/services/finance.py:648` |
| F32 | P3 | PATCH with a null parent on an acquisition item gives 500 | `governance/services/acquisitions.py:778` |
| F33 | P2 | Approved continuity plan can be moved out of scope over the API | `governance/api.py:3385` |
| F34 | P2 | Applications and configuration items hard-deletable over the API | `governance/api.py:696` |
| F35 | P3 | OAuth code replay keeps the issued key at the key limit | `governance/mcp_oauth.py:281` |
| F36 | P3 | Ten API actions give 500 for a non-object JSON body | `governance/api.py`, `governance/grc_api.py` |
| F37 | P2 | Portfolio-management page shows a hidden project description | `templates/management/ppm_dashboard.html:30` |
| F38 | P3 | Wrong-type `custom_values` gives 500 on tasks and routines | `work/custom_fields.py:71` |
| F39 | P3 | Publication preview shows an empty "Term and renewal" row | `templates/management/_publication_preview.html:112` |
| F40 | P3 | External report findings "Status" column always empty | `templates/compliance/external_report_detail.html:71` |
| F41 | P3 | "Address to request" hint asks for an e-mail in a URL field | `governance/forms.py:604` |
| F42 | P3 | Mistranslated English source strings | `templates/compliance/program_detail.html:32` and others |

### F07 — P2: an anonymous forged callback can complete a manual release execution

**Confirmed by executing the real endpoint** (re-run by the reviewer and again by me). `release_callback` and `release_artifact` (`integrations/release_transport.py:433-462`, `:474-516`) are `AllowAny` and authenticate a request only by comparing it with `signature(operation.executor.secret, ...)`. `ReleaseExecutor.clean` (`integrations/release_models.py:46-58`) demands a 32-character secret only for non-manual executors, so a manual executor is stored with `secret=""`. Manual executions are created directly in `VERIFYING` (`governance/services/releases.py:1317-1325`), which `apply_callback` accepts, and nothing in the callback path checks `executor.manual`.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/integrations-deploy/test_manual_callback.py::test_manual_executor_execution_cannot_be_finished_by_anonymous_forged_callback`. With a manual executor and a `VERIFYING` execution, an anonymous POST to `release-callback` carrying `sha256=HMAC(key=b"", timestamp + "." + body)` and a final SUCCEEDED body returns **202**; the execution becomes `SUCCEEDED` and the stage `DEPLOYED`. Expected: 401/403/404/409 and the execution stays `VERIFYING`.

**Impact:** anyone who knows an execution UUID (visible to every user who can read the release) can mark a manual deployment as done without logging in. That writes installed versions and bypasses the operator confirmation in `resolve_execution` (execute permission, performer, window). The same empty-key signature also lets the caller download the artifacts of RUNNING/VERIFYING executions through the artifact endpoint. Precondition: a manual executor exists.

**Correction direction:** reject callback and artifact requests for manual executors (or any executor with an empty secret) before comparing signatures; also refuse empty keys in `signature()`.

**Evidence:** reviewer notes in `artifacts/codebase-review-2026-10-20/pass2/integrations-deploy/FINDINGS.md`.

### F08 — P3: a failed `rollback` erases the state a second `rollback` needs

**Confirmed by executing the real `Operations` class** with container commands stubbed and the database restore forced to fail. `upgrade()` records `previous_image` in the state file. `rollback` (`deploy/operations.py:658-662`) calls `restore()`, whose first destructive step replaces the whole state with `{"status": "restore_in_progress", "set", "image"}` (`:404`), dropping `previous_image`. Any failure after that point leaves services stopped and the state unusable by `rollback`.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/integrations-deploy/test_rollback_state.py::test_rollback_can_be_retried_after_a_failed_rollback`. First attempt: `RuntimeError("Database restore failed; services remain stopped")`, state now `restore_in_progress` without `previous_image`. Second attempt: `KeyError('previous_image')`; expected: the retry reaches the restore again.

**Impact:** during an incident (failed upgrade followed by a failed first rollback, services stopped) the documented one-command recovery is unavailable and fails with an unhelpful `KeyError`. Recovery stays possible by hand (`restore` with `CONFIRM_RESTORE` and `GOVTIC_IMAGE` set), so this is operational friction at the worst moment, not data loss.

**Correction direction:** merge into the existing state instead of replacing it, or carry `previous_image` into the `restore_in_progress` state.

### F09 — P2: a unit program's inherited central control stays "retest due" after the parent retests it

**Confirmed by executing the services** (reviewer run, re-run by me). A unit program's row for a `CENTRAL` control copies `next_due` from the parent's row only when the row is first created (`compliance/services/programs.py:211`). The parent program does the real assessment; `_advance_next_due` (`compliance/services/workflow.py:423-440`) moves only the assessed program's own active/draft rows, never the units' copies. A unit program does not schedule `CENTRAL` rows (`schedulable_controls`, `programs.py:561-566`), so nothing ever refreshes the copied date. `effective_control_rows` then reads the parent's fresh approval for the result but flags the row `retest_due` from the stale date (`compliance/services/dashboard.py`, `"retest_due": bool(item.next_due and item.next_due < today)`), and `compliance_posture` drops a retest-due row from `evaluated` and `coverage`.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/compliance/test_central_due.py::test_unit_central_control_not_flagged_retest_due_after_parent_retests`. After the parent approves its retest: `parent next_due 2027-10-20, child next_due 2026-10-19, child retest_due True, evaluated 0, coverage 0`. Expected: `retest_due False`, evaluated 1.

**Impact:** every unit program that inherits a recurring central control reports it as overdue for retest, with zero coverage for it, from the day the copied date passes, even though the central team keeps retesting on schedule. The active baseline is immutable and `create_next_baseline` copies the stale date forward, so the unit cannot clear it.

**Correction direction:** derive the due state of inherited `CENTRAL` rows from the source (parent) row, or advance the same-control rows of every child program in `_advance_next_due`.

### F10 — P3: the report API returns the full export content to readers who lack the export permission

**Confirmed through the API** (reviewer run, re-run by me). The web view and `/reports/{id}/download/` require `can_export_program`, but `GET /api/v1/management/compliance/reports/{id}/` (`ReportViewSet`, `compliance/api.py:1561-1613`) serializes `snapshot`, `filename` and `sha256` (`compliance/serializers.py:811-836`) for anyone who can read the program. The snapshot is the complete export payload: approved results with justification, executors and approvers, all findings, and the evidence manifest.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/compliance/test_report_snapshot.py::test_reader_without_export_gets_no_export_content_from_report_api`. A built-in Reader (`can_export_program` false): `/download/` returns 400, the detail endpoint returns 200 and contains `"CONFIDENTIAL DEFICIENCY TEXT"` inside `snapshot.results`.

**Impact:** the export gate can be bypassed to take a program-wide bulk extract. The underlying records are individually readable by the same user, so only the bulk/export restriction is defeated.

**Correction direction:** omit `snapshot`, `filename` and `sha256` from the serializer unless `can_export_program` holds.

### F11 — P3: a non-numeric reviewer id returns HTTP 500 when submitting a procedure revision

**Confirmed through the API** (reviewer run, re-run by me). `compliance/review_api.py:72` and `compliance/review_views.py:67` look the reviewer up with `get_object_or_404(get_user_model(), pk=request.data.get("reviewer"))`. The user model has an integer primary key, so a non-numeric value raises `ValueError` ("Field 'id' expected a number but got 'abc'"), which neither the view nor `core.api.exception_handler` maps to a client error. The sibling lookups use UUID keys and raise a handled `ValidationError`.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/compliance/test_revision_api.py::test_submit_with_malformed_reviewer_id_is_a_client_error`. `POST .../procedure-revisions/{id}/submit/` with `{"reviewer": "abc"}` raises the `ValueError` (500); expected a 4xx.

**Impact:** a client mistake or probing produces a 500 and an error-log entry; no data effect.

**Correction direction:** validate `reviewer` through a serializer/form field, or catch `ValueError` and return 400.

**Same defect elsewhere** (found independently by the API/forms reviewer; I re-ran the first): `governance/grc_api.py:240` (`submit` on GRC reports; `pass2/gov-api-forms/test_b.py::test_grc_report_submit_with_malformed_reviewer_is_a_client_error` returns 500 for `"abc"`, `"1.5"` and `"[1]"`), `governance/grc_views.py:387` and `:390`, and the supplier-evaluation reassign view `governance/management_views/supplier_evaluations.py:550` (that one is read, not run). A single helper for "look up a user from a posted id" would fix all of them.

### F12 — P2: a service whose public page is still live can be retired when its publication was re-drafted

**Confirmed by executing the services and the public view** (reviewer run, re-run by me). `retirement_blockers` (`governance/services/portfolio.py:117-120`) refuses to retire a `Service` only while its `Publication` row is in state `PUBLISHED`. Pressing "Update draft" (`prepare_draft` in `governance/services/publication.py`) moves that row to `DRAFT`, and review/return move it to `REVIEW`/`RETURNED`, but the previously approved `PublishedSnapshot` (not withdrawn) stays public throughout. `transition_lifecycle(..., "RETIRED")` therefore succeeds in that window, and nothing withdraws the snapshot on retirement. The publication check also does not exist in the `ITProcess` branch of the function (traced only, not executed).

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-grc-ops/test_retire_published.py::test_service_with_live_public_page_can_be_retired_when_its_publication_was_redrafted`. The control (retire while `PUBLISHED`) is refused. After the re-draft: `retired = True | lifecycle = RETIRED | public page after retirement = 200`.

**Impact:** the public portal and open-data export keep advertising a retired service until someone happens to withdraw the page, with no warning to the owner. The window is open whenever an editor has a draft in progress, which is the normal state of a page being maintained.

**Correction direction:** base the blocker on the live snapshot (`PublishedSnapshot` not withdrawn) for services (and processes), or withdraw the live snapshot as part of retirement.

### F13 — P2: capacity ingestion crashes on a steady, healthy metric (`OverflowError`)

**Confirmed by executing `ingest_capacity`** (reviewer run, re-run by me). `forecast_capacity` (`governance/services/service_management.py:797-820`) fits a line with `statistics.linear_regression` and returns early only when `slope <= 0`. For a flat series with a non-integer value, floating-point error leaves a tiny non-zero (sometimes positive) slope, about 1e-27. The projected date `(threshold - intercept) / slope * 86400` is then astronomically large and `datetime.fromtimestamp` raises `OverflowError`. Nothing catches it; `ingest_capacity` is atomic, so the sample is rolled back and the API (`governance/service_management_api.py:160`) answers 500.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-grc-ops/test_capacity.py::test_flat_fractional_capacity_series_crashes_ingest`. Series of four equal values at random timestamps inside the forecast window, usage below the warning percent. This run: `5/60 steady series crash ingest, e.g. ('190.8', 'OverflowError', 'timestamp out of range for platform time_t')`; the reviewer saw 7/60. Expected: no exception and no forecast date.

**Impact:** a perfectly stable metric (for example a constant reading such as `478.4`) makes every further push of that metric fail. The feed retries the same event and the history stops growing until the value changes, which a steady metric will not do. Requires at least three points in the forecast window and usage under the warning threshold.

**Correction direction:** treat a slope whose projected date is out of range (or a slope below a small epsilon) as "no rising trend", for instance `if slope <= 1e-9` and a guard around `fromtimestamp`.

### F14 — P3: unauthenticated public search returns 500 when `q` contains a NUL byte (PostgreSQL)

**Confirmed against the running PostgreSQL testbed with read-only GETs** (reviewer run; I repeated the probe: `/services/?q=abc` → 200, `/services/?q=%00` → 500). `_public_query` (`governance/public_views.py:46-50`) only strips the value and checks its length. `_search_snapshots` (`:53-58`) then passes it to `title__icontains` and `search_text__icontains`; PostgreSQL rejects `0x00` in text parameters. The reviewer also saw 500 on `/contracts/?q=a%00b` and `/guiding-documents/?q=%00`. SQLite accepts NUL, so there is no pytest reproducer.

**Impact:** error-log noise and a trivial way to generate 500s on public, unauthenticated pages; no data exposure. The same raw-`q`-into-`icontains` pattern appears in authenticated management lists, so the fix is best made centrally.

**Correction direction:** strip NUL characters when reading query parameters (a shared helper or middleware), not per view.

### F15 — P2: a failed login with a username over 64 characters returns 500 on PostgreSQL, unaudited and unthrottled

**Confirmed by the reviewer on PostgreSQL 15 with a disposable database; I re-checked the code path statically but did not re-run the PostgreSQL test.** The login form accepts usernames up to 150 characters. The `user_login_failed` receiver `audit_login_failure` (`core/signals.py:115-125`) writes the typed name, cut at 150 characters, into `AuditEvent.object_id`, which is `varchar(64)` (`core/models.py:1450-1452`). PostgreSQL enforces the length (SQLite does not, so the SQLite suite cannot see it) and raises `DataError`. Django sends this signal from inside `authenticate()` and does not catch receiver exceptions, so the error escapes before `record_authentication_failure` runs.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/core/test_long_username.py::test_failed_login_with_long_username_is_a_normal_failure`, run with `--ds=tests.settings.postgres -n 0` and `POSTGRES_*` variables for a disposable server. `POST /account/login/` with a 100-character username and any password returns **500** (`value too long for type character varying(64)`); expected 200 with the normal invalid-credentials page.

**Impact:** for ordinary accounts the effect is a 500 and a missing `AUTH_LOGIN_FAILED` audit row. If an account's real username is longer than 64 characters, wrong passwords for it produce no audit row and no account/source throttle count, while the right password still logs in, so that account can be password-guessed without limit. Accounts with long usernames are uncommon, which limits the reach of the throttling bypass.

**Correction direction:** store a truncated or hashed value in `object_id` and keep the full text in `metadata`, or widen the column.

### F16 — P2: required custom fields are not enforced when a project task is completed

**Confirmed by executing `transition_task`** (reviewer run, re-run by me: `DID NOT RAISE ValidationError`). The project branch of `prepare_task_transition` (`work/services.py:1409-1444`) returns after `evaluate_project_transition` and `require_completion_note` without calling `missing_required`; only the non-project branch does (`:1525-1531`). Nothing else catches it: `Task.clean` validates custom values with `enforce_required=False`, and the code comments say required values are enforced "when the task is completed" (`work/services.py:1126`, `work/routines.py:263`, `governance/services/bpms_engine.py:2728,2970`). Generated tasks, routines, project templates and Gantt edits all rely on that completion check.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/work-services/test_ws.py::test_project_task_completes_without_required_custom_field`. Mark a project custom field required after the task exists (`custom_values == {}`), then `transition_task(action="done")` succeeds. Expected: "Fill in the required fields before completing: …".

**Impact:** every project task, including tasks generated by process templates and the process engine, can be completed with its required fields empty through the page, board, bulk action, Gantt or API. The "required" flag is honoured only at creation, so the data-quality rule the generated work depends on is silently bypassed.

**Correction direction:** call `missing_required(task)` for target `DONE` in the project branch (or inside `evaluate_project_transition`), as the non-project branch does.

### F17 — P2: editing a project task's dates and estimated hours in one save returns HTTP 500

**Confirmed through the service and the API** (reviewer run, re-run by me). `update_task` hashes the whole edit into the schedule-preview token: `review_mutation` (`work/scheduling.py:210-222`) converts dicts, UUIDs, lists, model instances and dates, but passes a `Decimal` through, and `fingerprint` (`work/project_services.py:828`) then calls `json.dumps` with no `default`. `estimated_hours` is a decimal field, so both the serializer and the edit form hand `update_task` a `Decimal`.

**Reproduction:** `test_ws.py::test_update_task_dates_and_estimate_together` raises `TypeError: Object of type Decimal is not JSON serializable`; `test_api_patch_dates_and_estimate_together` shows `PATCH /api/v1/tasks/<id>/ {"due_date": …, "estimated_hours": "5.00"}` returning **500** (either field alone works). The edit form submits all changed fields in one call (`work/views.py` task edit), so the page takes the same path (traced, not executed through the form).

**Impact:** re-planning a project task and re-estimating it in the same save fails with an error page or a 500. Two separate saves work around it.

**Correction direction:** convert `Decimal` in `serialized()` (for example `str(value)`), or give `fingerprint`'s `json.dumps` a `default=str`.

**Web form confirmed too** (work-views-api reviewer, re-run by me): `pass2/work-views-api/test_decimal_preview.py::test_web_edit_dates_and_estimate_together` posts `management:task-edit` with a changed due date and a changed estimate and gets 500; `::test_api_edit_dates_and_estimate_together` is the API case. In a pairwise run over 105 field pairs, five pairs failed: `estimated_hours` with `deadline`, `working_duration`, `earliest_start`, `start_date` or `due_date`.

### F18 — P3: negated custom-field filters drop tasks that have no value

**Confirmed on SQLite** (reviewer run, re-run by me: `['B'] != ['B', 'C']`; PostgreSQL not run, the generated expression should be equivalent). In `condition` (`work/task_query.py:213-245`), `cf.x != V`, `cf.x NOT IN (V)`, `NOT cf.x = V` and `cf.x !~ "v"` become negated lookups on a JSON key transform of the non-null `custom_values` column. Django adds an `IS NOT NULL` guard for real nullable columns but not here, so `NOT (json_extract(...) = 'High')` is NULL for a task without the key and the row is excluded. Built-in fields (`deadline`, `description`, `estimate`) include their empty rows for the same operators. This is separate from F04.

**Reproduction:** `test_ws.py::test_query_negation_on_custom_fields` and `test_query_negation_builtin_vs_custom`. Tasks A `{severity: High}`, B `{severity: Low}`, C `{}`: every negated form of `severity = High` returns only B; expected B and C.

**Impact:** advanced task queries, saved filters and API `?query=` silently omit every task that lacks the field when the user asks for "everything except X".

**Correction direction:** for negated `cf.` conditions OR in `Q(custom_values__<key>__isnull=True)`, mirroring what Django does for real columns.

### F19 — P3: routine `interval` and `due_after_days` have no upper bound

**Confirmed on SQLite** (reviewer run; re-run by me: the routine page and `generate_all` fail as described, and `preview()` with `interval=2_000_000_000` took 1.2 s against the test's 0.3 s limit). `interval` has only `MinValueValidator(1)` and `due_after_days` is an unbounded `PositiveIntegerField` (`work/routine_models.py:166-170`). `due_after_days=3_000_000` makes `day + timedelta(...)` raise `OverflowError` (`work/routines.py:243-264`): `GET management:routine-detail` returns 500, and `generate_all` fails on every run with only the generic "Generation failed" message. A huge `interval` makes `preview()` walk day by day up to 9999-12-31 (`:56-76`, `:110-130`), about 1.5–2 s per call.

**Reproduction:** `test_ws.py::test_routine_with_huge_days_to_complete` and `test_routine_preview_with_huge_interval_is_bounded`.

**Impact:** a typo in a routine schedule leaves a routine whose page returns 500 or costs seconds of CPU per view and that never generates anything. Self-inflicted and low severity.

**Correction direction:** add `MaxValueValidator`s on the model (for example interval ≤ 1000, days ≤ 3650) so form, API and services all reject the values.

### F20 — P3: `isdigit()` followed by `int()` returns 500 on superscript digits

**Confirmed through the API and the page** (reviewer run, re-run by me). `str.isdigit()` is true for characters such as "²" that `int()` rejects, and the `ValueError` is not caught. The pattern appears in `submitted_steps` (`governance/management_views/process_steps.py:409`, behind `POST /api/v1/portfolio/processes/<id>/steps/`), in `_rows` (`:332`, the steps editor form, traced only) and in `targets_save` (`governance/management_views/process_execution.py:797`). `targets_save` parses before `set_targets` checks permission.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-bpms/test_isdigit.py::test_steps_api_superscript_predecessor_is_a_400_not_a_crash` (observed 500, expected 400) and `::test_monitoring_target_superscript_digit_is_refused_with_a_message` (observed 500, expected the 302 redirect with the validation message).

**Impact:** a validation message is replaced by a 500. Any reader of a monitored workflow can trigger the targets one; no data changes.

**Correction direction:** use `value.isascii() and value.isdigit()` or a regex, or catch `ValueError`.

### F21 — P3: a message correlation expression that evaluates to null becomes the key "None"

**Confirmed by executing the engine** (reviewer run, re-run by me). `_subscribe_message` (`governance/services/bpms_engine.py:1959`) builds the key with `str(evaluate(...))`, as do `_send` (`:1827`) and `_request` (`:3243`). A null result becomes the text `"None"` and a boolean becomes `"True"`/`"False"`, while the rest of the engine's text conversion, `as_text`, gives `""`, `"true"` and `"false"`.

**Reproduction:** `pass2/gov-bpms/test_corr.py::test_missing_correlation_variable_does_not_wait_on_the_text_None`. A catch event with `govtic:correlation="order"` and no `order` variable creates a subscription whose `correlation == "None"` and raises no incident.

**Impact:** the instance waits silently on a key no sender can legitimately use. Two such instances both wait on `"None"`, so a message with that key is refused as ambiguous. A correlation variable that was never set should be an incident, not a wait.

**Correction direction:** use `as_text` for the key and raise the expression incident when the result is null or empty.

### F22 — P2: indicators measured less often than the monitoring cadence cannot be recorded, so their period cannot be closed

**Recording failure confirmed by executing the services** (reviewer run, re-run by me); the closure consequence is traced only. For an indicator measured every N>1 monitoring periods (an annual indicator in a monthly or quarterly plan), the planner deliberately widens the measurement window to the indicator's own span (`measurement_window`, `governance/services/planning.py:4861-4869`). Both model validators still require the window to equal the monitoring period exactly (`PlanningIndicatorMeasurement.clean`, `governance/models/planning.py:4237-4246`; `IndicatorMeasurement.clean`, `governance/models/indicators.py:747-751`), so neither a new measurement nor a reused one can pass. `_submit_monitoring_period` (`planning.py:5240-5254`) refuses to close a period while a due commitment has no measurement.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-planning/test_d.py` (both tests). Monthly cycle, annual indicator: `commitment_due_in_period` marks the 12th period due and `measurement_window` returns a one-year window. `set_planning_indicator_measurement(period, …, actual_value=99)` raises "The measurement shall cover exactly its period of origin."; reusing an approved standalone measurement with that window raises "The measurement shall cover exactly the period monitored." Expected: the measurement is recorded.

**Impact:** every plan carrying an indicator slower than its monitoring cadence (the cycle default is quarterly, and semiannual and annual are standard indicator periodicities) is stuck in the period where that indicator falls due: the period cannot be submitted or approved until the indicator's periodicity is changed or the commitment removed.

**Correction direction:** relax both validators to accept the window `measurement_window(commitment, period)` (same end, start not later than the period start), or drop the widening; add a test for an annual indicator in a quarterly plan.

### F23 — P2: daily "Planning regularization" alerts keep coming for urgent authorizations that were already regularized

**Confirmed by executing the scheduler** (reviewer run, re-run by me: expected 0 alerts, got 1). The second loop of `schedule_authorization_alerts` (`governance/services/pdca.py:1117-1148`) selects every `APPROVED` authorization with `regularize_by <= today`, excludes only `DISCARDED` revisions, and skips an authorization only when its revision is currently approved (`approved_revision(...)`). Once the authorizing revision is `SUPERSEDED`, which every normal revision cycle causes, it counts as "not regularized". Authorization rows are immutable, so the condition never clears. The dashboard counter (`governance_attention`) correctly ignores superseded revisions, so the counter and the notifications disagree.

**Reproduction:** `pass2/gov-planning/test_b.py::test_regularized_authorization_alerts_stop_after_revision_superseded`. Approve an urgent authorization, approve the revision that regularizes it (0 alerts, correct), approve a later revision so the first is superseded, then run the scheduler after `regularize_by`: it sends 2 notifications that day and 2 more the next (the dedup key contains the date).

**Impact:** the cycle owner, action owner, requester, recorder and final-body chair receive "Planning regularization … depends on current authorization" every day, indefinitely, for work that was regularized. It happens in any plan that used an urgent start and was later revised.

**Correction direction:** also skip authorizations whose action lineage has an approved or superseded revision at or after the authorized one.

### F24 — P3: "Planned action expired" and "Milestone overdue" alerts ignore updates approved under earlier revisions

**Confirmed by executing the scheduler** (reviewer run, re-run by me: expected 0, got 1). The action and milestone loops in `schedule_planning_alerts` (`governance/services/planning.py:6428-6475`) decide whether an action is closed from `action.progress_updates` of that very row. A revision clones actions to new rows, so the COMPLETED/CANCELLED history sits on the predecessors. `exempt_monitoring_actions` and `approved_action_updates` follow the lineage; this scheduler does not.

**Reproduction:** `pass2/gov-planning/test_c.py::test_overdue_alert_for_action_completed_before_revision`. An action completed in an approved period of revision 1; revision 2 (approved) clones it with a past end date, and the scheduler creates one overdue notification for the owner.

**Impact:** owners get an overdue notification per cloned action or milestone for work already delivered, after each revision. Informational noise.

**Correction direction:** use `approved_action_updates(revision)`, as `exempt_monitoring_actions` does.

### F25 — P3: the urgent-authorization API returns 500 for fields its schema marks writable

**Confirmed through the API** (reviewer run, re-run by me: `500 < 500` assertion). `AuthorizationSerializer` (`governance/pdca_api.py:131-145`) uses `fields="__all__"` and its read-only list omits `opinion`, `decided_on`, `evidence` and `evidence_name`. `perform_create` (`:174-180`) splats `validated_data` into `pdca.request_authorization(*, actor, action, justification, scope, regularize_by)` (`governance/services/pdca.py:719`), which accepts none of them.

**Reproduction:** `pass2/gov-planning/test_a.py::test_auth_post_opinion`. `POST /api/v1/management/planning/authorizations/` with a valid body plus `"opinion": "x"` returns 500 (`TypeError: unexpected keyword argument 'opinion'`); the same body without it returns 201.

**Impact:** a client that follows the published OpenAPI schema, or echoes back a GET payload, gets a 500 instead of a creation or validation error. Only users who may already request authorizations are affected.

**Correction direction:** add the four decision fields to `read_only_fields`, or build the service call from the four accepted keys only.

The API/forms reviewer reached the same defect independently (`pass2/gov-api-forms/test_c.py`); it is recorded once, here.

### F26 — P3: monitoring periods drift off the calendar, and a plan starting on day 29–31 gets a 13th sliver period

**Confirmed by executing `create_monitoring_periods`** (reviewer run, re-run by me: 13 periods, expected 12). Each period start is chained from the previous, already day-clamped, start (`cursor = next_start`, `governance/services/planning.py:4799-4823`), so after February every later period is anchored on the 28th, while the plan end stays anchored on the original day.

**Reproduction:** `pass2/gov-planning/test_e.py::test_twelve_month_monthly_plan_has_twelve_periods`. Monthly cadence, revision 2026-01-31 to 2027-01-30 gives 13 periods; the last is 2027-01-28 to 2027-01-30 and, being the final period, requires lessons learned.

**Impact:** one extra mandatory report of a few days, and a calendar shifted from the second month on, for any plan that starts on the 29th, 30th or 31st (the default start is today's date). No data loss.

**Correction direction:** compute the n-th period start as `_add_months(revision.start_date, n * months)` instead of chaining from the clamped cursor.

### F27 — P2: an addendum without dates is ignored when the contract's current value is recalculated

**Confirmed by executing `Contract.recalculate`** (reviewer run, re-run by me: `Decimal('1000.0000') == Decimal('1500.00')` fails). The instrument that sets `current_value` is the maximum by `instrument_value_order` = `(signed_at or start_date or date.min, created_at, sequence)` (`governance/models/contracts.py:265-267`, used in `recalculate` at `:620` and by `contract_term` in `governance/services/finance.py:382`). The current end date instead ranks addenda first by type and sequence (`recalculate`, `:622-633`). Only the original instrument is required to carry dates (form, API, CSV import; the import has no `signed_at` column), so an addendum recorded with an end date and a new global value but no signing/start date sorts as `date.min`, before the dated original.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-acquisition/test_a.py::test_undated_addendum_value_ignored`. Original instrument value 1000 with dates, then an addendum with end date 2025-12-31 and value 1500 and no dates: the contract takes the new end date but keeps `current_value` 1000; expected 1500.

**Impact:** the contract's term and value come from different instruments. Available balance, value at risk, the monthly accrual and cash schedule and the "commitments exceed contract value" warning are all computed from the stale value, with no visible warning.

**Correction direction:** rank value and end date with the same ordering (addenda by sequence), or require a signing date on every value-bearing instrument.

### F28 — P3: money form fields raise `decimal.InvalidOperation` (HTTP 500) for amounts of about 27 digits written with a thousands separator

**Confirmed by executing `MoneyFormField.clean`** in all three languages (the reviewer found pt-BR and es; I found English fails too when the separator is typed). `MoneyFormField.to_python` (`core/fields.py:20-28`) calls `parse_decimal(..., strict=True)` and catches only `NumberFormatError`; for amounts of about 27 digits Babel's re-formatting hits the 28-digit decimal context and raises `InvalidOperation`. Every `MoneyField` model field (30 in the models) builds this form field.

**Reproduction:** `pass2/gov-acquisition/test_money_digits.py::test_oversized_money_amount_is_a_validation_error`: English `"9"*26 + ",5"`, pt-BR and es `"9"*27 + ".5"` each raise `decimal.InvalidOperation` instead of `ValidationError`. A plain unseparated number of the same length gives a normal validation error.

**Impact:** a mistyped or pasted oversized amount produces a 500 instead of a field error on any money form. No data effect.

**Correction direction:** also catch `decimal.InvalidOperation` (and `ArithmeticError`) in `to_python`.

### F29 — P3: the ledger CSV import cannot address a contract whose number contains "/"

**Confirmed by executing `import_entries`** (reviewer run, re-run by me). `governance/services/finance_imports.py:154-160` splits the contract reference with `number.partition("/")`, which cuts at the first slash. A contract numbered `PE-12/2023` with year 2024 (display number `PE-12/2023/2024`) is looked up as number `PE-12` with a non-numeric year part, and the row fails with "Contract not found: PE-12/2023/2024."

**Reproduction:** `pass2/gov-acquisition/test_b.py::test_import_contract_number_with_slash`.

**Impact:** rows for such contracts cannot be imported by contract; the importer must use another reference. Contract numbers with slashes are common in public procurement.

**Correction direction:** split on the last slash (`rpartition`) when the trailing part is a year, and fall back to the full text as the number.

### F30 — P3: the ledger CSV import raises an unhandled `ValueError` for a fiscal-year cell of more than 4,300 digits

**Confirmed by executing `import_entries`** (reviewer run, re-run by me). The cell passes the `isascii()`/`isdigit()` check (`governance/services/finance_imports.py:135-136`), then `int(...)` (`:180`) raises Python's integer-conversion limit `ValueError`. Only `ValidationError` and `PermissionDenied` are caught per row, so the whole upload answers 500.

**Reproduction:** `pass2/gov-acquisition/test_b.py::test_import_huge_fiscal_year` (5,000-digit cell).

**Impact:** a 500 for the uploader only, from a malformed file. Contrived input, hence P3.

**Correction direction:** limit the fiscal-year text to four digits before converting.

### F31 — P3: the finance overview and cash projection return 500 once an unpaid recognized obligation is dated near 9999-12-31

**Confirmed by executing the finance overview** (reviewer run, re-run by me: `OverflowError: date value out of range`; the cash page is traced only). `_outstanding_due` (`governance/services/finance.py:648`) computes `occurred_on + timedelta(days=term_days)`, and `FinancialEntry.occurred_on` has no upper bound, so such an entry is accepted. Every reader of that scope then gets the error. The ledger is append-only, so it clears only after the entry is fully reversed.

**Reproduction:** `pass2/gov-acquisition/test_e.py::test_far_future_settlement_date_breaks_finance_pages`.

**Impact:** one mistyped year (for example 9999) in a settlement date breaks the finance overview and cash projection for everyone with access to that scope, until reversed. Requires permission to record entries.

**Correction direction:** bound `occurred_on` (and the dates derived from it) on entry validation, or guard the addition against `OverflowError`.

### F32 — P3: PATCH with a null parent on an acquisition item returns 500

**Confirmed through the service** (reviewer run, re-run by me: `AttributeError: 'NoneType' object has no attribute 'pk'`). In `save_item` (`governance/services/acquisitions.py:778-805`, reached from `governance/acquisition_api.py:390`), `{"contract": null}` on a contract, need or lot item makes `kind` fall through to `"action"`, `parent` becomes `None`, and `parent.pk` raises. It should be a 400.

**Reproduction:** `pass2/gov-acquisition/test_i.py::test_patch_null_parent_is_a_400_not_a_500`.

**Impact:** a client error produces a 500 and an error-log entry; no data effect.

**Correction direction:** reject a null/blank parent for the item's kind with a `ValidationError`.

### F33 — P2: editing an approved continuity plan over the API skips the write-scope check

**Confirmed through the API** (reviewer run, re-run by me: the plan's `unit_id` ends up in the other unit). `ContinuityPlanViewSet.perform_update` (`governance/api.py:3385-3402`) handles an `APPROVED` plan in its own branch: `serializer.save(status="REVIEW_REQUIRED")` and `return`. It never reaches `super().perform_update`, which is where `_check_write_scope` verifies the user may write to the new unit. The same PATCH on a `DRAFT` plan is refused.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/gov-api-forms/test_a.py::test_approved_continuity_plan_cannot_be_moved_out_of_scope`. A user with continuity-manage rights on unit A PATCHes `{"unit": <unit B>, "service": <a service of unit B>}` on an approved plan of unit A. Observed: 200, the plan now belongs to unit B and is `REVIEW_REQUIRED`. Expected: 403, as for a draft.

**Impact:** a continuity manager can move an approved plan into any unit, including units outside their scope. This puts the plan in front of that unit's reviewers, hides it from its own unit, and invalidates the approval. The requirement is continuity-manage rights over the source unit.

**Correction direction:** run the scope check before the `APPROVED` branch (or call it inside that branch).

### F34 — P2: applications and configuration items can be hard-deleted over the API, ignoring retirement rules

**Confirmed through the API** (reviewer run, re-run by me: `204 == 405` fails in all three tests). `ServiceViewSet`, `ProductViewSet` and `ITProcessViewSet` restrict `http_method_names` with the comment "retire instead of delete" (`governance/api.py:680-687`), but `ApplicationViewSet` and `ConfigurationItemViewSet` (`:696-711`) do not. A DELETE removes the row and cascades its topology node and edges, even when `retirement_blockers` is non-empty.

**Reproduction:** `pass2/gov-api-forms/test_d.py` (three tests). Service DELETE returns 405; Application DELETE returns 204 and the application is gone, with a dependent topology edge. A built-in `SERVICE_ARCHITECT` gets 204 for both an application and a configuration item.

**Impact:** a catalog item that other records depend on can be erased instead of retired, bypassing the retirement guard and losing its dependency history. The delete is recorded by the audit signals, and I did not check which related rows are protected by foreign keys beyond the topology edges. Requires the manage permission for that kind.

**Correction direction:** apply the same `http_method_names` restriction to both viewsets.

### F35 — P3: an OAuth authorization-code replay does not revoke the issued key when the user is at the key limit

**Confirmed by executing the token endpoint** (reviewer run, re-run by me: `revoked_at` is `None` in the 4-existing-keys case). `token()` (`governance/mcp_oauth.py:281-306`) evaluates `_refusal(user)`, which includes the 5-key limit, before reaching the `IntegrityError` branch that revokes the key a replayed code already issued. With four existing keys, the replay returns 403 `access_denied` and the key issued by the first use stays active. With none it returns 400 `invalid_grant` and revokes the key as RFC 6749 §4.1.2 asks.

**Reproduction:** `pass2/gov-api-forms/test_oauth.py::test_replayed_code_revokes_the_key_it_issued[4]` (the `[0]` case passes).

**Impact:** the replay-defence for a possibly leaked code is skipped for users who already hold four MCP keys. Needs a leaked code and a replay.

**Correction direction:** check for an already-issued key for this code first (and revoke it), then apply the key-limit refusal.

### F36 — P3: ten API actions return 500 for a non-object JSON body

**Confirmed by executing the endpoints** (reviewer run, re-run by me: the listed cases return 500). Each action reads `request.data.get(...)` before validating the body's type, so a JSON array, string or `null` raises `AttributeError`. Affected: planning needs `triage`, `score` and `override-rank`; plan revision `withdraw-artifact`; publications `prepare` (`governance/api.py`); and GRC `submit`, `review`, `communication` and referral `return` (`governance/grc_api.py`).

**Reproduction:** `pass2/gov-api-forms/test_e.py::test_non_object_json_body_is_a_400_not_a_500` (10 cases, all 500).

**Impact:** a malformed request gets a 500 and an error-log entry, even for a caller with no role. A superuser fuzz found none because the same endpoints validate for them first. No data effect.

**Correction direction:** validate the body as a mapping once, in a shared base class or helper.

### F37 — P2: the Programs-and-portfolios page for a project shows the project description to viewers who may only see its summary

**Confirmed by rendering the page** (reviewer run, re-run by me: "Secret description" appears in the response). The application deliberately withholds a project's description from viewers who are not its creator, manager, member or portfolio participant: the project page, the API serializer (`description: ""`) and the portfolio list search (`work/ppm_queries.py:462`, `obj.description if pk in self.detail_ids else ''`) all honour it, as does `detail_sections` for costs and risks. The PPM project page does not: `templates/management/ppm_dashboard.html:30` renders `{{ subject.description }}` unconditionally, and its subject comes from `resolve`/`visible("project")`, which needs only summary-level scope.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/work-views-api/test_ppm_description.py::test_ppm_project_page_does_not_expose_description_hidden_elsewhere`. For a `PROJECT_MANAGER` in the project's unit who is not on the project, `management:project-detail` shows no description and the API returns `""`, while `/manage/portfolio/portfolio-management/project/<id>/` returns 200 containing the description.

**Impact:** the description restriction can be bypassed by opening the portfolio-management URL of the same project. The same applies to a plain reader role with projects read in the unit. It exposes only the description (and the objective field, which is rendered next to it and may need the same check; I did not test that).

**Correction direction:** render the description (and objective) only when `subject.pk in data.detail_ids`, or blank them in the view for non-detail viewers.

### F38 — P3: `custom_values` of the wrong JSON type returns 500 instead of 400 on tasks and routines

**Confirmed through the API** (reviewer run, re-run by me for tasks). The task and routine serializers accept any JSON for the model's JSON field. `clean_custom_values` (`work/custom_fields.py:71`) calls `dict(values or {})`, reached from `create_task` (`work/services.py:1041`), `update_task` (`:1121`) and `Routine.clean_fields` → `clean_presets`. Only Django `ValidationError` is mapped to 400, so `ValueError`/`TypeError` escape.

**Reproduction:** `pass2/work-views-api/test_api_types.py::test_task_custom_values_type` and `test_api_fuzz2.py::test_routines`. `POST`/`PATCH` `/api/v1/tasks/` and `/api/v1/tasks/routines/` with `custom_values` set to `["a"]`, `"abc"`, `5`, `true`, `1.5` or `[1, 2]` return 500.

**Impact:** any API client can trigger a logged server error; no data is changed.

**Correction direction:** have the serializers (or `clean_custom_values`) reject non-mappings with a `ValidationError`.

### F39 — P3: the contract publication preview always shows an empty "Term and renewal" row

**Confirmed by rendering the preview** (reviewer run, re-run by me). `templates/management/_publication_preview.html:112-115` renders `payload.renewal_state`, but the contract payload built in `governance/services/publication.py:459-480` no longer contains it (`governance/public_views.py:276` lists it as internal and never shown). Every contract draft preview therefore shows `<dt>Term and renewal</dt><dd></dd>`. The `INDICATOR` branch of the same partial cannot be reached because `resource_payload()` raises for indicators.

**Reproduction:** `artifacts/codebase-review-2026-10-20/pass2/templates-frontend/test_tf.py::test_contract_publication_preview_has_no_empty_renewal_row`.

**Impact:** the editor reviewing a contract page sees a label with no value that will not appear on the public page; cosmetic.

**Correction direction:** remove the row (and the dead indicator branch), or add the field back to the payload if it should be public.

### F40 — P3: the findings table on the external report page has an empty "Status" column

**Confirmed by rendering the page** (reviewer run, re-run by me). `templates/compliance/external_report_detail.html:71` prints `{{ item.get_status_display }}`, but `ComplianceFinding` (`compliance/models.py:2218`) has no `status` field, so the cell is empty for every finding. A sentinel run that makes unresolved template variables visible over `tests/integration` found it.

**Reproduction:** `pass2/templates-frontend/test_tf.py::test_external_report_findings_table_shows_a_status_value` (the last cell is `''`).

**Impact:** a column header with no data on every external report.

**Correction direction:** show the finding's real workflow state (its response or action state) or drop the column.

### F41 — P3: the "Address to request" hint asks for an e-mail address in a URL field

**Confirmed by rendering the form** (reviewer run, re-run by me). The service, product, application and configuration-item form renders `<input type="url" name="request_url">` with the hint "Please enter the e-mail address used to request the service." (`governance/forms.py:604`). The model field is a `URLField`, which rejects `mailto:` values, and the value is later linked from the public service page.

**Reproduction:** `pass2/templates-frontend/test_tf.py::test_service_request_url_help_matches_a_url_field`.

**Impact:** users follow the hint and are told their input is invalid, or the field is meant for an e-mail and the model is wrong; either way the form contradicts itself.

**Correction direction:** decide which is intended and align the hint (or the field type) with it.

### F42 — P3: several English source strings are literal mistranslations

**Confirmed by reading the templates and the catalogs** (no execution needed; this is visible text). "Program's on file." (`templates/compliance/program_detail.html:32`) is shown to users for an archived program; the pt-BR catalog shows the intended meaning ("Programa arquivado."). The same template, and `templates/compliance/campaign_detail.html:47`, build the attribution line as `"For" <user> ","`, which reads "For Maria, 10/20/2026" where the intended sense is "By". The PPM dashboard cost line (`templates/management/ppm_dashboard.html:238`) labels the actual cost "Directed:", where the project workspace says "Performed:" (pt-BR "Realizado").

**Impact:** wrong or confusing English wording on archived programs, campaign details and the portfolio cost line. Other templates split one sentence over several translated fragments with variables in between (for example `templates/management/project_scrum_detail.html:93`, `templates/management/risk_policy_list.html:23`), which fixes the word order for every language; I list that as a design weakness, not a defect.

**Correction direction:** reword the three msgids ("Program archived.", "By", "Performed:") and update both catalogs by hand, as the project's catalog recipe requires.

## Observations, not counted as findings

Items the reviewers saw but did not confirm as defects, or that look like policy choices the owner should decide.

- **Assignee returning a started pooled project task (work-services reviewer, executed).** `return_task_to_pool` (`work/services.py:1269`) lets the assignee return a task, but for a started project task `prepare_task_transition` then needs manage rights and raises `PermissionDenied: You can't reopen this task.` for a participant-role assignee. The task page hides the button for project tasks, so only the API `return-to-pool` and the `task-return` URL reach it. Reproducer: `pass2/work-services/test_ws.py::test_assignee_without_manage_rights_can_return_started_pool_task`. May be intended.
- **MS Project XML import re-places an automatic task that carries an old start constraint** at that constraint date, ignoring the file's Start, which breaks its dependency until a recalculation (`work/msproject.py`; `test_mspdi_roundtrip`). Low severity; not claimed.
- **Lock-order inversion in `http_call`** (BPMS reviewer, traced): the suspended branch takes the instance lock before the graph lock, the reverse of `signal`. It needs a millisecond-wide PostgreSQL race and only fails and retries.
- **Audit hash chain on floats** (core reviewer, traced): a `-0.0` or a float of at least 1e16 stored in JSONB might hash differently on PostgreSQL; no audited field was found that can hold such a float.
- **Unbounded growth** (integrations reviewer): succeeded jobs and `WebhookEvent` rows outside `bpms.*` are never purged.
- **Missing feature, not a defect:** release and BPMS callouts verify certificates against the certifi bundle only, with no CA-bundle option.
- **Dead code:** `process-diagram-layout.js`, `process-diagram-builder.js` and `process-diagram-validation.js` are offline-only (no view sets `config.graph`), and `_process_diagram.html` has a dead `template_graph` branch, so edge-case layout bugs in them have no runtime reach.
- **Not finished:** the API/forms reviewer did not read `governance/services/responsibilities.py` past about line 1,118 or parts of `governance/forms.py` and `governance/management_views/settings.py`.

## Coverage and limits

- Eleven area reviews ran in parallel; their scopes are listed at the top. Each recorded the hypotheses it tested and discarded; the larger discarded lists include unit-scope inheritance (randomized property test, no mismatch), calendar arithmetic (fuzzed against day-by-day references), the finance ledger state machine (random sequences, all invariants held), XSS and CSRF in templates (none found), cross-unit access in work (none found) and the expression evaluator (45 probes).
- 36 findings in total: **F07–F42**, 13 P2 and 23 P3. There are no P1 findings. Executed on SQLite and re-run by me: all except F14 (PostgreSQL only; I probed the local testbed with read-only GETs), F15 (PostgreSQL; reviewer run), F42 (read from the templates) and the traced-only parts noted in F20, F22 and F31.
- Findings F07–F42 are separate from F01–F06 in the first report; both lists together make 42.
- No browser, responsive-layout or accessibility run was performed. No real GLPI, LDAP, object-storage or external HTTP service was contacted. The PostgreSQL checks used disposable databases (F15) and read-only GETs against the local testbed (F14).
- The first report's reproducers belong to F01–F06, which another session has since started fixing; I did not re-run them in this pass.
- I did not run the repository's full suite in this pass; the earlier report records 9,250 passed and 1 failed (F06).

## Reproduction

All reproducers are under `artifacts/codebase-review-2026-10-20/pass2/<area>/` (git-ignored). From the repository root, on SQLite:

```sh
PYTHONPATH="$PWD" .venv/bin/python -m pytest -c pyproject.toml \
  --rootdir=artifacts/codebase-review-2026-10-20 -n 0 -s \
  artifacts/codebase-review-2026-10-20/pass2/<area>/<test file>
```

F15 needs `--ds=tests.settings.postgres` and `POSTGRES_*` variables for a disposable server. F14 has no pytest reproducer (SQLite accepts NUL); use `GET /services/?q=%00` against a PostgreSQL deployment. The tests assert the correct behavior, so they fail on the reviewed baseline; the failures are the reproductions, not fixes.

## Fix status

All 36 findings are fixed in the working tree (uncommitted, on top of the other session's F01–F06 fixes). Each fix has a regression test that fails on the reviewed code; the pass-2 reproducers pass, except the two F19 ones, which assumed an absurd routine could be saved and now stop at its validation (the intended fix). No migration was added. New and changed messages were added by hand to the pt-BR and es catalogs, and the process-review attestations of the 19 affected processes were re-recorded after checking their catalog text, which still describes the fixed behavior.

| ID | Change | Regression test |
| --- | --- | --- |
| F07 | Callback and artifact endpoints answer 404 for manual executors or an empty secret; `signature()` refuses an empty key | `tests/integration/test_releases_deployment.py::test_manual_execution_refuses_callbacks_and_artifact_downloads_signed_with_the_empty_secret` |
| F08 | `restore()` keeps `previous_image`/`candidate_image` in the in-progress state | `tests/integration/test_production_readiness.py::test_failed_restore_keeps_the_images_a_retried_rollback_needs` |
| F09 | Parent approval also moves the CENTRAL rows of adopting unit programs; dashboards and risk posture read a unit's CENTRAL due date from the adopted parent row | `tests/integration/test_compliance_posture_revisions.py::test_unit_central_control_follows_the_parent_retest_cycle` |
| F10 | `ReportSerializer` drops `snapshot`, `filename`, `sha256` without export permission | `tests/integration/test_compliance_reports.py::test_report_api_shows_the_export_content_only_to_users_who_may_export` |
| F11 | Malformed reviewer/evaluator ids give 400 or a form message (procedures, GRC API and views, supplier evaluation) | `tests/integration/test_compliance_assessment_tests.py::test_malformed_reviewer_id_on_procedure_submission_is_a_client_error`, `tests/integration/test_institutional_grc.py::test_report_submit_with_a_malformed_reviewer_is_a_client_error`, `tests/integration/test_supplier_evaluation_evidence.py::test_evaluator_reassignment_with_a_malformed_id_is_a_form_error` |
| F12 | Retirement is blocked by a live (not withdrawn) published snapshot, for services and processes | `tests/integration/test_portfolio.py::test_retirement_is_blocked_while_the_public_page_is_live_during_a_new_draft` |
| F13 | `forecast_capacity` returns no date for a near-zero slope or an unrepresentable date | `tests/integration/test_service_management_operations.py::test_capacity_forecast_of_a_steady_fractional_series_has_no_date` |
| F14 | `core.middleware.NulQueryMiddleware` answers 400 for a NUL in the query string | `tests/unit/test_validation_error_middleware.py::test_query_string_with_nul_byte_is_a_bad_request` |
| F15 | Login-failure audit stores the first 64 characters in `object_id`, the full name in metadata | `tests/security/test_authentication.py::test_failed_login_with_long_username_fits_the_audit_object_id` |
| F16 | Project-task completion checks required custom fields (shared helper with the non-project branch) | `tests/integration/test_custom_fields.py::test_project_task_completion_requires_fields_made_required_later` |
| F17 | `fingerprint` serializes `Decimal` (`default=str`); JSON-native digests unchanged | `tests/integration/test_project_workspace_schedule.py::test_dates_and_estimated_hours_change_in_one_update` |
| F18 | Custom-field conditions require the key, so their negation keeps tasks without it | `tests/integration/test_task_query.py::test_negated_custom_field_conditions_keep_tasks_without_the_field` |
| F19 | `RoutineSchedule.clean()` bounds interval (1000) and days to complete (3650) | `tests/integration/test_routines.py::test_schedule_interval_and_days_to_complete_are_bounded` |
| F20 | Digit checks accept ASCII digits only, at the three named sites and nine more found by grep (including the flow calendar year filter) | `tests/integration/test_process_steps_api.py::test_a_predecessor_in_non_ascii_digits_is_an_unknown_step`, `tests/integration/test_process_execution.py::test_a_target_in_non_ascii_digits_is_refused_with_the_message`, `tests/integration/test_flows.py::test_flow_calendar_ignores_a_year_that_is_not_four_ascii_digits` |
| F21 | Correlation keys built with `as_text`; a null or empty key is an expression incident | `tests/integration/test_bpms_messages.py::test_a_correlation_key_is_the_expression_as_text_and_a_null_one_is_an_incident` |
| F22 | Both measurement validators accept `measurement_window(...)`; the period closes | `tests/integration/test_planning_monitoring_reentry.py::test_an_annual_indicator_in_a_quarterly_plan_is_measured_and_its_period_closes` |
| F23 | Regularization alerts skip superseded revisions | `tests/integration/test_pdca_authorization.py::test_regularization_alerts_stop_once_the_regularizing_revision_is_superseded` |
| F24 | Overdue alerts use the lineage-aware `approved_action_updates` | `tests/integration/test_planning_monitoring_reentry.py::test_overdue_alerts_follow_updates_approved_under_the_revised_plan` |
| F25 | Decision fields are read-only on the authorization serializer | `tests/integration/test_pdca_authorization.py::test_urgent_authorization_api_ignores_decision_fields_on_create` |
| F26 | The n-th period starts at plan start + n × cadence | `tests/integration/test_planning_monitoring_reentry.py::test_monthly_periods_keep_the_plan_start_day` |
| F27 | `instruments_in_value_order`: an undated instrument never sorts before an earlier-numbered one of its type | `tests/integration/test_contracts.py::test_an_undated_addendum_sets_both_the_term_and_the_value` |
| F28 | `MoneyFormField` turns `ArithmeticError` into the invalid-field error | `tests/integration/test_localization.py::test_oversized_grouped_money_amount_is_a_field_error` |
| F29 | Import splits number/year at the last slash, falling back to the whole text | `tests/integration/test_finance.py::test_csv_import_finds_a_contract_whose_number_contains_a_slash` |
| F30 | Fiscal-year text over four digits gets the existing message | `tests/integration/test_finance.py::test_csv_import_refuses_a_fiscal_year_longer_than_four_digits` |
| F31 | Entry dates after 2200 are refused; stored ones no longer crash `_outstanding_due` | `tests/integration/test_finance.py::test_a_far_future_entry_date_is_refused_and_an_old_one_keeps_the_pages_up` |
| F32 | A missing parent raises the existing validation message (400) | `tests/integration/test_acquisitions.py::test_patching_an_items_parent_to_null_is_a_client_error` |
| F33 | The approved-plan branch runs the write-scope check | `tests/integration/test_governance_oversight_continuity.py::test_approved_continuity_plan_cannot_be_moved_out_of_scope` |
| F34 | Application and configuration-item viewsets refuse DELETE like their siblings | `tests/integration/test_portfolio.py::test_application_and_configuration_item_api_retires_instead_of_deleting` |
| F35 | A replayed code's issued key is revoked before any refusal | `tests/integration/test_mcp_oauth.py::test_replayed_code_revokes_its_key_even_at_the_key_limit` |
| F36 | `core.parsers.JSONObjectParser` is the default JSON parser (and replaces the explicit ones); non-object bodies are 400 | `tests/integration/test_api_hierarchy.py::test_non_object_json_body_is_a_400` |
| F37 | The PPM page shows a project's description only to its detail viewers (projects have no objective field) | `tests/integration/test_ppm.py::test_ppm_project_page_shows_description_only_to_detail_viewers` |
| F38 | `clean_custom_values` rejects non-mappings with a validation error | `tests/integration/test_custom_fields.py::test_custom_values_of_the_wrong_type_are_rejected` |
| F39 | Empty "Term and renewal" row and the unreachable indicator branch removed from the preview | `tests/integration/test_publication.py::test_contract_preview_shows_only_fields_of_the_public_payload` |
| F40 | The empty Status column removed (findings have no workflow state of their own) | assertions added to `tests/integration/test_compliance_reports.py::test_second_line_registers_external_report_and_finding_through_web` |
| F41 | Hint now asks for the web address (URL) | `tests/integration/test_portfolio.py::test_service_request_url_hint_asks_for_a_web_address` |
| F42 | "Program archived." (template and success message), "By {person}, {date}." as one sentence, "· Performed:" on the PPM cost line | assertions added to `tests/integration/test_compliance_campaigns.py::test_readiness_campaign_cancellation_and_program_archival_complete_the_cycle` |

Known limits left as they are: a routine start date near year 9999 plus a large days-to-complete can still overflow (F19); an annual plan starting on 29 February still gets a one-day final period, as before (F26); re-running `create_monitoring_periods` on a revision approved before F26 and starting on the 29th–31st would create overlapping periods, but production calls it only once, at approval.

**Verification of the fixes:** default suite **9,317 passed, 0 failed** in 822 s (`artifacts/codebase-review-2026-10-20/fixes/portable.log` and `.xml`; the review baseline was 9,250 passed and 1 failed, the F06 attestation check). Process-reference contract tests pass. Ruff check is clean on every changed file; the two files ruff would reformat were already unformatted at HEAD. `manage.py check` reports no issues, `makemigrations --check` detects no changes, and the changed modules import cleanly in a fresh interpreter. Catalogs compile with `msgfmt --check-format`. Not run: the PostgreSQL suite, browser tests and slow migration tests.
