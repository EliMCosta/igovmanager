# Process execution monitoring

[Workflows](README.md) · [Process catalog](process-catalog.md) · [Data model](../architecture/data-model.md#process-execution-monitoring)

Execution monitoring shows the concrete executions of workflows that the platform itself runs: where each one is waiting, how long each step took, what was returned, and which audited operation proves each fact. It **observes**. The domain services still own every state and rule; there is no second state machine and no process engine. BPMN diagrams stay documentary.

It is separate from institutional monitoring. Operational figures are calculated automatically over the viewer's authorized scope. Institutional results remain the **approved** indicator measurements, which go through the existing independent review.

## Coverage

| Catalog process | Status | Execution | Activities |
| --- | --- | --- | --- |
| GOVTIC-1.1.1 `guiding-documents` | Instrumented | Guiding document revision | prepare → review |
| `strategic-plan` (IT strategic and consolidated plans) | Instrumented | IT plan revision | prepare → appraise → review |
| `tactical-plan` | Instrumented | IT plan revision | prepare → appraise → review |
| `measurement-approval`, `planning-foundation`, `needs-inventory`, `planning-monitoring` | Partial | Transitions are audited but not yet mapped to executions | — |
| All other catalog processes | Pending | — | — |

**Portfolio → Processes → Execution monitoring** shows this matrix. It is not complete monitoring of the platform.

Mapping rules:

- An execution starts when the revision is **created as a draft**. Legacy plan registration and revisions created in other states are not executions.
- A new revision is a new execution, linked to the previous one. Nothing reopens.
- Deleting a draft or returned revision cancels the execution.
- Revoking an approved guiding document is recorded after the end; the execution stays completed.
- A plan approval uses the gate of its immutable planning decision. Committee appraisal moves the plan to review or returns it to preparation; the final approval completes it. Reusing a previous approval (carry) completes it on the `reuse` path.
- **Rework:**
  - Guiding documents: a return by the reviewer.
  - Plans: a return by the appraisal, by the approval body or for strategic realignment.
  - Voluntary withdrawal from deliberation is counted separately.
- An execution may have several open activities. Both mapped domains are sequential today.

## Collection guarantees

Every mapped operation already writes a hash-chained `AuditEvent` in its own transaction, whatever the entry point (web, API, jobs, integrations). An audit observer (`core/audit.py`, registered by `governance/apps.py`) converts the audit row into a `ProcessEvent` inside that same transaction.

| Guarantee | How |
| --- | --- |
| Atomic with the operation; nothing on rollback | Same transaction as the audit row |
| Durable delivery without `on_commit` | The audit log is the outbox. The observer runs in a savepoint, so a failure never blocks the operation; the hourly job re-ingests audit rows that have no event. |
| Idempotent | `ProcessEvent.audit_event` is unique. Ingestion checks for it under the execution's row lock and tolerates the constraint race. Tested on PostgreSQL with concurrent recoveries. |
| Immutable evidence | Model `save`/`delete` guards, plus a PostgreSQL trigger that rejects `UPDATE`/`DELETE` on process events |
| Late events | Projection replays events by occurrence time. An event recorded more than an hour after it happened is marked late. |
| Corrections | A user with the `PROCESSES_MANAGE` update capability records a new event with the real instant and a reason, audited as `PROCESS_EVENT_CORRECT`. The original event stays as evidence and is excluded from the projection. |
| Reconciliation | The job compares each execution with its source record. It **flags** a divergence and never corrects it; the source record prevails. |
| Versioning | Each event keeps the `ProcessDefinition` (catalog version + mapping version) current when it was recorded |

Events derive only from the audit row and from immutable records such as planning decisions, never from the current record state. That is why the same code can rebuild history.

**Maintenance job.** `process_monitoring.maintain` runs hourly from the scheduler:

1. It recovers the last 7 days of audit rows that have no event.
2. It rebuilds projections flagged `needs_rebuild`.
3. It reconciles executions with their source records.

It works in batches, so an interrupted run resumes without duplicates. When no successful run is recorded in the last 3 hours, the pages show **Update delayed**.

## Measures

Every measure uses the process's executions in the viewer's authorized scope. Periods use local calendar dates and are inclusive. The default period is the last 90 days. Each measure shows its formula, denominator and exclusions, and links to the executions behind it.

| Measure | Formula | Population |
| --- | --- | --- |
| Started | Count of executions whose start was observed in the period | Excludes partial histories (start unknown); the number excluded is shown |
| Completed / cancelled | Count by the date of the end event | All |
| In progress | Position at the end of the period (or now), and the ages of pending executions | Partial histories count from their first observed event ("at least") |
| Cycle time median / p90 | End − start in calendar days; p90 uses linear interpolation | Completed in the period with complete history |
| Rework rate | Executions with at least one return ÷ completed executions × 100 | Completed in the period with complete history |
| Time per activity | Median / p90 of finished stays; current queue and oldest wait | Stays exited in the period; open stays of running executions |
| Deadline compliance | Not calculated: no deadline rule exists for these processes | — |

Rules applied everywhere:

- Times are elapsed calendar time, including waiting. They do not measure effort.
- Missing data shows as "—" and is never shown as zero.
- A period that starts before the first observed event is flagged as partial collection.
- Monthly series are grouped by completion month over the last 12 months. They show a target line only when an indicator links a target to the median cycle time.

## Institutional measurements

A `PerformanceIndicator` of an organizational process whose `workflow_keys` includes an instrumented workflow can be linked to one operational measure (`IndicatorOperationalSource`) from the workflow monitoring page. The source records its selected `workflow_key`, so a process supported by multiple workflows still has an unambiguous measurement population. Linking requires indicator update permission. An indicator prepared from another supporting workflow says so; choosing a measure for it moves its source to the new workflow (with an "Operational source moved to this workflow." message), and only clearing the choice leaves it intact. The process page links monitoring only for supporting workflows the reader can monitor, and marks those not observed. Existing reference process sources are preserved by migration `0062_process_workflow_links`.

**Prepare draft measurement** (requires indicator create permission and read access to the process unit):

1. It computes the measure over a closed period, for every execution in the organizational process's unit branch. This population is independent of the viewer's filters.
2. It creates a **DRAFT** `IndicatorMeasurement`, plus an immutable `MeasurementComputation` holding the formula, population IDs, denominator, exclusions, coverage and digest.
3. Submission, return and approval use the existing flow. Nothing is auto-submitted or auto-approved, and planning gates still apply.

A user who cannot read the executions of the source workflow gets a message instead of an error page when preparing a measurement. Approved measurements never change. Recalculation uses the workflow recorded in each immutable computation, even if the organizational associations or indicator source later change. When events recorded later would give a different value, the page shows **Recalculated value differs** next to the approved value. No tasks or improvement cycles are created automatically.

## Pages and permissions

All pages live under **Portfolio → Processes**, on the **Execution monitoring** tab:

- **Overview:** instrumented processes, coverage and deviations.
- **Process page** (also accessible from the workflow documentation and organizational process links): position and pending work, measures, queues and stays, the 12-month history (with a table view), institutional indicators, and the BPMN diagram with waiting counts.
- **Execution list:** filters by record, status, waiting activity, returns or divergence, and history coverage; also receives indicator drill-downs.
- **Execution detail:** activities, a timeline with actor, collection mode, definition version and audit evidence, and corrections.

Owners of an instrumented workflow, meaning those who can read its records, reach its monitoring from their own module's **Workflows for this feature** panel even without Processes catalog access. They see only the workflow documentation they can reach, and the processes module must be enabled.

Access requires Processes read navigation (or, for the owners above, the workflow's own records) plus the domain read capability:

- Guiding documents: `GUIDING_DOCUMENTS_MANAGE` / `_REVIEW`.
- Plans: `PLANNING_MANAGE` / `_APPROVE` / `_MONITOR`.

Every query, aggregate, chart, queue and drill-down starts from the same scoped queryset (`process_execution.executions`), within the actor's units and the selected analysis unit. The overview and process-page dashboards apply the selected analysis unit like the execution list, and drill-down links keep their measure and period when the list filters change. Filters narrow that scope and never widen it. An execution outside the scope returns 404. The audit evidence link appears only for `AUDIT_VIEW` holders. Divergences, event origins and corrections (with their reason and original time) display in words in the reader's language; divergences are stored as a compact code, and legacy free text is shown unchanged.

BPMN overlays appear only on elements whose IDs a test validates against the catalog diagram of the current version. The same figures are in the queue table.

## Activation

1. Apply migration `governance.0035_process_execution` (`manage.py migrate`). It creates the tables and, on PostgreSQL, the append-only trigger.
2. Run the job worker. The scheduler enqueues `process_monitoring.maintain` hourly. Live collection starts right away; the job only recovers and reconciles.
3. Optional: reconstruct history for records created before activation:
   ```
   manage.py backfill_process_events --dry-run   # report only, rolled back
   manage.py backfill_process_events
   ```
   It replays the existing audit log through the same mapping and marks events as reconstructed. Records whose draft creation is not in the log get **partial** coverage: no start and no cycle time. No steps, dates or results are invented.
4. Optional: on an organizational process associated with the workflow, link an indicator to an operational measure and prepare draft measurements.

## Performance

Measured on PostgreSQL with 10,000 executions (20,000 stays) over a 50-unit tree, as the median of 5 runs (`tests/performance/bench_process_execution.py`):

| Actor | Process page | Overview | Execution list | `summary` | `stays` | `monthly_series` |
| --- | --- | --- | --- | --- | --- | --- |
| Global | 134 ms / 31 queries | 156 ms / 59 | 57 ms / 16 | 42 ms / 16 | 30 ms / 1 | 19 ms / 1 |
| Directorate | 70 ms / 35 | 121 ms / 66 | 48 ms / 18 | 16 ms / 16 | 5 ms / 1 |  3 ms / 1 |

The number of queries does not grow with volume. Aggregates are computed on request from indexed columns; no snapshot table is needed at this scale.

## Extending

To instrument another process:

1. Add an `Instrumentation` in `governance/services/process_execution.py` with:
   - its audited actions → event codes;
   - the steps, and the activity IDs that match the BPMN `Activity_<id>` elements;
   - the expected source states for reconciliation;
   - the rework definition;
   - the read capabilities and the unit field.
2. Bump `mapping_version` when the meaning of existing events changes.
3. Remove the process from `PARTIAL`.
4. Extend the unit test that checks mapped activities against the diagram.
