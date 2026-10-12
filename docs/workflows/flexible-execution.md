# Flexible planning execution and recurring work

An action is a commitment of a plan. Its principal alignment is exactly one strategic, tactical or operational objective. The objective hierarchy itself remains unchanged. Strategic objectives retain their exclusive key results; KPI/KRI rules are unchanged.

A strategic-plan action selects an objective of its own revision. A tactical-plan action selects either a strategic objective of its referenced strategic revision or a tactical/operational objective of its own revision. A goal is optional and must target that same objective and revision. The optional macroaction also supports the same strategic objective. Existing consolidated plans remain supported. Submission requires aligned actions, without artificial intermediate objectives; uncovered objectives produce visibility-scoped warnings. Other approval requirements still apply.

```mermaid
flowchart TD
  S[Strategic ICT objective] --> T[Tactical objective]
  T --> O[Operational objective]
  S -. principal alignment .-> A[Plan action]
  T -. principal alignment .-> A
  O -. principal alignment .-> A
  A --> P[Project]
  A --> W[Standalone activity]
  A --> R[Routine]
  P --> PT[Project tasks]
  R --> RT[Occurrence tasks]
```

The three alignment arrows are alternatives. The execution relationships are many-to-many. Project tasks contribute through their project; recurring occurrences contribute through their routine. Packages and milestones cannot be linked as standalone execution. Regularize direct action links before moving an activity into a project. Creating a link requires management of the action and access to the target; it grants no target permissions. Changing the target still requires its own permissions.

“Action execution” shows projects, activities and routines, with formal decisions and follow-up references in a separate group. Work completion never completes the action or its objectives. Official progress is recorded and approved in monitoring; the project-based suggestion is available only for actions executed exclusively by projects. Shared effort is evidence, never an exclusive action cost: consolidated queries use distinct visible task identities before summing time entries. Approved monitoring reports continue to use their frozen official snapshots; the execution page is a current operational view.

New plan revisions copy alignment, retaining predecessor references. Existing execution is offered for explicit relinking for all three types. Reusing a routine preserves its schedule, cursor and occurrence history.

## Routines

Create a draft under **Tasks → Routines**, select its unit, administrator and either executor or role/capability pool, then define its schedule. Services and processes are optional context. Inspect the nominal dates, due dates and backlog before explicitly activating it. Creation and migrations never activate a routine.

Daily, weekly (selected weekdays), monthly and annual calendars use an interval and the stored institutional time zone. Recurrence is based on dates, independent of completion. Monthly dates retain their original day and clamp to the last day when needed; February 29 becomes February 28 in non-leap years. Due dates add calendar days to the immutable nominal date. Several occurrences can remain pending simultaneously.

Schedule edits create future versions. Existing occurrences and earlier pending obligations retain the applicable version. A pause excludes unissued dates within its explicitly paused interval, including the day of resumption; generation resumes the next day. Closing stops obligations from the closure date onwards. Historical backlog before a pause/closure remains recoverable. Already emitted tasks remain in the ordinary task queues, and cancellation requires its own reason and permission.

The `work.routines` durable job is enqueued on activation/resumption and periodically by the existing scheduler. It emits up to 100 occurrences per routine per transaction and queues further batches. A routine lock and unique `(routine, nominal_date)` constraint prevent duplicate tasks under retries and concurrent workers. A failed batch rolls back tasks and the processing cursor together; other routines continue. Generation rechecks the unit, administrator and assignment permissions. Calendar versions and occurrences also reject database updates, including bulk writes. Contract obligations retain their independent existing recurrence mechanism.

## Execution authority

The first start or direct completion of linked work requires a current authorized action or an urgent authorization. Reopened work is reevaluated before starting again. Independent work runs without a plan action: routine occurrences, manual tasks and plain tasks created from a process cycle are never blocked for lacking one, and are gated by their action only once linked. Module work (changes, releases, continuity, indicators, risks) keeps its module gate. Continuity, indicators and risks are covered on their own records; the modules gated through their work (changes, releases and their stages, control assessments, external-audit diligences, finding actions) say so on the task page: until a planning manager links the work, its execution step stays blocked. A cycle manager links it from there, picking one of the unit's in-force plan actions; anyone else is told whom to ask. Other module work (a guiding-document revision, a service improvement, a contract obligation) runs free until linked, like independent work. A release inherits the plan link of the changes its stages carry out, so a covered change needs no second link for its release; a change shows the coverage it will need from its draft on. Evidenced ongoing work keeps its current behavior.

Source adapters identify the source object and stable responsibility key, distinguish execution from context, and recognize existing execution. Source-state guards run inside the audited save boundary; release start and operational reconciliation commands also call the authority service before dispatch. Completion, cancellation and formal decisions remain in their source modules. Approval, authorization and follow-up responsibilities do not impose a circular prerequisite on their own decisions. External observations are applied faithfully and missing coverage is recorded as `WORKFLOW_EXTERNAL_EXECUTION_WITHOUT_PLANNING`; an imported fact is not rejected retroactively.

## APIs and operational checks

- Action input retains `operational_objective`, adds `objective` (strategic) and `tactical_objective`, and accepts optional `goal`.
- `/api/v1/management/planning/actions/{id}/projects/` is preserved. `tasks/` and `routines/` use GET and POST `{task|routine, operation: link|remove}`. `execution/` returns the scoped combined view.
- `/api/v1/tasks/routines/` supports list/create/detail/update, GET `preview/` and `occurrences/`, and POST `activate/`, `pause/`, `resume/`, `close/`. Pause/closure require `reason`. Updates may include a nested future `schedule`. There is no public occurrence CRUD or routine DELETE.
- Task `origin`, `routine_occurrence` and `occurrence_date` are read-only provenance.

Monitor job results (`generated`, `pending`, `failures`), `last_success_at`, `processed_through` and `last_error`. Repair permissions/assignment on the routine, then let the periodic sweep retry or, as its owner, use "Generate again" on the routine page; do not advance its cursor manually or delete emitted tasks. Keep the normal worker and scheduler running. Disabled Tasks suspends generation until reenabled; downtime is recovered using original dates.

Deploy migrations through the normal release procedure. The action migration diagnoses inconsistent legacy alignment before writing and backfills macroactions from their strategic goals. Legacy-representable payloads retain their earlier shape; snapshots, hashes, decisions and publications are not rewritten. Reversal refuses direct alignments or recurring/link/start data that the former schema cannot represent. Validate upgrades and reversals on a disposable copy before production rollout.
