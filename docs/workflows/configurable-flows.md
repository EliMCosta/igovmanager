# Configurable flows

A configurable flow is a sequence of dated steps that a record goes through, such as procurement or contract renewal. Each organization defines its own steps. Starting a flow creates every step as an ordinary task, and the flow is then reprojected from the real progress of those tasks. Flows are execution tracking. They do not change the state of the record they run for.

```mermaid
flowchart LR
  T[Flow template<br/>steps, durations, predecessors] -->|start| R[Flow run<br/>frozen copy of the steps]
  R --> K[One task per step]
  K -->|closed / started| P[Reprojection]
  P --> S{Projected end vs target}
  S --> ON[On track]
  S --> AR[At risk: slack below margin]
  S --> L[Late: after target]
```

## Settings

Administrators with **Manage configurable flows** (`settings.flows.manage`) maintain the flows under **Settings → Configurable flows**. The capability is granted to the Administrator role.

- **Template.** Set the flow type, a name, a safety margin in working days, whether the template is active, and whether it is the default for its type. Only one active default is allowed per type. A template can optionally be linked to an IT process. Duplicate a template to build a variant; the copy starts inactive.
- **Steps.** Each step has:
  - an order and a stable code (the order number when left blank);
  - a title;
  - a duration in working days;
  - exactly one of assignee, role or capability;
  - an optional unit (by default, the unit of the record);
  - predecessors: comma-separated codes. When left blank, the step depends on the previous step. Enter `-` for a step that starts with the flow.

  Parallel branches are allowed. Cycles, unknown codes and self-dependencies are rejected.
- **Detail.** The detail page shows:
  - the critical path in working days;
  - a simulation of the flow started today;
  - for each step code, the median and 80th percentile of the actual working days taken by completed flows. Use these to calibrate the estimates.
- **Institutional calendar.** Holidays and exceptional working days used by every flow. Monday to Friday are the default working days. Project calendars are separate.

Editing a template never changes running flows: each run keeps its own copy of the steps.

## Operation

The record page shows the flow panel. For contracts this is the renewal flow; for procurements it is the procurement flow. **Start flow** requires the flow type's operate capability (`contracts.records.manage` or `governance.planning.manage`) in the record's unit. The target date defaults to the record's date: the contract's current end date, or for a procurement, the end date of the contract it replaces. A renewal flow prepares a renewal already decided: it starts only after the contract records the "Renew" decision (which rests on an approved performance evaluation), inside the renewal window. Before the decision the flow panel only shows the latest start date and says to record the decision first; a decision not to renew, with or without a new procurement, offers no renewal flow.

When a flow starts:

1. Every step becomes a task. The task gets the planned start and due dates, its assignee, role or capability, the template's step description (or its position in the flow when there is none), and opens at the record, from which the run is reachable. Starting is refused when a step's assignee is inactive or cannot carry out tasks in the step's unit (the template form checks the same when the step names a unit).
2. The planned dates of each step become the step's baseline.
3. For contract renewal, the contract's renewal start date is set, which moves its renewal state to "Renewing" (the lifecycle status stays "Active").

Only one flow can run per record at a time.

The assigned person finishes each step from its task page, with the usual permission and checklist checks. Completing the last open step completes the flow. Cancellation remains controlled by the flow. After finishing a step, the task page links the steps that became ready. The person who started the flow can open and reassign its steps, so a step assigned to someone who can no longer act does not stall the run.

A completed renewal flow does not end the renewal: the contract stays "Renewing", with the next action "Add an addendum that extends the term", until an addendum extends the term (which starts the next cycle). The flow panel offers no new start for the same term.

**Projection** runs when a flow task is saved (once, after the transaction commits) and again daily. It follows these rules:

- A closed task keeps its actual dates. A cancelled task counts as a step that was skipped.
- A started task ends no earlier than today.
- A step that has not started begins on the working day after its latest predecessor ends, and never before today.

The run is **late** when the projected end is after the target date. It is **at risk** when the slack before the target is below the safety margin. The run owner and the record's responsible people are notified when the status gets worse. A run completes when all its tasks are closed. Ticking "default" on a template replaces the current default of its type, and the save message names the template it replaced.

**Latest start.** For types that report records needing a flow (contract renewal), the latest start is the target date minus the critical path minus the safety margin, in working days. Responsible people are alerted 30, 7 and 0 days before the latest start, and again after it has passed. Overdue starts are listed under **Tasks → Flows**, which also lists the runs visible to the user. A run, its start and its cancellation follow the record: whoever cannot read the record (a procurement of a restricted demand, for instance) does not see the run, and a step's task stays visible to its assignee or pool and to the record's readers.

A flow is cancelled, together with its open tasks, in these cases:

- the operator cancels it and gives a reason;
- the procurement is cancelled or the contract is closed;
- the daily job finds that the record no longer accepts a flow.

## Migration to processes

Flows are now edited as organizational processes (a list of steps, see [processes run for a record](executable-processes.md#processes-run-for-a-record)). `manage.py migrate_flow_templates --unit <unit code or id> --owner <username>` turns each active template into one; it saves nothing without `--apply`, and running it again skips what it already migrated.

- **The process.** The template's process when it is linked to one that has no version in force and runs for no other kind (or one whose version in force is the steps this command published from the template, when applying again after a revert); else a new planned process in the unit, owned by `--owner`, coded from the template's name (`CONTRACT-RENEWAL`, then `-2`…) in the first active process category. Its steps keep their title, description, duration, assignee, role or capability, unit, task template, presets and predecessors; the safety margin is the process's. Each step keeps its template code as `govtic:legacyCode`, so the per-step history (median and 80th percentile) counts the finished flows and the finished processes run for the same kind together.
  A linked process with another model in force is never overwritten: the output says "Linked process X already has a model in force; created Y instead (link kept for reference)".
- **Publication.** The owner publishes the steps through the [simplified edit](executable-processes.md#simplified-processes-steps). A template the owner can't publish that way (a critical process, an improvement under way, a step outside the unit line, no right to update processes in the unit) is reported with the reasons and left as it is. The process runs for the template's kind, and is its default when the template was (unless another process already is).
- **The template** links to the process and becomes read-only: its page says "Migrated to process X: edit it there.", and editing or duplicating it is refused. Running flows keep their steps. It can still lose its "default" mark when another template of its kind is saved as the default.
- **Who loses editing.** The output names those who edit templates (`settings.flows.manage`) but cannot update processes in the unit. Nothing is granted: give them a role there if they should keep editing.
- **Switching.** New flows of a kind start on the process once `FLOW_ENGINE` has `"<kind>": "bpms"` ([configuration](../reference/configuration.md)); flows already running finish on their templates.
- **Reverting.** `--revert --apply` (a dry run without `--apply`) makes the migrated templates editable again and names the kinds to set back to `legacy` in `FLOW_ENGINE`. The processes stay, and process runs already started finish on the process engine; applying again publishes the templates in the same processes.

**Settings → Configurable flows** lists each kind of record with the engine its new flows start on and its default process, then the templates, the migrated ones marked "Migrated to" with a link to their process. A new template is offered only for kinds still on `legacy`. The institutional calendar stays here.

## Registering a new flow type

A module adds a flow by registering an object that implements `work.flow_types.FlowType`. The engine, settings, tasks, projection and alerts need no change. See `governance/flow_types.py` for the two built-in types.

```python
from work.flow_types import register_flow_type

class ChangeRequestFlow:
    code = "change-request"                  # stable; stored on templates and runs
    label = gettext_lazy("Change request")
    operate_capability = CapabilityCode.CHANGES_MANAGE  # who starts or cancels, by unit

    @property
    def model(self): ...                     # the subject model
    def target_date(self, subject): ...      # default target, or None
    def unit_id(self, subject): ...          # scope for permissions and default step unit
    def url(self, subject): ...              # the subject page
    def visible_subjects(self, user): ...    # subjects the user reads; runs, starts and steps follow them
    def can_view(self, *, user, subject): ...
    def is_open(self, subject): ...          # False: the running flow is cancelled
    def on_start(self, run, *, actor): ...   # optional side effect
    def recipients(self, subject): ...       # users notified besides the run owner
    def pending_start(self, until): ...      # subjects due by `until` with no run, or None

register_flow_type(ChangeRequestFlow())      # in the app's ready()
```

To show the panel on the subject page, add `{% load flows %}{% flow_panel "change-request" subject %}`. Cancel the flow in the service that closes the subject: `work.flows.cancel_for_subject(code, subject.pk, actor=..., reason=...)`. The daily job also reconciles through `is_open`.

Sources: [engine](../../work/flows.py), [models](../../work/flow_models.py), [registry](../../work/flow_types.py), [built-in types](../../governance/flow_types.py).
