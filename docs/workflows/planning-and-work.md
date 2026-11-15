# Planning and work workflows

[Workflow index](README.md) · [Documentation index](../README.md)

## 13. IT strategic and tactical planning

Planning uses a common versioned foundation, strategic alignment, consolidated or separate plans, three formal gates, snapshot publication, and periodic monitoring. Actors are planning managers, authorized unit contributors, governing-body recorders, monitoring owners, editors, and publishers.

Return, rejection, merging, and manual ranking changes require audited justification. Decision recorders must hold governance.planning.approve, belong to the selected body, and differ from the submitter. Minutes PDF and URL are mutually exclusive alternatives.

Preparation records the IT mission and vision (required for submission), value chain, principles, stakeholders (category, influence, interest, expectations, engagement), and strategic alignment references (`PlanningStrategicReference`, including `EFGD`, `ENGD`, `PPA`, `PTD`, and `PDA`). Diagnosis records governance maturity per dimension (0–5; linked compliance programs fill empty levels from the SCF control average), a technology capability inventory linked to catalog items, value streams and critical corporate risks, the SWOT analysis and the needs inventory. These items join the gate hashes only when filled, so deliberations recorded before them stay valid, and annual revision clones them. Templates may bound the IT strategic plan horizon with minimum and maximum months.

ICT objectives derive from selected institutional objective revisions and describe each contribution; their detail page surfaces key results, institutional alignments, linked tactical objectives, and next actions. The IT strategic plan gives each ICT objective its key results, strategic goals, and macro actions (with their budget). The IT tactical plan of each unit may break an ICT objective of the linked strategic revision into tactical objectives (KPIs/KRIs, tactical goals, programs) and operational objectives (KPIs, goals). An action selects exactly one principal objective at any of these levels, with an optional matching goal, and can be executed through projects, standalone activities or routines. Tactical navigation preserves `?plan=` in cycle URLs and child breadcrumbs. A consolidated plan supports all levels. Submission requires aligned actions; intermediate objectives are optional, and uncovered objectives produce warnings. Goals use indicators of their own objective. Actions link to accepted needs with a shared institutional objective; personnel actions may meet accepted ICT staff needs (the personnel plan). Demands, the continuing inventory under Demands and value (indexed in global search), are triaged outside cycles; adopting one into an open campaign creates an ICT need that links back to it, and the demand lists the cycle needs it became. Demands routed to an existing initiative (`EXISTING`) can also review realized operational benefits through approved indicator commitments of linked projects. The Strategy section shows this tree with add links for each level; monitoring shows the progress of tactical and operational objectives computed from their KPIs, read-only. Once collection closes, "Score all needs" opens a needs × criteria grid (criterion descriptions and weights in the header; rows left blank are skipped and rows with errors keep what was typed), a cycle without criteria can start from the GUT matrix (Gravity, Urgency, Tendency), and consolidation lists every need still missing scores. Changing scores, criteria or a manual rank after consolidation sends the inventory back to consolidation before it can be submitted. An accepted need covered by an action or a personnel action is included in the plan without a separate decision; only uncovered needs must be included or postponed with a justification, and the actions tab lists them by rank and score with a bulk "postpone below rank N" (the cut-off line). While the needs campaign is open, the cycle manager can extend its end date with a justification (audited); contributors (coordinators and collaborators) are notified when it opens, when it is extended and three days before it closes, and draft needs appear in My work due on the closing date. A cycle coordinator for the unit can submit a need on behalf of its requester. The actions tab also downloads the prioritized needs inventory (with aligned institutional objectives and postponement reasons), the goals and actions plan (one row per need met by an action, with its estimated cost), the personnel plan, the budget plan (with each item's economic class) and the risk plan (trigger, treatment and contingency) as XLSX (audited, limited to what the user may see), and contributors can import draft needs from a CSV while the campaign collects; any invalid line rejects the whole file. Approval freezes institutional document → institutional objective → ICT objective → tactical objective → operational objective → goal/action → need. Formal plan performance is monitored at ICT objective level. Continuity plans (`ContinuityPlan`) and compliance baselines can both request planning coverage (`PlanningCoverageRequest`) settled by management commitments on tactical/consolidated revisions, and urgent start authorizations require structural action prerequisites and `regularize_by >= max(today, planned_start)`. An indicator committed to a plan must be measured at the plan's monitoring cadence or a multiple of it (an annual index such as iGovTI fits a quarterly plan); closing a monitoring period requires a measurement only for the indicators due in that period, every Nth period from the plan start and always in the last one. A measurement recorded in such a period covers the indicator's whole span (for example the four quarters of an annual index), and the monitoring page marks the indicators not due in the period.

New institutional revisions preserve approved plans but flag updates and block new submissions based on superseded sources. Annual revision remaps stable objective identities to current sources. Public PDFs contain only PUBLIC items and visible omission markers.

In separate-plan cycles each managerial unit has its own IT tactical plan; revisions of plans of the same unit cannot overlap in validity (superseded and discarded revisions excepted), while different units may share a period. Cycles with selected units start with one tactical plan per covered unit; organization-wide cycles add them per unit from the cycle panel ("New IT tactical plan"). Consolidated cycles keep a single plan without a unit.

Tactical plan content is classified with managed selection lists:
- Actions have an initiative type, such as infrastructure and cloud, security and compliance, identity and access, or integration and automation. The Actions tab groups cost and person-days by type.
- Budget items and acquisition items take a structured expense nature (C.G.MM.EE[.SS]). The economic class (CAPEX, OPEX, or finer classes an administrator adds) is derived from the longest matching prefix and is never stored.
- Staff actions take a kind (training, hiring or replacement, reallocation), a training track, a unit and the diagnosed capability they address.

The Resources tab shows:
- sustaining operations versus project share per team envelope;
- training by track, with the people reached in the latest approved period;
- planned budget by economic class;
- acquisition estimates grouped by any level of the imported goods and services catalog, compared with the planned budget of each action;
- the contract renewal schedule: scoped contracts ending within the plan term (a unit's tactical plan lists the contracts of its unit), flagged when no plan action, need, or proposed need covers them ("Register renewal demand" is also on the contract page); the approved document keeps the coverage the tab showed and names each contract by number and year;
- budget execution from approved periods.

The renewal schedule joins the snapshot but stays out of the content hash, because contract terms keep changing.

A demand cannot be withdrawn while a procurement it leads or joins is still open (not contracted or cancelled). Procurements stamp the date they enter preparation, supplier selection, contracting, or cancellation. These dates give the procurement cycle time. Awarding a lot offers only open contracts of the procurement's need units that the user may update, and its award date can be neither in the future nor before supplier selection started. The contracts area of those units may award without planning access: the contracts page lists the lots awaiting award; when the contract does not exist yet, "Create the contract from this lot" prefills it (unit, year, object, record link) and returns to the award with it selected. Lots of a restricted demand stay with the people who see that demand, on the contracts page, in the award and through the API alike.

Monitoring periods also collect staff action updates, including people reached. These updates are optional and join the period report only when present. Each period shows:
- budget execution, adding approved periods to the current report. Commitments and recognized obligations charged to each budget item, by contracts and by expenses without a contract (see [Budget and finance](budget-and-finance.md)), are added automatically, cumulative to the period end and frozen when the report is submitted; later entries reach the next report. Periods no longer take manual budget reports; those recorded earlier remain in the totals, including those of the revisions a plan revision revises, alike on the Resources tab, the period page, the year-to-date budget execution indicator and the dashboard. Executed amounts are recognized obligations;
- current service agreements of the services linked to plan actions, flagging those below target.

Each period requires an update for every objective, indicator, and action, except actions whose latest approved update closed them (completed or cancelled) and actions planned to start after the period; the submission error names what is missing. "Carry over unchanged actions" records a "no change" update, repeating the last approved status and progress, for each pending action the user may update. An action update is prefilled with duration-weighted project progress only when the action is executed exclusively by projects. The monitoring page totals the person-days logged on an action's linked projects against the action's estimated person-days; a project serving several actions counts in each, so the total is evidence, not the action's own effort. Beside it, each action shows its budget items with the amounts contracts committed and recognized up to the period end, and each budget item what the ledger charged it; once the report is submitted, both show the amounts it froze, the same for every reader; effort is not converted into money. Each report is due a number of days after its period ends, set per cycle (15 by default). The period that ends with the plan is its results report: submitting it requires the lessons learned, which join the report snapshot. The management dashboard shows plan execution from each current plan's latest approved period: actions by status, actions past their planned end, average objective progress, and the year's budget executed against planned.

An indicator may declare a suggested calculation: average procurement cycle days, year-to-date budget execution, or duration-weighted availability of the plan services. Its plan measurement form is then pre-filled with the value for the exact period, and the owner confirms or adjusts it.

Annual revision clones foundation and structured content. Preparation changes invalidate all gates; diagnosis changes invalidate inventory and drafts; strategic plan changes invalidate the strategic and tactical plans; tactical-only changes require its final gate alone. Execution updates never create document revisions. Historical plans retain metadata, decisions, and safe PDFs and can be published or used as predecessors, without retroactive structure or monitoring.

A plan has at most one open revision (draft, returned, in committee appraisal or awaiting final approval). Opening one copies the whole plan, including each action's project links with the execution scope already confirmed (linked projects keep starting while it is open), so the form warns that no other revision can start until it is approved or discarded and that urgent starts authorized on it must be regularized by their dates. A planning manager allowed to delete in the cycle can discard a draft or returned revision ("Discard draft" in Review and submit); one in deliberation must be withdrawn first. The discarded revision stays in history and can no longer be edited, submitted or approved: its urgent authorizations stop authorizing work, pending requests expire and their tasks close, risk and baseline coverage no longer list it, project starts ignore its links, process monitoring records the execution as cancelled, and a new revision can be opened.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartP(("Create consolidated<br/>or separate-plan cycle"))
  TaskPrep["Select current institutional plans<br/>and objectives; prepare<br/>the work plan"]:::user
  Gate1{"Gate 1"}
  TaskNeeds["Collect needs, link objectives,<br/>triage, and score 0–5"]:::user
  TaskRank["Consolidate inventory<br/>with weights totaling 100%"]:::svc
  Gate2{"Gate 2"}
  TaskPlan["Derive ICT objectives,<br/>goals, actions, and resources"]:::user
  GateSeparate{"Separate plans?"}
  TaskStrategic["Approve IT strategic plan"]:::user
  TaskTactical["Define tactical and operational<br/>objectives, goals, and actions;<br/>approve IT tactical plan"]:::user
  TaskCon["Approve consolidated<br/>draft"]:::user
  TaskFreeze["Freeze snapshots and<br/>SHA-256; replace previous revision"]:::svc
  JobPDF[["Generate internal<br/>and public PDFs"]]:::job
  EndP(("Plan approved"))
  StoreP[("iGovManager<br/>immutable lineage and decisions")]:::store

  StartP --> TaskPrep --> Gate1
  Gate1 -->|"Return"| TaskPrep
  Gate1 -->|"Approve"| TaskNeeds --> TaskRank --> Gate2
  Gate2 -->|"Return"| TaskNeeds
  Gate2 -->|"Approve"| TaskPlan --> GateSeparate
  GateSeparate -->|"Yes"| TaskStrategic --> TaskTactical --> TaskFreeze
  GateSeparate -->|"No"| TaskCon --> TaskFreeze
  TaskFreeze --> JobPDF --> EndP
  TaskFreeze --- StoreP
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartPub(("Public PDF ready")) --> Edit["Editor prepares and submits<br/>without changing the plan"]:::user
  Edit --> Pub["Different publisher approves"]:::user --> Portal(("Portal /planning/"))

  Timer{{"Monthly to annual period"}}:::timer --> Update["Owners update<br/>actions, goals, budget, and risks"]:::user
  Update --> Close["Coordination closes<br/>period snapshot"]:::user
  Close --> Review{"Committee decides"}
  Review -->|"Return"| Update
  Review -->|"Approve"| Official["Official dashboard uses<br/>latest approved report"]:::svc
```


## 14. Projects and tasks

Project managers, executors, eligible pool users, and source modules organize work. Task states are TODO, IN_PROGRESS, WAITING, BLOCKED, DONE, and CANCELLED; transitions depend on source, current state, and permissions.

The portfolio dashboard shows, per project, program or portfolio, the forecast finish against the planned end (latest open task due date) and, for projects the user sees in detail, estimated against actual cost; executive reports store these figures when published and are flagged as outdated after 30 days. The first activation of a project records a schedule baseline automatically. Once a project is active (or paused), its planned dates, charter scope and cost estimates are its baseline: they change only through a change request, which any project member can raise and someone other than the requester decides (another project manager or a portfolio approver of the unit, who are notified). Only the people who may decide a request see its approve and reject buttons (a decider who cannot see an affected schedule gets an explanation instead of an error page), and schedule simulations cannot move an active project's own dates. A project is seen in detail by its creator, manager, members and the owners of its products and services, who also add its tasks. While programs are enabled, the manager of a program that groups the project reads it and its tasks, but adds tasks only as a member. Project tasks respect dates, membership, and execution unit. Projects cannot close with open tasks; the error names them. Cancelling a project can also cancel its open manual tasks with the same reason, but tasks managed by a source module must be closed there first. Completed or cancelled projects are read-only: closing rejects pending change requests, closes empty packages and cancels planned sprints; only reopening a completed project re-enables edits. Sprints of one project cannot overlap, and programs or portfolios cannot complete while grouped work is still open. Assigning a task records a reason, and the new owner must be able to read tasks in the task unit. Tasks can carry an estimated effort in hours, and people who may execute or manage the task log their own time on the task page; plan monitoring shows the person-days logged on each linked project next to the action's estimate. The task list can claim, assign, complete, or cancel up to 100 selected tasks at once; each row goes through the same rules as the task page, and rows that are refused are listed with the reason while the others are saved. WAITING and BLOCKED require a reason by default. Comments, checklists, followers, attachments, and history support execution: whoever may execute a task (its assignee, or the project manager) checks off its checklist items, marks them not applicable and comments on it, even without permission to edit tasks, while adding, editing, moving or removing items stays with task editors; formal decisions remain in the source domain. Derived assignments update only adapter-authorized fields, and source resolution determines task closure.

Project progress counts finished leaf tasks. Once any task has a positive estimate, tasks weigh their estimated hours and unestimated or zero-hour ones weigh the average estimate, so the project page, workspace, delivery rows, list, API and portfolio dashboard show effort done rather than tasks done. A process step of the project (a task of a process instance started in it) is planned like a project task while not started: only its project manager moves its start and due date, never its deadline, and it may wait to start for a project task; see [processes in projects](executable-processes.md#processes-in-projects). The Gantt marks open tasks with no float as critical path: a backward pass from the latest planned finish over the project's own dependencies and calendar. The highlight is off while a unit scope hides part of the schedule.

PlanningActionProjectLink connects planning actions and projects without altering approved snapshots. Sources: [services](../../work/services.py), [reconciliation](../../work/reconciliation.py), [planning links](../../work/planning.py). Related stories are HU-06 and HU-07 in [user stories](../architecture/user-stories.md).

```mermaid
flowchart TB
    Start[Work demand] --> Origin{Source}
    Origin -->|Manual| Create[Create personal or project task]
    Origin -->|Module or operation| Reconcile[Reconcile by source key]
    Create --> Target{Assignment}
    Reconcile --> Target
    Target -->|Person| Assigned[Assigned owner]
    Target -->|Role or capability| Pool[Task pool for eligible users]
    Pool --> Claim[Claim task with scope validation]
    Claim --> Assigned
    Assigned --> Execute[Execute and record collaboration]
    Execute --> Managed{Managed by source?}
    Managed -->|No| Close[Complete or cancel according to rules]
    Managed -->|Yes| Source[Resolve in source module]
    Source --> Sync[Reconciliation updates task]
    Close --> History[Preserve events and history]
    Sync --> History
```

## Execution authorization and management review

A new project task execution checks project activation and planning coverage through `require_project`. A linked planning action must be within its execution dates and covered by an approved/current plan or a valid explicit urgent authorization matching the action definition. `legacy_unplanned` is an explicit exception for historical projects; it is not the normal onboarding path. These planning gates (projects, risks, continuity exercises, indicators and compliance baselines) apply only while the Planning module is enabled; installations that do not use Planning start execution without them. The project settings page lists the pending portfolio and planning conditions before the start button is enabled. Personal tasks and already-started execution have separate conditions in the task service.

Planning management commitments connect actions to assurance baselines and continuity plans. Management reviews record period evidence and improvements without modifying approved planning snapshots. Improvements and later proposals preserve links back to the review and originating revision. Services enforce role/scope, decision segregation, and record-state rules; generic task completion cannot substitute for a formal decision.

Sources: [planning execution](../../governance/services/pdca.py), [task transitions](../../work/services.py), [PDCA coverage](../../tests/integration/test_pdca_authorization.py), [PDCA monitoring coverage](../../tests/integration/test_pdca_monitoring.py).

## Flexible execution and routines

See [Flexible planning execution and recurring work](flexible-execution.md) for direct alignment at any objective level, standalone activities, routines, authorization and recovery.

## Flows of records

See [Flows of records](record-flows.md) for the processes run for a record (such as a procurement or a contract renewal) that create dated tasks, project the end of the flow and alert on late starts.

## Processes in projects

The project manager starts, from the project's **Processes** tab, an organizational process whose owner made its version in force available for projects, when the project unit is in the process unit line: a reference that tells runs apart (`Product X`), the delivery its tasks go under and who holds each responsibility (a team member or a pool). Its steps become project tasks, marked **Process step** in the list, Kanban and Gantt, seen by the whole team; only the step's assignee finishes one, once the process waits for it, its decision and required fields are filled and, if asked, its evidence attached, and a refused board move shows why. A step reached again, such as a return for adjustments, is a new task named `Prepare product · Product X (2nd time)`. Several runs of the same process share a project; a running one blocks completing it, and cancelling the project with its open tasks ends them. See [Processes in projects](executable-processes.md#processes-in-projects).


## Revision-owned solutions and measurable outcomes

The planning chain is strategy → prioritized needs → solutions and goals → actions and resources → approval → execution → result evaluation. See [solution decisions](planning-solutions.md) for analysis depth, shared coverage, migration and API rules.
