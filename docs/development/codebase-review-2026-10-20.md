# Application code review — 2026-10-20

## Review baseline

- Repository: GovTIC.
- Commit: `222de4abeea793a07b349ab6bc902204b6ce9134`.
- Initial working tree and index: clean.
- Request: review the application codebase and record each confirmed finding as it is confirmed.
- Method: trace reachable behavior through routes, permissions, domain services and persistence; confirm defects with focused disposable tests or direct executable evidence. Suspicions and unsupported assumptions are not findings.
- Application code was left unchanged during the review. Subsequent user-authorized repairs are recorded under Follow-up repair below.

## Confirmed findings

Six confirmed findings, all **P2**: five application defects and one process-review validation issue that should be corrected in the normal development cycle. Each entry was added when its reproduction was confirmed.

| ID | Affected behavior | Primary location |
| --- | --- | --- |
| F01 | Colleagues cannot see child-unit contract flows in the flow overview | `work/flows.py:582-588` |
| F02 | A stale start form recreates a renewal already completed for the same term | `governance/services/bpms_engine.py:631-635` |
| F03 | Failed GLPI pushes exceed the configured item allowance | `integrations/sync.py:415-435` |
| F04 | Quoted numeric custom text cannot be found by task queries | `work/task_query.py:182-197` |
| F05 | Overlapping workers dispatch the same HTTP attempt twice | `governance/services/bpms_engine.py:3192-3204` |
| F06 | Stale process-review attestations make the default test suite fail | `governance/process_reference/reviewed_sources.json:74`, `:174`, `:506-513` |

### F01 — P2: record flows disappear for other managers in a child unit

**Confirmed by a disposable database and rendered HTTP responses.** `work/flows.py:582-588` scopes flow instances against `ProcessInstance.unit_id`, but `governance/services/bpms_engine.py:735-744` stores the process's unit there. Built-in processes belong to the root unit while their contracts and tasks can belong to child units. The additional `started_by` exception makes the starter see the run, concealing the defect from a single-person journey.

**Reproduction:** create a root unit with its built-in renewal process, a contract in a child unit and two contract managers assigned only to that child. Start the renewal as the first manager. The second manager can read and operate the contract, and its detail page renders the active flow's steps, but the Flows page says "No flows in this view." `visible_instances(colleague).count()` returns `0` while the starter sees the same run.

**Impact:** colleagues responsible for the same contracts lose active renewals from their flow overview, including their projected deadlines and schedule warnings. This affects the standard built-in-process arrangement, without unusual permissions or malformed data.

**Correction direction:** apply the kind's operate/read scope to the source record's unit when selecting context runs; preserve the source-record visibility check and starter rule. Do not globally change the instance's unit without reviewing ordinary process permissions.

**Regression:** `test_f01_colleague_sees_flow_of_the_contract_they_manage` in the review reproducer. The expected visibility assertion fails after both record and list HTTP responses return 200; evidence: `artifacts/codebase-review-2026-10-20/findings-sqlite.log` and `findings-postgres.log` in the same directory.

### F02 — P2: a completed renewal can be started again for the same contract term

**Confirmed through the actual start endpoint and persisted instances.** `governance/services/bpms_engine.py:631-635` checks only for an *open* instance; `governance/flow_types.py:104-120` does not reject a renewal already completed for the current term. The completion check exists in presentation/next-action code (`flow_panel` and `contract_next_action`) but is absent from the mutation boundary.

**Reproduction:** finish all five tasks of a built-in renewal. Confirm the instance is `COMPLETED`, `completed_for()` is true for the contract's current end date, and the contract page no longer offers Start flow. POST the previously available `management:flow-run-start` URL with the unchanged target date. The server returns 302 and creates a second `RUNNING` instance beside the `COMPLETED` instance, both targeting the same term. A previously opened start form is sufficient; no elevated role is required.

**Impact:** the documented next step, recording the term-extending addendum, can be replaced by a duplicate set of renewal tasks and a misleading new running flow. Hiding the action does not enforce the lifecycle rule.

**Correction direction:** enforce completion for the current contract term inside the serialized start operation, while allowing a new cycle after an addendum changes the term and keeping cancellation/retry rules explicit.

**Regression:** `test_f02_completed_renewal_cannot_be_started_again_for_same_term`; expected one instance, observed two. Evidence: `artifacts/codebase-review-2026-10-20/f02-sqlite.log`.

### F03 — P2: failed supplier pushes bypass the GLPI synchronization item limit

**Confirmed with the real push loop and a simulated unavailable receiver.** `integrations/sync.py:415-418` compares `max_items` with `created`, which counts only successful pushes. The failure branch increments `failed` and continues without consuming this budget (`:425-435`). `integrations/jobs.py:173-178` supplies the remaining `GLPI_SYNC_MAX_ITEMS` allowance to this function, so failed outgoing attempts escape the limit enforced for incoming records.

**Reproduction:** create three unmapped suppliers and a bidirectional GLPI connection. Configure the test client to reject each create, then call `push_unmapped(..., max_items=1)`. It makes **three** outbound create attempts and returns `(0, 3, errors)` instead of stopping after the first attempt.

**Impact:** an unavailable GLPI or a group of refused suppliers can cause a synchronization run to exceed its configured request/item allowance and keep attempting the entire local supplier backlog until the separate elapsed-time limit stops it. This defeats the documented shared item budget precisely when the receiver is failing.

**Correction direction:** count every attempted supplier creation against the remaining allowance, independently of success/failure result counters; keep suppliers skipped without a request outside that count.

**Regression:** `test_f03_failed_glpi_creates_consume_the_push_item_budget`; expected one create attempt, observed three. Evidence: `artifacts/codebase-review-2026-10-20/f03-sqlite.log`. No request was sent to a real GLPI server.

### F04 — P2: task queries cannot match numeric text in custom fields, even when quoted

**Confirmed through the task API using a field and task created by the domain services.** `work/task_query.py:182-197` converts every numeric-looking custom-field operand to a number. `condition()` discards the tokenizer's string/word distinction before that conversion (`:237-238`), so quotes cannot request a text comparison.

**Reproduction:** define the custom field `asset_code` as `TEXT`, then create a visible task with the value `"00123"`. The unfiltered `/api/v1/tasks/` response includes the task. Request the same endpoint with `query=cf.asset_code = "00123"`. It returns HTTP 200 with no matching tasks; the compiled condition is `custom_values__asset_code__exact = 123`, although the persisted JSON value is the string `"00123"`.

**Impact:** equality filters and saved searches silently omit records containing numeric asset identifiers, classification codes or numeric choice/label text. Leading zeroes and the declared text type are lost in the query, while the stored data remains intact.

**Correction direction:** preserve quoted string tokens when compiling custom-field comparisons and IN lists, and keep unquoted numeric operands available for NUMBER fields. Add coverage for text/choice/labels containing digits as well as actual numbers.

**Regression:** `test_f04_quoted_numeric_custom_text_is_searchable`; the visible task disappears only after applying its exact quoted custom-field value. Evidence: `artifacts/codebase-review-2026-10-20/f04-sqlite.log`.

### F05 — P2: overlapping workers can send the same process HTTP attempt twice

**Confirmed with simultaneous PostgreSQL connections and the real HTTP handler.** `governance/services/bpms_engine.py:3178-3204` reads the token's `note` before taking the instance lock, releases that lock without refreshing the token, and then writes `sending:<attempt>` without checking whether another worker already wrote that marker. Two handlers that read the initial token can both pass this check and dispatch the same attempt. This contradicts the expired-lease protection described in `docs/reference/integrations.md:81` and the handler's own comment.

The overlap is reachable when `BackgroundJob.recover_stale()` (`core/models.py:1832-1860`) requeues a long-paused worker's job and that worker resumes while its replacement is running. The queue's later ownership check discards stale results, but cannot undo an HTTP request already sent.

**Reproduction:** start a process with one HTTP service task and take its queued `bpms.http` payload. Execute that same payload in two threads using separate PostgreSQL connections, synchronizing their initial token reads to model an expired worker resuming after its replacement starts. Both handlers return status 200 and the HTTP transport records **two POST requests with the same Idempotency-Key**. The test mocks DNS and the transport; no external receiver is contacted.

**Impact:** the local dispatch guard does not guarantee one send per attempt during overlapping lease recovery. A receiver must deduplicate the identical keys to prevent duplicated external effects; the test establishes duplicate dispatch, not what a particular receiver would do with it.

**Correction direction:** atomically claim an attempt using a conditional token update or a locked, refreshed token before sending. Keep the marker committed before the network operation, and make a handler that loses the claim avoid dispatch. Preserve explicit incident retries as new attempts.

**Regression:** `test_http_replayed_attempt_sends_at_most_one_request`; expected one request, observed two on PostgreSQL 15.19. Evidence: `artifacts/codebase-review-2026-10-20/http-race-postgres.log`.

### F06 — P2: three process-review attestations are stale and fail the default suite

**Confirmed by the existing test, both in the full suite and in isolation.** `tests/unit/test_process_reference_contract.py:297-309` compares the recorded implementation digests with the current Python AST. Four recorded source digests differ across three processes:

| Process | Changed source | Stale attestation location |
| --- | --- | --- |
| `catalog-topology` | `governance/signals.py` | `governance/process_reference/reviewed_sources.json:74` |
| `contract-administration` | `governance/management_views/contracts.py` | `governance/process_reference/reviewed_sources.json:174` |
| `process-improvement` | `governance/services/bpm.py` and `governance/services/bpm.py#record_owner_change` | `governance/process_reference/reviewed_sources.json:506`, `:513` |

**Reproduction:** run `.venv/bin/python -m pytest -n 0 tests/unit/test_process_reference_contract.py::test_implementation_changes_require_process_review` on the reviewed commit. It fails with the same three-process mismatch as the full suite. The report and evidence files are outside the source inventory and do not cause this failure.

**Impact and limit:** the default verification command exits unsuccessfully, and the repository has no current recorded attestation for those process/source pairs. This establishes an outstanding review requirement; it does **not** establish that the BPMN diagrams themselves are semantically incorrect.

**Correction direction:** compare each affected process with its implementation, correct any actual documentary mismatch, then record the reviewed sources. Do not refresh the digests merely to suppress the failing check.

**Evidence:** `artifacts/codebase-review-2026-10-20/portable.log` and `process-review-isolated.log`.

## Coverage and validation

### Focus and limits

The review traced application paths across `core`, `governance`, `work`, `compliance`, `integrations` and `config`, concentrating on permission scopes, contract and process lifecycle transitions, task filtering, worker replay, synchronization limits, import/export authorization, financial imports and evidence handling. The repository is large; this is a bounded review supported by broad existing tests, not proof that every path is defect-free.

F01–F04 reproduce against both SQLite and PostgreSQL 15.19. F05 uses two actual PostgreSQL connections with a controlled concurrent interleaving. HTTP assertions use Django's client and rendered server responses; no live-browser, responsive-layout or accessibility acceptance run was performed. No real GLPI, LDAP, object-storage or external HTTP service was exercised.

All data written by the reproductions and migration tests belongs to disposable test databases. Existing application databases and stacks were not changed. The PostgreSQL instance for this review used its own container and an ephemeral data directory.

### Reproduction package

The local evidence is in `artifacts/codebase-review-2026-10-20/`, which is ignored by Git. Its `README.md` gives repeatable commands, and `repro/` contains the four functional reproducers plus the concurrency reproducer. These tests assert the expected correct behavior and **fail intentionally on the reviewed baseline**. They are separate from the existing application test suite and are not repairs.

| Focused check | Result |
| --- | --- |
| F01–F04, individual SQLite runs | All four fail at their stated behavior assertions |
| F01–F04, one PostgreSQL run | 4 expected assertion failures; 1 unrelated hypothesis deselected; 61.40 seconds |
| F05, PostgreSQL concurrent replay | 1 expected assertion failure; 2 outbound requests observed; 94.78 seconds |
| F06, isolated repository test | Same attestation mismatch; 1 failed; 8.72 seconds |
| Combined-role access hypothesis | Passed; discarded, not reported as a defect |

### Existing checks

| Existing suite | Result | Evidence |
| --- | --- | --- |
| PostgreSQL and migration markers, including slow tests | **120 passed**, 25 warnings; 872.45 seconds | `postgres.log`, `postgres.xml` |
| Default portable suite | **9,250 passed, 1 failed**, 67 warnings; 1,415.71 seconds. The failure is F06. | `portable.log`, `portable.xml` |

Commands, run from the repository root (the PostgreSQL command received disposable connection settings through `POSTGRES_*` environment variables):

```sh
.venv/bin/python -m pytest --junitxml=artifacts/codebase-review-2026-10-20/portable.xml
.venv/bin/python -m pytest --ds=tests.settings.postgres -m 'postgres or migration' --run-slow --junitxml=artifacts/codebase-review-2026-10-20/postgres.xml
```

The default collection excludes tests marked browser, external, slow or PostgreSQL unless the corresponding option/backend is enabled. Passing these existing checks does not resolve the separately reproduced findings.

Checks completed successfully:

```sh
.venv/bin/ruff check core governance compliance work integrations config --output-format concise
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_SETTINGS_MODULE=tests.settings.sqlite .venv/bin/python manage.py spectacular --validate --fail-on-warn --file /tmp/govtic-code-review-20261020-iNwme1/schema.yml
```

Ruff reported no issues; Django reported zero system-check issues; no model/migration drift was detected; the OpenAPI schema validated. Schema generation emitted a DRF `min_value` type warning, which did not fail schema validation and is not counted as a confirmed application defect.

### Completion state

At review delivery, the reviewed commit and tracked application files remained unchanged. The index was unchanged; the report was a newly created file, and the evidence directory was ignored. No fixes, commits or migrations against an application database were performed during the review. The dedicated PostgreSQL review container was removed after testing; `cleanup.log` records its cleanup. Final review `git diff --check` and `git diff --cached --check` passed.

## Follow-up repair

The user subsequently authorized fixing all reported bugs. F01–F06 now have implemented repairs and regression coverage, detailed in [the fix report](codebase-fixes-2026-10-20.md). Final validation passed 1,594 SQLite tests, 11 PostgreSQL regressions on the migrated schema and one Chromium journey. The repair includes an additive migration to retain a record's term separately from a flow's chosen scheduling deadline. Broader baseline PostgreSQL failures and compatibility limits for historical runs are documented in the fix report. Changes are unstaged and uncommitted.
