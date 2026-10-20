# Flows of records

A flow is the sequence of dated steps a record goes through, such as a procurement or a contract renewal. It runs as an organizational process: the kind of record's **default process**, a list of steps edited on the process page ([processes run for a record](executable-processes.md#processes-run-for-a-record)). Starting a flow creates every step as an ordinary task, and the flow is then reprojected from the real progress of those tasks. Flows are execution tracking: they do not change the state of the record they run for.

```mermaid
flowchart LR
  D[Default process of the kind<br/>steps, durations, predecessors] -->|start from the record| I[Process instance<br/>for the record]
  I --> K[One task per step]
  K -->|closed / started| P[Reprojection]
  P --> S{Projected end vs target}
  S --> ON[On track]
  S --> AR[At risk: slack below margin]
  S --> L[Late: after target]
```

## Built-in processes

The platform ships the process of each kind it registers. Once a root unit (a unit without an upper unit) has an active head, it creates, for each kind that has no process yet:

| Kind | Process | Steps (working days) |
|---|---|---|
| Procurement (`procurement`) | **Procurement** | Define the need (5) → Specify the solution (10) → Research the market (10) → Select the supplier (15) → Sign the contract (5) |
| Contract renewal (`contract-renewal`) | **Contract renewal** | Assess contract performance (5) → Confirm the supplier's interest (5) and Check prices (10), side by side → Legal review (5) → Sign the addendum (3) |

Each process sits in that root unit, is owned by its head, has a safety margin of 5 working days and is already in force, as the kind's default. Its steps are pool tasks for whoever operates the kind's flows in the record's unit (`contracts.records.update` or `governance.planning.update`). The names are stored in the organization's language. The platform publishes this first version itself, as a simplified edit approved and adopted in the owner's name, entered in the change register as an implemented standard change, like any owner adoption; the audit trail records no person.

- **When.** On `migrate` (an installation whose root unit already has a head) and whenever a root unit's head position gets an occupant, after that change commits. A kind that already has a process (any lifecycle) gets none, so an institution's own process is never replaced.
- **Kept.** A built-in process always runs for its kind (its **Runs for** can't change) and is never retired (it can be suspended); it can't be deleted.
- **Several root units.** A kind has one default process, so the built-in processes go to the first root unit, by code, with an active head; records under another root unit can't start them.
- **Adapting them.** The steps are generic: the owner adapts them to the institution's rules in the [steps editor](executable-processes.md#simplified-processes-steps) and publishes them as any owner does (a simplified edit needs the owner to update processes in the unit). Whoever manages record flows (`settings.flows.manage`) can make another process the kind's default.

Until a root unit has a head, the record's flow panel says "<kind> flows start once <unit> has a head: the platform then creates their process.", with a link to the unit's positions for whoever manages units. With the processes module turned off, flows of records don't start, and the panel says so.

The institutional calendar (holidays and exceptional working days used by every flow) is under **Settings → Institutional calendar**; Monday to Friday are the default working days. Project calendars are separate.

## Operation

The record page shows the flow panel. For contracts this is the renewal flow; for procurements it is the procurement flow. **Start flow** requires the kind's operate capability (`contracts.records.manage` or `governance.planning.manage`) in the record's unit. The target date defaults to the record's date: the contract's current end date, or for a procurement, the end date of the contract it replaces. A renewal flow prepares a renewal already decided: it starts only after the contract records the "Renew" decision (which rests on an approved performance evaluation), inside the renewal window. Before the decision the flow panel only shows the latest start date and says to record the decision first; a decision not to renew, with or without a new procurement, offers no renewal flow.

When a flow starts, every step becomes a task dated by the plan, opening at the record; for a contract renewal, the contract's renewal start date is set, which moves its renewal state to "Renewing" (the lifecycle status stays "Active"). Only one flow runs per record at a time.

Whoever takes each step finishes it from its task page, with the usual permission and checklist checks; completing the last step completes the flow. After finishing a step, the task page links the steps that became ready. The person who started the flow can open and reassign its steps, so a step taken by someone who can no longer act does not stall it.

A completed renewal flow does not end the renewal: the contract stays "Renewing", with the next action "Add an addendum that extends the term", until an addendum extends the term (which starts the next cycle). Starting another renewal flow for the same contract term is refused.

**Projection** follows the [planned steps](executable-processes.md#planned-steps-and-projection) of the process: a closed task keeps its actual dates, a started one ends no earlier than today, and a step not started begins on the working day after its latest predecessor ends, never before today. The flow is **late** when the projected end is after the target date, and **at risk** when the slack before the target is below the safety margin; the starter and the record's responsible people are notified when the status gets worse.

**Latest start.** For kinds that report records needing a flow (contract renewal), the latest start is the target date minus the default process's longest path of steps minus its safety margin, in working days. Responsible people are alerted 30, 7 and 0 days before the latest start, and again after it has passed. Overdue starts are listed under **Tasks → Flows**, which also lists the flows visible to the user. A flow, its start and its cancellation follow the record: whoever cannot read the record (a procurement of a restricted demand, for instance) does not see the flow, and a step's task stays visible to its assignee or pool and to the record's readers.

A flow is cancelled, together with its open tasks, in these cases:

- the operator cancels it from the record and gives a reason;
- the procurement is cancelled or the contract is closed;
- the daily job finds that the record no longer accepts a flow.

## Registering a new kind of record

A module adds a kind by registering an object that implements `work.flow_types.FlowType`; its processes then offer it under **Runs for**. See `governance/flow_types.py` for the two registered kinds; a built-in process for a new kind is a `STEPS` entry in `governance/services/builtin_processes.py`.

```python
from work.flow_types import register_flow_type

class ChangeRequestFlow:
    code = "change-request"                  # stable; stored on processes and their instances
    label = gettext_lazy("Change request")
    operate_capability = CapabilityCode.CHANGES_MANAGE  # who starts or cancels, by unit
    unit_field = "unit_id"                  # ORM path to the record's unit for the overview

    @property
    def model(self): ...                     # the subject model
    def target_date(self, subject): ...      # default target, or None
    def unit_id(self, subject): ...          # scope for permissions and the steps' default unit
    def url(self, subject): ...              # the subject page
    def visible_subjects(self, user): ...    # subjects the user reads; flows, starts and steps follow them
    def can_view(self, *, user, subject): ...
    def is_open(self, subject): ...          # False: the running flow is cancelled
    def on_start(self, run, *, actor): ...   # optional side effect
    def recipients(self, subject): ...       # users notified besides the starter
    def pending_start(self, until): ...      # subjects due by `until` with no flow, or None

register_flow_type(ChangeRequestFlow())      # in the app's ready()
```

To show the panel on the subject page, add `{% load flows %}{% flow_panel "change-request" subject %}`. Cancel the flow in the service that closes the subject: `work.flows.cancel_for_subject(code, subject.pk, actor=..., reason=...)`. The daily job also reconciles through `is_open`.

Sources: [flows](../../work/flows.py), [registry](../../work/flow_types.py), [registered kinds](../../governance/flow_types.py), [built-in processes](../../governance/services/builtin_processes.py), [process engine](../../governance/services/bpms_engine.py).
