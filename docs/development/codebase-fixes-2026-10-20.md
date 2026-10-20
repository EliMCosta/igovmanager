# Fixes for the 2026-10-20 application review

Addresses F01–F06 in [the original review](codebase-review-2026-10-20.md). The changes are based on commit `222de4abeea793a07b349ab6bc902204b6ce9134` and remain uncommitted.

## Changes

| Finding | Repair and regression coverage |
| --- | --- |
| F01 | Flow overview queries now apply each kind's permission scope to the source record's unit. `FlowType.unit_field` supplies the ORM path (`unit_id` for contracts, `demand__unit_id` for procurements). The process instance keeps its process unit. Tests cover colleagues in child units, readers, unrelated units, restricted demands, and changes to the record's unit. |
| F02 | `ContractRenewalFlow.start_blocker()` rejects a flow already completed for the current contract term. The engine checks this while holding the record lock. A new `ProcessInstance.subject_target_date` snapshot keeps the term separate from an operator-chosen deadline, so custom deadlines and a stale form cannot bypass the guard. Tests verify default/custom deadlines, direct service and HTTP rejection, legacy fallback, a new term's successful start, and restarting a cancelled cycle. Portuguese and Spanish messages are included. |
| F03 | Every outgoing supplier creation consumes the synchronization allowance, including refused creations. Skipping an already listed supplier consumes no item allowance; the elapsed-time deadline still applies. Tests cover rejected and successful requests and a skipped supplier with no allowance remaining. |
| F04 | The query parser preserves the quoted-token flag when compiling custom-field comparisons and IN lists. Quoted digit strings retain their type and leading zeroes; unquoted numbers retain numeric comparison. Tests cover TEXT, CHOICE, LABELS and NUMBER fields through ORM queries and the task API. |
| F05 | The HTTP handler atomically updates the token only when its note still equals the initially read value. An overlapping handler that loses this claim skips dispatch and leaves the winning result intact. A real two-connection PostgreSQL test verifies one request, one successful signal, a completed process and no incident. Sequential crash recovery, cancellation and explicit-retry tests remain in the affected suite. |
| F06 | Reviewed the stale process attestations and recorded their current sources. The renewal catalog instruction, its activity summary, two BPMN files and translations now include the completed-term refusal. Source attestations for both changed flow classes were also reviewed. |

## Process review evidence

The pre-existing drift was compared with the implementation changes in `de68128e` and the current catalog:

- **Catalog topology:** the additions in `governance/signals.py` provision built-in processes after migrations or assignment of a root-unit head. Existing canonical-node synchronization and dependency rules are unchanged.
- **Contract administration:** the view's legacy `FlowRun` existence check became `flows.has_run()`, which reads the process instances now used by record flows. Contract registration and maintenance semantics are unchanged.
- **Process improvement:** `bpm.install()` installs the platform's built-in version as a simplified edit, and `record_owner_change(system=True)` records no human audit actor. The catalog already explicitly describes this platform path; ordinary owner publication and independent review rules retain their meaning. Built-in installation tests verify the resulting version, change record and system audit attribution.
- **Contract renewal:** the start instruction now states the completed-term refusal enforced by F02. The activity summary and diagrams were regenerated with the repository's graph builder and validated in bpmn-js.
- **Procurement flow:** the new unit-field metadata maps overview scope to the demand's unit; procurement start, award and lifecycle rules are unchanged. Its visibility regression also checks that restricted demands stay protected.

## Verification

| Final check | Result | Evidence |
| --- | --- | --- |
| Affected SQLite workflows, process reference and language suites | **1,594 passed**, 25 warnings; 93.87 seconds | `validation-sqlite.log`, `validation-sqlite.xml` |
| PostgreSQL regressions on the migrated schema | **11 passed**, 3 warnings; 89.33 seconds | `migrated-postgres.log`, `migrated-postgres.xml` |
| Chromium journey: colleague overview, custom-deadline renewal replay, numeric-text task query | **1 passed**, 3 warnings; 10.26 seconds | `browser.log`, `browser.xml`, `browser/*.png` |
| Renewed BPMN process and start activity | Both generated, imported and validated in bpmn-js | `diagrams.log` |
| Ruff, Python formatting, Django system checks, migration drift, tracked whitespace | Passed | Command results; final Git state |

The PostgreSQL regression run covers both record types, default/custom renewal deadlines and legacy fallback, successful/refused GLPI attempts, all four custom-field types, and a genuine two-thread HTTP replay with independent database connections. The browser uses separate authenticated personas and verifies the persisted completed renewal still has only one instance after the refused submission.

Broader parallel PostgreSQL validation is **not claimed green**. A clean archive of the original commit reproduced existing mixed-run permission and localization failures: **167 passed, 9 failed, 4 setup errors** (`baseline-postgres.log` and `.xml`). These include `bpm.require()` refusing fixture actors before the tested HTTP/service behavior runs. Three representative existing failures passed in isolation (`existing-isolated-postgres.log`). The final 11-case migrated regression run above is separate from those failures. A pre-migration per-file exploratory run was superseded and interrupted at 154 passes; it is not a completed validation result.

The full default 9,000-plus-test suite from the review was not repeated; the affected workflows and all process-reference contract tests were rerun instead. F06's previously failing attestation check now passes within the SQLite result above.

Logs, JUnit files and browser screenshots are stored under `artifacts/codebase-fixes-2026-10-20/`. Intermediate investigation logs are retained there and are distinct from the final results listed above.

The dedicated PostgreSQL instance uses an ephemeral data directory and is separate from the existing application stacks. The fixes include one additive migration for `ProcessInstance.subject_target_date`, tested against disposable databases; it has not been applied to an application database. Historical instances have no term snapshot and retain the previous interpretation of their stored target date. A historical custom deadline cannot be distinguished from the original term using data the old model did not retain.

The migration is `governance/migrations/0004_processinstance_subject_target_date.py`. Apply it as part of deploying these changes. Existing application stacks were not rebuilt or reconfigured. Changes remain unstaged and uncommitted; the second-pass review report was left untouched.
