# Process execution monitoring

[Workflows](README.md) · [Process catalog](process-catalog.md) · [Data model](../architecture/data-model.md#process-execution-monitoring)

Execution monitoring shows the concrete executions of workflows that the platform itself runs: where each one is waiting, how long each step took, what was returned, and which audited operation proves each fact. It **observes**. The domain services still own every state and rule; there is no second state machine and no process engine. BPMN diagrams stay documentary.

It is separate from institutional monitoring. Operational figures are calculated automatically over the viewer's authorized scope. Institutional results remain the **approved** indicator measurements, which go through the existing independent review.

## Coverage

| Catalog process | Status | Execution | Activities |
| --- | --- | --- | --- |
| GOVTIC-1.1.1 `guiding-documents` | Instrumented | Guiding document revision | prepare → review |
| GOVTIC-1.1.2 `governance-decisions` | Instrumented | Governance decision | follow |
| GOVTIC-2.1.1 `planning-foundation` | Instrumented | Planning foundation revision (work plan) | prepare → review |
| GOVTIC-2.1.2 `needs-inventory` | Instrumented | Planning foundation revision (inventory) | prepare → review |
| `strategic-plan` (IT strategic and consolidated plans) | Instrumented | IT plan revision | prepare → appraise → review |
| `tactical-plan` | Instrumented | IT plan revision | prepare → appraise → review |
| GOVTIC-6.1.1 `measurement-approval` | Instrumented | Individual indicator measurement | prepare → review |
| GOVTIC-6.1.2 `planning-monitoring` | Instrumented | Planning monitoring period | prepare → review |
| GOVTIC-2.4.1 `budget-appropriations` | Counted by volume | Appropriations, movements and exports | — |
| All other catalog processes | Pending | See [Mapping (proposed)](#mapping-proposed) | — |

**Counted by volume.** A workflow that has no case starting and ending is not projected into executions. Each audited operation it maps is counted once, as an append-only `OperationalEvent`, under the catalog task it performs. The record carries the audit row as evidence and the unit of the audited record (or of its parent, after a deletion). Its process page shows:

- operations per task in the period, with tasks that only read or validate shown as "—";
- a 12-month history;
- the diagram with the count in each activity.

There are no cycle times, queues, executions or measurements. Operations without a unit, such as an export of the reader's whole scope, are visible only to readers with global scope. Collection, recovery and backfill are the same as for executions.

**Portfolio → Processes → Execution monitoring** shows this matrix. It is not complete monitoring of the platform.

## Mapping (proposed)

Triage of the workflows that were not yet instrumented (2026-10-14). The status is **proposed** until the row's rollout wave lands; rows instrumented since then are listed under [Coverage](#coverage).

There are two modes:

- **Case.** One record runs from a start to an end. It gets an execution, activities, cycle time and rework.
- **Volume.** A workflow with no case. Its audited operations are counted per catalog task and period.

Most transitions can be observed generically. Every audited save, and also every `QuerySet.update()` / `delete()` / `bulk_create()` (`core/audit_writes.py`), writes an `UPDATE` with before/after snapshots. A state change is therefore `before[field] != after[field]`.

| Process | Mode | Subject (state field) | Notes |
| --- | --- | --- | --- |
| `governance-decisions` | Case | `governancedecision` (`status`) | Referral is recorded on the planning demand (`metadata.source`) |
| `catalog-topology` | Volume | catalog records, `topologyedge`, `release` | Inspect/validate are not observable; GLPI sync is noisy |
| `architecture-transition` | Volume | `WORKFLOW_ARCHITECTURE_*` events | Impact is read-only |
| `planning-foundation` | Case | `planningfoundationrevision` (`state`) | Ends at `DIAGNOSIS_DRAFT`; the cycle has no single unit |
| `needs-inventory` | Case | `planningneedcampaign` + foundation `INVENTORY_*` | Starts on the foundation `UPDATE` to `DIAGNOSIS_DRAFT` |
| `demand-solutions` | Case | `planningdemand` (`state` + `triage`) | Restricted demands; a solution covers many needs |
| `planning-assurance` | Volume | assessments, allocations, plan gates | Many-to-many; no single case |
| `portfolio-programs` | Case | `work.program`, `work.managementportfolio` (`status`) | Two subject models |
| `budget-appropriations` | Volume | `budgetappropriation`, `budgetmovement` | Exports have no unit |
| `financial-ledger` | Volume | `financialentry` by `entry_type` | Imports look like manual entries |
| `financial-reporting` | Volume | `financialforecast`, exports | 3 of 6 tasks are read-only |
| `project-delivery` | Case | `work.project` (`status`) | Reopened after completion |
| `task-execution` | Case | `work.task` (`status`), `MANUAL` activities and milestones only | High volume; participant visibility |
| `scrum-delivery` | Case | `work.sprint` (`state`) | Backlog refinement counted as volume |
| `project-scheduling` | Volume | dependencies, `SCHEDULE_APPLIED`, baselines | Simulation is not observable |
| `project-changes` | Case | `work.projectchange` (`state`) | |
| `routine-lifecycle` | Case | `work.routine` (`state`) | Occurrences counted as volume |
| `service-practices` | Volume | `processpractice`, `changepolicy` | Review scheduling only notifies |
| `service-levels` | Volume | agreements, observations, evidence | GLPI volume |
| `service-handover` | Case | `planningoperationalhandover` (derived from `accepted_at`) | |
| `configuration-verification` | Volume | `configurationobservation`, configuration improvements | |
| `change-control` | Case | `changeassessment` (`status`) | The post-change review is recorded after the end |
| `release-delivery` | Case | `governance.release` (`state`) | Parallel stages; reopened after completion |
| `acquisition-catalogs` | Case | `acquisitioncatalogversion` (`state`) | Global, no unit |
| `acquisition-execution` | Volume | immutable acquisition records | Unit through the item's contract, action or need |
| `procurement-flow` | Case | `planningprocurement` (`state`) + `work.flowrun` (`procurement`) | Restricted demands |
| `contract-administration` | Volume | contract register records | Worker imports excluded |
| `contract-review` | Case | `contractperformancereview` (`state`) | Same shape as guiding documents |
| `supplier-evaluation` | Case | `supplierevaluation` (`state`) | Evaluator handover is not rework |
| `contract-renewal` | Case | `governance.contract` per term + `work.flowrun` (`contract-renewal`) | No stored state; the renewal window opens by time |
| `risk-assessment` | Case | `governancerisk` (`status` + `RISK_ASSESSED` decision) | Long-lived; policy counted as volume |
| `risk-treatment` | Volume | treatment events on the risk, referrals, actions | |
| `compliance-baseline` | Case | `compliance.baselinerevision` (`state`) | |
| `control-assessment` | Case | `compliance.controlassessment` (`state`) | Campaign counted as volume |
| `control-exception` | Case | `compliance.controlexception` (`status`) | Renewal is a new record |
| `compliance-reports` | Case | `compliance.compliancereport` (`status`), `governance.grcreport` (`state`) | Custom read rule for GRC reports |
| `control-test-procedures` | Case | `compliance.controltestrevision` (`state`) | No discard: drafts stay open |
| `audit-diligence` | Case | `compliance.externalauditdiligence` (`status`) | Response events go to the diligence |
| `finding-response` | Volume | finding, response and action events | The finding has no state; verification is computed |
| `finding-dispositions` | Case | `compliance.findingdisposition` (`decision`) | |
| `continuity-plans` | Case | `continuityplan` (`status`), one execution per approval cycle | |
| `continuity-exercises` | Case | `continuityexercise` (`outcome`) | Execution itself is not observable |
| `measurement-approval` | Case | `indicatormeasurement` (`state`), individual measurements only | Planning-origin measurements follow the period |
| `planning-monitoring` | Case | `planningmonitoringperiod` (`state`) | Periods are created ahead of time |
| `execution-authorization` | Case | `planningexecutionauthorization` (`decision`) | Ends at the decision |
| `execution-monitoring-maintenance` | Volume | corrections, prepared measurements | Maintenance runs are not audited |
| `process-improvement` | Case | `processcycle` (`state`) | Visibility follows `bpm.visible` |
| `service-improvement` | Case | `serviceimprovement` (derived from `effective` and `action_recorded_at`) | No cancel path |
| `publication` | Case | `governance.publication` (`state`), one execution per publication cycle | Polymorphic unit |
| `audit-inspection` | Volume | (none yet) | Only reads; needs an audited verification run |
| `identity-access` | Volume | `roleassignment` by source, units, roles, MFA events | Global readers only |

What this means for the engine:

- **One execution per cycle.** A record can repeat its cycle on the same row or reopen after its end (publication, contract term, continuity plan, project, task, release). That starts a new execution of the same subject, linked to the previous one. Nothing reopens.
- **Declared state.** The state field is declared per subject (`state`, `status`, `decision`) or derived by a function. The same applies to start states, cancel states and rework states.
- **Routing across objects.** A subject type may serve several workflows (`work.flowrun` by `flow_type`). A workflow may have several subject types. An event on a child record may move its parent (lot → procurement, response → diligence).
- **One source per transition.** A save and its `WORKFLOW_*` event describe the same fact, so mappings use the state diff unless the domain only records a `WORKFLOW_*` event.
- **Domain visibility.** Some records are visible to fewer readers than their unit scope: restricted demands, BPM cycles, contract reviews, participant tasks, GRC reports. Their executions are filtered through the domain's own visibility rule.

The real audit gaps are:

- notifications and background jobs (reminders, alerts, queued work);
- `bulk_update`;
- read-only steps and rejected attempts;
- states that are derived over time (renewal window, review due).

Domain behaviour found during triage:

- A cancelled compliance campaign leaves its assessments open.
- A contract renewal decision and an exception decision are only generic updates.
- A financial import is indistinguishable from manual entries.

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
- An execution may have several open activities. The mapped domains are sequential today.
- A record that starts over gets a new execution of the same record, linked to the previous one: another cycle, or a reopening after the end. The previous execution keeps its outcome. Only the latest cycle is reconciled with the record.
- One record can serve several processes in turn. For example, a planning foundation revision is the work plan until its approval and then the needs inventory. The same audited operation can then end one execution and start the next, so each process has its own execution and its own event citing that operation.
- Records without a unit of their own, such as planning foundations, are visible only to readers with global scope.
- Monitoring periods start when their plan is approved. Their cycle time includes the wait until the period opens.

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
| Deadline compliance | Completed executions whose cycle time is within the execution target ÷ completed executions × 100 | Completed in the period with complete history; not calculated without an execution target |

Rules applied everywhere:

- Times are elapsed calendar time, including waiting. They do not measure effort.
- Missing data shows as "—" and is never shown as zero.
- A period that starts before the first observed event is flagged as partial collection.
- Monthly series are grouped by completion month over the last 12 months. They show a target line only when an indicator links a target to the median cycle time.

## Owners

A workflow's owner is the owner of the organizational process (`ITProcess`) that lists it in `workflow_keys`, in the unit branch of the execution. For a given unit, the nearest process up the branch counts (`owner_for`); there is no separate registration. The panel lists the owners of the linked processes the reader can read. A workflow no readable process links to shows *No owner*, and its escalations go only to the responsible person.

## Targets

A target says how many calendar days an activity, or the whole execution, should take. Targets are kept per process in `ActivityTarget`. They are observation targets: they don't change the records' own deadlines (`due_date` fields, domain alerts), and they apply to the executions of every unit. Setting them needs global `PROCESSES_MANAGE` update. Each change is audited.

With targets, the process page shows:

- deadline compliance, against the execution target;
- the number of executions past a target now: waiting in an activity longer than its target, or older than the execution target (partial histories count from their first observed event);
- for each activity, its target, the stays past it now, and the share of finished stays within it.

The execution list filters executions past a target. A prepared measurement records the execution target in force, so recalculation uses the same target.

## Alerts

The daily job `process_monitoring.alerts` (`alert_overdue`) looks at the open work of workflows that have targets:

- An activity stay past its target notifies its responsible person, with a link to the execution. An execution older than the whole-execution target notifies the responsible people of its open stays.
- From 7 days late (the 7- and 30-day milestones of `overdue_milestone`), the owner of the supporting organizational process for the execution's unit is notified too.
- Each person gets one notice per stay and milestone; later runs don't repeat it. When the stay ends, or is no longer late after a target change, its unread notices are marked read.

Without a target there is no alert, so the domains' own deadline reminders are not repeated. Alerts don't depend on the reader's scope: they go to the people who hold the work.

## Improvement from a deviation

When the selected period has work past a target, compliance below 100% or returns, the process page offers **Open improvement** for each organizational process that lists the workflow in `workflow_keys`, if the reader may start an improvement in its unit. The reader chooses the measure, and the improvement form opens prefilled.

On start, `operational_origin` computes the measure over the population a prepared measurement uses (the workflow's executions in the process unit's branch) and freezes it in `ProcessCycle.origin_snapshot`: `kind: "operational"`, workflow, measure, period, value, execution target, population and excluded counts, the computation time, and the same digest as `MeasurementComputation`. The cycle page shows this evidence in the reader's language. The snapshot cannot change afterwards, and the workflow must support the process when the cycle is created. A process that already has an open cycle continues it, as before.

## Institutional measurements

A `PerformanceIndicator` of an organizational process whose `workflow_keys` includes an instrumented workflow can be linked to one operational measure (`IndicatorOperationalSource`) from the workflow monitoring page. The source records its selected `workflow_key`, so a process supported by multiple workflows still has an unambiguous measurement population. Linking requires indicator update permission. An indicator prepared from another supporting workflow says so; choosing a measure for it moves its source to the new workflow (with an "Operational source moved to this workflow." message), and only clearing the choice leaves it intact. The process page links monitoring only for supporting workflows the reader can monitor, and marks those not observed. Existing reference process sources are preserved by migration `0062_process_workflow_links`.

**Prepare draft measurement** (requires indicator create permission and read access to the process unit):

1. It computes the measure over a closed period, for every execution in the organizational process's unit branch. This population is independent of the viewer's filters.
2. It creates a **DRAFT** `IndicatorMeasurement`, plus an immutable `MeasurementComputation` holding the formula, population IDs, denominator, exclusions, coverage and digest.
3. Submission, return and approval use the existing flow. Nothing is auto-submitted or auto-approved, and planning gates still apply.

A user who cannot read the executions of the source workflow gets a message instead of an error page when preparing a measurement. Approved measurements never change. Recalculation uses the workflow recorded in each immutable computation, even if the organizational associations or indicator source later change. When events recorded later would give a different value, the page shows **Recalculated value differs** next to the approved value. No tasks or improvement cycles are created automatically.

## Pages and permissions

All pages live under **Portfolio → Processes**, on the **Execution monitoring** tab:

- **Workflow panel (overview):** every catalog workflow, grouped by category, with:
  - how it is observed (executions, volume, partial or pending) and its owners;
  - for workflows the reader can monitor: executions in progress, completed in the period (or operations counted), executions past a target, the oldest pending execution, compliance with the execution target, the share with returns, divergences and a health status.

  It can be filtered by category, by health (*Needs attention*: work past a target or divergent executions; *No deviation*; *Nothing observed yet*) and to the processes the reader owns. The figures come from grouped queries, one group per distinct set of read capabilities, so the page does not run one query set per workflow.
- **Process page** (also accessible from the workflow documentation and organizational process links): position and pending work, measures, queues and stays, the 12-month history (with a table view), institutional indicators, and the BPMN diagram with waiting counts.
- **Execution list:** filters by record, status, waiting activity, returns or divergence, and history coverage; also receives indicator drill-downs.
- **Execution detail:** activities, a timeline with actor, collection mode, definition version and audit evidence, and corrections.

Owners of an instrumented workflow, meaning those who can read its records, reach its monitoring from their own module's **Workflows for this feature** panel even without Processes catalog access. They see only the workflow documentation they can reach, and the processes module must be enabled.

Access requires Processes read navigation (or, for the owners above, the workflow's own records) plus the domain read capability:

- Guiding documents: `GUIDING_DOCUMENTS_MANAGE` / `_REVIEW`.
- Plans, planning foundation, needs inventory and monitoring periods: `PLANNING_MANAGE` / `_APPROVE` / `_MONITOR`.
- Governance decisions: `GOVERNANCE_MANAGE`.
- Indicator measurements: `INDICATORS_MANAGE` / `_REVIEW`.

Every query, aggregate, chart, queue and drill-down starts from the same scoped queryset (`process_execution.executions`), within the actor's units and the selected analysis unit. The overview and process-page dashboards apply the selected analysis unit like the execution list, and drill-down links keep their measure and period when the list filters change. Filters narrow that scope and never widen it. An execution outside the scope returns 404. The audit evidence link appears only for `AUDIT_VIEW` holders. Divergences, event origins and corrections (with their reason and original time) display in words in the reader's language; divergences are stored as a compact code, and legacy free text is shown unchanged.

BPMN overlays appear only on elements whose IDs a test validates against the catalog diagram of the current version. The same figures are in the queue table.

## Activation

1. Apply migrations `governance.0035_process_execution`, `0077_process_execution_cycle`, `0078_operational_event` and `0079_activity_target` (`manage.py migrate`). They create the tables and, on PostgreSQL, the append-only trigger.
2. Run the job worker. The scheduler enqueues `process_monitoring.maintain` hourly and `process_monitoring.alerts` daily. Live collection starts right away; the job only recovers and reconciles.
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

Workflow panel, with the same 10,000 executions spread over the 7 workflows observed through executions (`BENCH_SPREAD=1`), median of 5 runs. Before is the per-workflow overview it replaced:

| Actor | Before | Panel |
| --- | --- | --- |
| Global | 222–270 ms / 169 queries | 79 ms / 21 queries |
| Directorate | 237–240 ms / 183 queries | 86 ms / 28 queries |

The number of queries does not grow with volume. Aggregates are computed on request from indexed columns; no snapshot table is needed at this scale.

## Extending

Most workflows are a record whose stored state says where it waits. Declare them as a `StateFlow` in the category module under `governance/services/instrumentations/`, and add it to that module's `INSTRUMENTATIONS`:

- `activities`: stored state → catalog activity id (`nodes[].id`; the diagram element is `Activity_<id>`);
- `ends`: stored state → (outcome, path). An outcome `CANCELLED` cancels the execution. The path may depend on the state left, as in `{None: "review", "DRAFT": "reuse"}`;
- `start`, `rework`, `discard` (deleting in these states cancels), `ignored` (states outside this process) and `beyond` (states reached only after the end);
- `responsible` (activity → snapshot field), `unit_field` (ORM path; `""` when there is none), `predecessor_field`, `where` (records that belong to the process);
- the read capabilities (`roles`) and the rework definition.

Transitions are read from the before/after snapshots of the audited save, so the domain code needs no change. A save and its `WORKFLOW_*` event describe the same fact, and only the save is read.

Then:

1. Bump `mapping_version` when the meaning of existing events changes.
2. Remove the process from `PARTIAL`.
3. `tests/unit/test_process_execution.py` checks that every stored state is mapped and that every activity exists in the diagram.
4. Run `backfill_process_events --dry-run` to see the history it would reconstruct.

A workflow with no cases is a `VolumeFlow`: a list of `Tally` rules. Each rule takes an audited record type and its actions, optional conditions on the snapshot (`where`), a field that must change (`changed`) or a function of the audit event (`when`), the catalog task it counts under, and the unit path. The first matching rule counts the operation.

Workflows that don't fit a single state field keep a custom instrumentation with the same interface (`observed`, `classify`, `subject`, `steps`, `expected`, `current_states`, `open_records`). See `GUIDING_DOCUMENTS` / `PLANS` in `process_execution.py`.
