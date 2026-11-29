# Governance workflows

[Workflow index](README.md) · [Documentation index](../README.md)

## 1. Catalogs and topology

Canonical nodes are maintained by signals; a closed contract's node is inactive, and a blocked supplier's node stays active (only an inactive supplier's is not). Typed relationships must remain acyclic. Graph, matrix, and impact queries use the same topology. Actors are service architects, contract managers, iGovManager, and authenticated readers.

Relationship types include depends on, composed of, supported by, hosted on, and supplied by. GLPI configuration items also become nodes; process/service relationships can originate in process editing. Edges require visible nodes and write authority over both endpoints, including cross-unit relationships.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartA(("Map process<br/>or service"))
  TaskSvc["Create or update<br/>process or service"]:::user
  StartB(("Map contract<br/>or supplier"))
  TaskCtr["Create or update<br/>contract or supplier"]:::user
  TaskNode["Create or update<br/>the canonical node"]:::svc
  TaskRel["Define a typed relationship<br/>between visible nodes"]:::user
  TaskVal["Validate types,<br/>self-relations, and<br/>absence of cycles"]:::svc
  GwRel{"Valid relationship?"}
  TaskOk["Save edge and<br/>update transitive<br/>closure"]:::svc
  TaskNo["Report inconsistency<br/>and retain editing"]:::svc
  EndRel(("Graph updated"))
  StoreC[("iGovManager<br/>nodes, edges, and<br/>transitive closure")]:::store

  StartA --> TaskSvc --> TaskNode
  StartB --> TaskCtr --> TaskNode
  TaskNode --> TaskRel --> TaskVal --> GwRel
  GwRel -->|"Yes"| TaskOk --> EndRel
  TaskOk --- StoreC
  GwRel -->|"No"| TaskNo -->|"Correct"| TaskRel
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartQ(("Scoped query"))
  TaskQ["View graph, matrix,<br/>or impact radius"]:::user
  EndQ(("Impact visible<br/>within the unit"))
  StartQ --> TaskQ --> EndQ
```


### Lifecycle of catalogue items

Services, products, applications, and configuration items change stage only through the lifecycle action on their detail page or the `lifecycle` API action; edit forms and updates no longer write the stage. Allowed moves are planned → active or retired; active → suspended, retiring, or retired; suspended → active or retiring; retiring → active or retired; retired → planned. Moving to suspended, retiring, or retired, and reopening a retired item, require a reason; every change is audited. Retirement is refused while non-terminal projects, active topology dependents, or (for services) in-force agreements, enabled operational rules, open improvements, or a live publication still rely on the item. Only active services can be published. Retired items disappear from link pickers, while links a record already holds stay editable. A unit change is refused while indicators, continuity plans, service-management records, or approved change policies bound to the current unit point at the item.

### Products scope (v1)

Products are an internal catalogue: owner, unit, criticality, lifecycle, purpose, expected results, the services that depend on them, their technical composition, linked projects, indicators, continuity plans, and risks. Products are not published on the public portal, carry no service agreements, and are not synchronized with GLPI; those remain service features.

### Service capacity

A capacity metric records what a service (optionally one topology component) can sustain: technical or human resource, unit of measure, installed capacity, warning and critical thresholds (80% and 95% by default), and a forecast horizon (90 days). Capacity measurements arrive through `POST /api/v1/management/service-management/capacity-observations/` or the management form. Each measurement is immutable and keeps the capacity in force when it was taken. A replay with the same source and event identifier returns the stored measurement; different content is refused. A measurement at or above the warning threshold, or a straight-line trend (at least three measurements within the horizon) that reaches it within the horizon, opens one continual improvement for the metric. A critical measurement raises that improvement to high priority. Until the improvement is verified, further measurements do not open another. From the improvement, "Propose planning need" feeds the planning demand inventory.

## 2. Guiding document lifecycle

Institutional plans, policies, and other guiding sources share versioning, segregated review, integrity, alerts, and revocation. Institutional plans maintain institutional objectives; normative documents map SCF controls. Actors are document managers and designated reviewers.

The reviewer must differ from the author/creator; only the designated reviewer decides. Authorized administrators may reassign review. RETURNED reopens editing. Official links are hashed without downloading content; PDFs are limited to 20 MiB and must contain no active content. Institutional plans require complete validity, an approving body, and at least one objective, and cannot use SCF catalogs/controls.

New institutional revisions preserve objective identities, replace only the current version, and flag ICT cycles needing realignment. Revocation withdraws any related public snapshot.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartN(("New guiding<br/>document"))
  TaskInst["Create document and<br/>draft revision"]:::user
  TaskFonte["Validate safe PDF<br/>or record link and hash"]:::svc
  GwTipo{"Institutional<br/>plan?"}
  TaskOEI["Maintain institutional<br/>strategic objectives"]:::user
  TaskMap["Map controls<br/>from the SCF catalog"]:::user
  TaskSub["Submit, freeze, and<br/>assign a different reviewer"]:::user
  TaskRev["Inspect revision<br/>in REVIEW"]:::user
  GwN{"Decision"}
  TaskDev["Return with reason"]:::user
  TaskApr["Approve revision"]:::user
  TaskAtv["Validate hash and content,<br/>mark APPROVED, and<br/>replace previous revision"]:::svc
  EndN(("Revision APPROVED"))
  StoreN[("iGovManager<br/>source, content_hash,<br/>objectives or SCF mapping")]:::store

  StartN --> TaskInst --> TaskFonte --> GwTipo
  GwTipo -->|"Yes"| TaskOEI --> TaskSub
  GwTipo -->|"No"| TaskMap --> TaskSub
  TaskSub --> TaskRev --> GwN
  TaskFonte --- StoreN
  GwN -->|"Return"| TaskDev -->|"RETURNED"| GwTipo
  GwN -->|"Approve"| TaskApr --> TaskAtv --> EndN
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  TimerN{{"Review or validity<br/>within 30 days"}}:::timer
  TaskAlert["Deduplicated notification<br/>and email"]:::svc
  EndAlert(("Owner and reviewers<br/>notified"))
  TimerN --> TaskAlert --> EndAlert

  StartRevog(("Revocation decision"))
  TaskRevog["Revoke current<br/>APPROVED revision"]:::user
  TaskRet["Withdraw snapshot<br/>if published"]:::svc
  EndRevog(("REVOKED"))
  StartRevog --> TaskRevog --> TaskRet --> EndRevog
```


## 3. ICT objectives, risks, and governance decisions

Objectives and decisions organize planning. Risks retain institutional policy, immutable assessment/acceptance history, compliance-control links, and planning-action links. Governance managers maintain these records; authorized users read them.

ICT objectives do not require evidence. ACHIEVED requires 100% progress, but 100% does not automatically change status. Formal monitoring updates stable objective identities; risks and decisions are optional.

Tactical and operational objective progress is computed the same way from their KPIs and shown read-only in the period. Objective progress is calculated from the plan key results (average progress from the baseline to the target, using the period's measurement or the latest approved one; unmeasured KRs count as zero) and attested by the reporter. The monitoring form is prefilled with the calculated value, which is stored on the update. A reported value more than 5 points away from it requires a deviation reason. Plan submission requires a reference value on every KR, and an action may pursue only key results of its goal (none selected means all of them).

Risks have no direct foreign key to ICT objectives; links pass through planning actions. A risk may link directly to the objectives of the organizational plan it affects (`InstitutionalObjective`), and the guiding document page lists the risks of each objective.

The risk policy defines the risk criteria (ISO 31000 6.3.4, ISO 31010 B.10): a 5×5 matrix assigning a level to each probability × impact cell, which may not fall as probability or impact rises, and named, described probability and impact scales. Appetite, capacity and escalation are levels, with appetite ≤ capacity ≤ escalation. Tolerance by risk category may be set for the whole organization or for a unit; a unit entry also covers the units below it, and without an entry the capacity applies. The policy also suggests the risk reassessment interval. Policies migrated from score thresholds were converted conservatively and should be reviewed in a new version.

Acceptance requires future validity and review before expiration, a residual level within the capacity and the category tolerance, and below the escalation level. Otherwise treatment or formal institutional policy revision is required. Above appetite, the acceptance waits for another risk manager. The policy in effect still applies when the manager approves. Each assessment snapshot records the levels, appetite status and tolerance applied.

Registration optionally records the risk context, causes classified as external or internal with a factor type (reference values), and consequences. Organizational risk management (central managers) sets a priority weight of 1, 3, 5, 7 or 9 with its rationale; priority is the inherent severity × weight and orders the risk list. The weight is copied into each assessment snapshot but does not require the owner's reassessment.

Treatment actions may record the cause or consequence addressed, why, how, where, the deliverable and planned and actual costs. Contingency plans record trigger, actions, owner, reserved and used resources and an optional continuity plan in the risk unit; activation and closure are audited, and activation notifies the owner. Every quarter, organizational risk management reviews open actions (delivered with evidence, not delivered, in progress, needs complement). A review is immutable and may renegotiate a standalone task's deadline; finding actions follow the finding's deadline extension. The daily review reminds organizational risk managers once per quarter of actions without a review. A validated risk report may record its homologation by referencing a received return that carries the deliberation document; the homologation is immutable. Material planning risks must link to the central register; non-material omissions require justification. Monitoring may link risks that become material after plan approval.

On the treatment page, risk managers can open saved review evidence. Removing a reviewed shared action preserves its review history and excludes the action from current treatment. Validated report readers see the homologation status. The authority, reference and date follow the same permission as other correspondence details.

Decisions reference a governing body and require governance management authority; ICT objective linkage is optional. IMPLEMENTED closes UI editing. Daily scheduling alerts risk owners about reviews/invalid acceptance and escalates risks at or above the escalation level. Objective and decision pending items are calculated on read.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartO(("Planning<br/>cycle"))
  TaskO1["Record ICT objective,<br/>outcome, deadline,<br/>and owner"]:::user
  TaskO2["Update progress<br/>and status"]:::user
  GwO{"Mark achieved?"}
  TaskO3["Require 100% progress<br/>for ACHIEVED"]:::svc
  EndO1(("ACHIEVED"))
  TaskO4["Keep PLANNED, ACTIVE,<br/>AT_RISK, or CANCELLED"]:::user

  StartO --> TaskO1 --> TaskO2 --> GwO
  GwO -->|"Yes"| TaskO3 --> EndO1
  GwO -->|"No"| TaskO4 -->|"Reassess"| TaskO2
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartR(("Identify risk"))
  TaskR1["Record likelihood,<br/>impact, and scope"]:::user
  TaskR2["Response, residual plan,<br/>and next review<br/>in the same record"]:::user
  EndR(("OPEN / TREATING /<br/>MONITORING / CLOSED"))
  StartR --> TaskR1 --> TaskR2 --> EndR
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartD(("Record decision"))
  TaskD1["Decision, rationale,<br/>governing body, owner, and deadline"]:::user
  TaskD2["Monitor status and<br/>evidence URL"]:::user
  EndD(("IMPLEMENTED<br/>or CANCELLED"))
  StartD --> TaskD1 --> TaskD2 --> EndD
```

```mermaid
flowchart LR
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartP(("Open dashboard<br/>or pending items"))
  TaskP["Calculate overdue items,<br/>levels, and warnings"]:::svc
  EndP(("Consolidated view"))
  StartP --> TaskP --> EndP
```


## 4. Indicators and contract execution monitoring

Measurements and contract execution monitoring records use designated independent reviewers, return for correction, and immutable APPROVED records. Actors are measurement recorders, contract inspectors, and designated reviewers.

Target results are calculated as MET, WARNING, or MISSED. Indicators may target services, processes, contracts, ICT objectives, or institutional objectives. Only the designated reviewer decides.

The same indicator serves as a KPI (its standing target and warning level) and as the measure of key results (dated targets with a baseline). See KPI, Key result, Ambition, and Guardrail in the [glossary](../architecture/glossary.md).

A monitoring record covers a period (start and end dates) and has a type: periodic (for example monthly), one-off delivery, or on demand. Periodic records of the same contract cannot overlap. Approved monitoring records use APPROVED measurements from the same contract. Empty measurement lists are allowed; inconsistent deductions keep the review pending. A contract indicator can define deduction bands (a percentage of the review's gross value for the attention range and for a missed target); the review then computes each measurement's deduction, and a different amount typed on the measurement needs a justification on the review. The review can also set a total deduction decided (for example to waive or cap the computed ones), which also needs the justification. Bands are frozen when the review is submitted, so later indicator edits don't change what the reviewer approves. A measurement that meets its target cannot carry a deduction, even when it was edited from a missed value that had one, and measurements of one periodic indicator cannot cover overlapping periods. A rejected review shows neither the recognized-amount label nor its deduction. An approved review offers "Record settlement" until its accepted amount is recognized; the form prefills the amount still to recognize, the appropriation and fiscal year of the contract's latest commitment not reversed in full, and a blank reference (the settlement number). Opening or saving the form warns when the month already has a recognized obligation recorded without the monitoring, and saving warns when recognized obligations exceed commitments or payments exceed recognized obligations. A refused reversal states how much of the original entry can still be reversed.

Contract obligations (guarantees, clearance certificates, reports) record their frequency. Marking one Fulfilled requires the evidence link, and Waived requires a reason in the notes, which stay once set; a recurring obligation needs a deadline; when a monthly, quarterly, semiannual or annual obligation is fulfilled, the next occurrence is created as pending, due one period after the previous one on the day of the first occurrence (the month's last day when shorter, and always when the first occurrence falls on a month's last day), while it falls within the contract term; extending the term creates the occurrence a fulfilled obligation could not get before.

The monitoring record form initially offers eligible approved measurements for the current month. Changing the period reloads those choices; the explicit reload button also works without JavaScript and preserves the draft fields.

Financial reversals reference an original commitment, recognized obligation, or payment in the same contract and use a positive amount. Partial reversals are allowed up to the unreversed amount. A reversal cannot leave less committed than recognized, or less recognized than paid; unwind from the payment back to the commitment. A reversal cannot be dated before its original entry. Totals deduct reversals from their respective category; a commitment reversal also restores available balance. The ledger is append-only: no entry is deleted, editing an entry changes only its reference, case reference, description and notes, and any other correction is a reversal. A reversal cannot itself be reversed; a wrong one is undone by recording the original again as a new entry, with a new reference and the checks and limits of any new entry. Adjustments affect available balance only, and existing adjustments retain their historical effect after upgrading.

Commitments, recognized obligations, and payments charge a plan budget item: the annual budget of a plan action, for one fiscal year and category. A contract serves an action while the plan revision in force lists it on that action, and for good once the action, in any revision, funds a procurement with a lot awarded to it: a later revision that no longer lists a contract picked from the list releases it, while an award link carries to every later revision. While a tactical plan is out of force, its latest revision stays the reference until another is approved. When the contract serves an action with a budget in force for the entry's fiscal year, the entry must name one of those items; contracts that serve no plan action record entries without one. A commitment cannot take the net commitments of every contract on the item above its annual limit. When the contract was awarded a lot of a procurement that authorized the action, the commitments of every contract awarded by those procurements also cannot exceed what they projected on the item; allocations of the item's fiscal year still awaiting distribution among items leave the annual limit as the only one, and the contract's own procurements then reserve nothing against its commitments. Recognized obligations cannot exceed what the contract committed on the item, and payments cannot exceed what it recognized. Reversals follow the item of their original entry, and no recorded entry changes item. Adjustments never charge a plan budget. Commitments on earlier revisions of an item count against the item in force, and a plan revision cannot cut an item below, or drop an item with, what contracts already committed or procurements in supplier selection or contracted projected. The contract page lists the items it serves or has charged: the limit, what all contracts committed, the balance, and this contract's commitments, recognized obligations, and payments. While the Budget and finance module is on, entries also charge the budget appropriation of their item, or one chosen for the fiscal year; while it is off, a new contract entry charges the plan budget item only, the API ignores an appropriation sent with it, and a recognized obligation or payment recorded then charges no appropriation even when it executes a commitment charged to one earlier. Recognized obligations record their accrual month and, optionally, the approved execution monitoring they come from; see [Budget and finance](budget-and-finance.md). Contract entries are recorded, on the contract or through the ledger import, by holders of financial execution (commitments, recognized obligations and their reversals) or payments (payments and their reversals) in the contract unit.

Supplier evaluations are unique per supplier, unit, contract, and period; evaluations without a contract retain their separate supplier/unit grouping. The latest-approved summary uses these same groups. Current contract assignments require an active record whose start and end dates include today (open dates are allowed); expired or future assignments do not satisfy quality checks or receive renewal alerts. A user designated on the page or the API must be active and able to record contract inspection in the contract unit; the designation takes the user's name and tells the user. A person known only by name (such as an imported manager) stays a valid designation but receives no notifications; the contract page marks a designation without a user, or with a deactivated one, "Will not receive alerts". The renewal recipients are the current assignments in any role (manager, technical, administrative or alternate reviewer) whose user is active and can still read the contract: they receive the term alerts (suspended contracts included), the renewal flow's notices and start alerts, the renewal task, and the notice that the planning demand was registered. When no assignment reaches anyone (names only, deactivated accounts, access withdrawn), the contract managers of the unit, including those whose role is global (held without a unit), receive them instead; this also holds for a contract without an end date, which has only the renewal task.

Contracts are classified on independent axes. The lifecycle status (Active, Suspended, Closed) drives the list tabs. The renewal decision (Not decided, Renew, Will not renew – new procurement, Will not renew – no new procurement) is recorded separately. The term state (outside window, start, urgent, expired, no date) is derived from the current end date. The "Term and renewal" state combines the decision (or a started renewal flow) with the term, so a contract under renewal stays in the Active tab and is found with the "Term and renewal" filter. A renewal decision can be recorded only once the decision window opens (default 360 days before the end of the term) and must cite an approved performance evaluation of the contract whose period ended within the last 12 months (a decision loaded by the import is the exception: it was taken elsewhere and is recorded without the evaluation, though it still waits for the decision window and cannot renew an expired contract); without a decision the contract shows "Renewal decision due" and, from the deadline (default 180 days), "Renewal decision overdue". A contract whose term has ended cannot receive a Renew decision nor start a renewal flow; not renewing can still be recorded. After "Will not renew – new procurement" the next action asks planning for the new procurement demand (a contract manager without planning access requests it, which notifies the unit's planning managers as an action required and is recorded on the contract); once the demand is registered the request settles, the renewal recipients are told, and the contract follows the demand, its procurement and the term end. An expired contract that is not closed shows "Expired" and requires action whatever its decision, until it is closed. Extending the term resets the decision and the renewal start for the new cycle. "Active" has three readings: a contract that is not closed (Suspended and expired ones included), the "Active" focus (not closed and not expired), and the "Active" tab (the effective status). The overview card "Critical contracts requiring action" counts the contracts the contract list shows under the same focus, whatever the analysis scope: those that support an active critical service, are not closed and are in the start, urgent, expired or no-date state, so an expired contract counts even when its renewal is decided or started.

A periodic monitoring record follows the cadence of the last one: once a period as long as the last has passed without a record, the contract's reviewers see "Execution monitoring due" among their responsibilities, except while the contract is suspended. The preparer can delete a draft or returned monitoring record from the contract page. After a reopening, the final report remains as the report of the previous closure.

A closed contract is read-only: it takes no new instruments, assignments, obligations or monitoring records, and its ledger only takes recognized obligations, payments and reversals; reopen it to commit more. Its acquisition items take no new supply conditions, contract ceilings, items or operational events; the definitive acceptance and the reversal of what it received still work, and a provisional receipt is still taken when dated up to the closing day. Closing settles the open action requests about the contract (such as a planning request) and leaves its pending obligations pending but dormant: they are not waived, and they leave the owners' responsibilities and the overview until the contract is reopened. A closed contract is no longer offered for a new monitoring record, and change impact no longer lists it as support. Once a contract has financial entries, evaluations, monitoring records or an awarded lot, its supplier cannot change; its unit cannot change once it has financial entries, indicators, monitoring records or an awarded lot, on the page, the API and the import. For an existing contract, the contract import changes only what the row fills in: a blank cell or missing column keeps the stored unit, phase, status, renewal decision, renewal start, process numbers and each instrument date or value, and the staging preview lists, per row, the stored values the row will change. It refuses rows that would close or reopen a contract or set the closed phase (closing goes through the close action), rows that match a closed contract, rows that match the same contract as an earlier row of the file or several unnumbered contracts of the supplier and year, rows that record Renew or a renewal start once the term has ended, rows that would move a contract with such records to another unit, and rows naming an unknown unit unless the uploader maintains the unit structure (the import then creates it). An imported renewal decision needs no approved evaluation: it records a decision taken elsewhere. Suppliers match by tax identifier ignoring punctuation, spacing and case, and the staging preview warns when the stored spelling differs. A line refused at confirmation fails the whole batch with its line number, and the file of a failed batch can be sent again; confirming again puts an import job that died back in line. Imported managers and technical reviewers are added to the contract, not replaced, and an imported name is not linked to a user account until someone links it.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartM(("Measurement to record"))
  TaskM1["Record value, period,<br/>source, evidence, and deduction"]:::user
  TaskM2["Submit and assign<br/>a different reviewer"]:::user
  TaskM3["Review measurement"]:::user
  GwM{"Decision"}
  TaskM4["Return with reason"]:::user
  TaskM5["Approve measurement"]:::user
  TaskM6["Freeze measurement,<br/>target, direction, and frequency"]:::svc
  EndM(("APPROVED"))
  StoreM[("iGovManager")]:::store

  StartM --> TaskM1 --> TaskM2 --> TaskM3 --> GwM
  GwM -->|"Return"| TaskM4 -->|"RETURNED"| TaskM1
  GwM -->|"Approve"| TaskM5 --> TaskM6 --> EndM
  TaskM6 --- StoreM
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartF(("Execution monitoring due"))
  TaskF1["Consolidate measurements,<br/>gross value, and recommendation"]:::user
  TaskF2["Submit and assign<br/>a different reviewer"]:::user
  TaskF3["Review and validate<br/>scope, deductions, and acceptance"]:::user
  GwF{"Decision"}
  TaskF4["Return with reason"]:::user
  TaskF5["Approve and generate<br/>immutable calculation record"]:::user
  EndF(("APPROVED"))
  StoreF[("iGovManager<br/>calculation record")]:::store

  StartF --> TaskF1 --> TaskF2 --> TaskF3 --> GwF
  GwF -->|"Return"| TaskF4 -->|"RETURNED"| TaskF1
  GwF -->|"Approve"| TaskF5 --> EndF
  TaskF5 --- StoreF
```


## 5. Change assessment and decisions

Changes are registered in iGovManager with a GLPI reference, impact snapshot, designated reviewer, return path, and implemented/failed closure. Actors are change managers, the system, and independent decision-makers.

GLPI Change webhooks do not create assessments. Scope is editable only in DRAFT or RETURNED. Requester, assessor, and owner cannot decide their own change.

A normal change is decided by the change advisory board. The board is the governance body marked **Change advisory board**: the unit's own body, or else the global one. The migrated body with code `CAB` is marked. The change is submitted to a member or the chair of the board, and reassigned only to another member. That member records the deliberation: the meeting date (today by default, never in the future), an optional minutes address and the justification. The deliberation is also kept as a governance decision of the board. Its reference is the change reference followed by a sequence number, so a decision taken again after a return or an outdated approval keeps its own record. A normal change cannot be submitted while no board exists. Standard changes (by approved policy) and emergency changes (single decider and mandatory post-change review) are unchanged. The approval covers scope, not schedule: moving a linked release stage inside the change window keeps it. A scope edit after approval (the stage's environment, executor, items, mandatory or activation flags) outdates it; the change page says so, and its owner resubmits the change for decision, which is not recorded as a return.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartMud(("Assessment recorded<br/>in the portal"))
  TaskReg["GLPI reference, window,<br/>likelihood, and targets"]:::user
  TaskSol["Request assessment and<br/>assign a different decision-maker"]:::user
  TaskBlast["Calculate services,<br/>processes, contracts,<br/>and suppliers"]:::svc
  TaskConf["Detect conflicting<br/>windows and risk"]:::svc
  TaskSnap["Capture snapshot and<br/>mark ASSESSED"]:::svc
  TaskDec["Decide with justification"]:::user
  GwMud{"Decision"}
  TaskRetM["Return with reason"]:::user
  EndRej(("REJECTED"))
  TaskExec["Record implemented<br/>or failed"]:::user
  GwRes{"Outcome"}
  EndImpl(("IMPLEMENTED"))
  EndFail(("FAILED"))
  StoreMud[("iGovManager<br/>impact snapshot")]:::store

  StartMud --> TaskReg --> TaskSol --> TaskBlast --> TaskConf --> TaskSnap --> TaskDec --> GwMud
  TaskSnap --- StoreMud
  GwMud -->|"Return"| TaskRetM -->|"RETURNED"| TaskReg
  GwMud -->|"Reject"| EndRej
  GwMud -->|"Approve"| TaskExec --> GwRes
  GwRes -->|"Implemented"| EndImpl
  GwRes -->|"Failed"| EndFail
```

### Release stage executors

A stage runs through its executor. An automated executor is an HTTPS endpoint with a shared secret: iGovManager queues the dispatch and applies the signed callback. A manual executor has no endpoint. Starting its stage records the operation as awaiting confirmation, and people deploy outside the system. An operator with the execution permission then confirms success or failure with evidence, who performed it and when. A deployment date must fall within the authorized window. The scheduler never starts manual stages. Rollback follows the same path, and a failed manual deployment under a change policy with `automatic_rollback` creates a manual rollback that also awaits confirmation.

Executors are configured by holders of `operation.release_executors.manage` or of the integration configuration permission `settings.integrations.manage`, which the Administrator holds. Governance managers and service architects read executors to pick one for a stage.


## 6. Continuity and supplier assessments

Continuity plans and supplier assessments use designated independent reviewers and return for correction. Editing an APPROVED plan requires renewed review. Actors are plan owners, supplier assessors, reviewers, and the system.

RETIRED ends a plan after planned exercises have been handled; authorized administrators can reassign reviewers. Exercise execution requires planning coverage and does not change plan status. RTO/RPO violations prevent SUCCESS; inconsistent historical results also require a PDCA deviation decision. CANCELLED cancels an exercise.

Supplier overall score is the mean of four dimensions. Improvement plans can be completed after assessment approval. An evaluation can name the contract it covers; its page lists the period's measured evidence (approved monitoring records with indicator attainment and deductions, and obligations due with the noncompliant ones) from the contracts the user can see. An assessor without contract access sees only the totals of the contracts of the evaluation's unit and its subunits, never obligation titles, individual due dates or contract links.

Blocking a supplier records the sanction (type, legal basis as free text, sanctioning process, reason, optional end date). A new block requires the sanctioning process and an end date that is not in the past; blocks recorded earlier stay valid when edited for other fields. While the block lasts, the supplier cannot be chosen for a new contract (form or API) or receive a lot award; existing contracts stay editable and show a "Supplier blocked" badge, and the supplier page warns about its active contracts. Imported blocks without a recorded basis stay valid until edited; GLPI synchronization sends a blocked supplier as active and never lifts the block. A tax identifier belongs to one supplier per issuing country, ignoring punctuation, spacing and case.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartC(("Continuity<br/>need"))
  TaskC1["Create plan for a<br/>service or process"]:::user
  TaskC2["Strategy, activation,<br/>recovery, and communication"]:::user
  TaskC3["Submit and assign<br/>a different reviewer"]:::user
  TaskC4["Review plan"]:::user
  GwC{"Decision"}
  TaskC5["Return with reason"]:::user
  TaskC6["Approve plan"]:::user
  EndC(("APPROVED"))

  StartC --> TaskC1 --> TaskC2 --> TaskC3 --> TaskC4 --> GwC
  GwC -->|"Return"| TaskC5 -->|"RETURNED"| TaskC1
  GwC -->|"Approve"| TaskC6 --> EndC

  StartAlt(("APPROVED plan<br/>changed"))
  TaskC7["Mark REVIEW_REQUIRED<br/>and remove approval"]:::svc
  EndAlt(("New submission"))
  StartAlt --> TaskC7 --> EndAlt
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartEx(("Exercise to record"))
  TaskEx1["Plan type, date,<br/>and facilitator"]:::user
  TaskEx2["Record RTO/RPO,<br/>findings, and actions"]:::user
  EndEx(("Exercise closed"))
  StartEx --> TaskEx1 --> TaskEx2 --> EndEx
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartFor(("Periodic assessment"))
  TaskFor1["Score quality, timeliness,<br/>support, and compliance"]:::user
  TaskFor2["Findings and optional<br/>action plan"]:::user
  TaskFor3["Submit and assign<br/>a different reviewer"]:::user
  TaskFor4["Review assessment"]:::user
  GwFor{"Decision"}
  TaskFor5["Return"]:::user
  TaskFor6["Approve and make<br/>immutable"]:::user
  EndFor(("APPROVED"))

  StartFor --> TaskFor1 --> TaskFor2 --> TaskFor3 --> TaskFor4 --> GwFor
  GwFor -->|"Return"| TaskFor5 -->|"RETURNED"| TaskFor1
  GwFor -->|"Approve"| TaskFor6 --> EndFor
```


## 7. Enterprise architecture (Lean TOGAF)

Enterprise architecture organizes institutional elements across the five **TOGAF ADM** layers without duplicating canonical catalogs:

- **Motivation and governance (Preliminary / Phase A)**: principles (`PRINCIPLE`, linked to an approved guiding document revision), requirements (`REQUIREMENT`), decisions (`DECISION`, linked to `GovernanceDecision`), and architecture gaps (`GAP`).
- **Business (Phase B)**: value streams (`VALUE_STREAM`), organizational capabilities (`CAPABILITY`), public services (`PUBLIC_SERVICE`, with Service Charter URL), and business processes (`PROCESS`).
- **Data (Phase C — Data)**: data entities and datasets (`DATA`), requiring information classification and an authoritative source.
- **Application (Phase C — Application)**: application interfaces (`INTERFACE`) and catalog resources (`RESOURCE`) backed by `APPLICATION`, `PRODUCT`, or `BUSINESS_SERVICE` topology nodes.
- **Technology (Phase D)**: catalog resources (`RESOURCE`) backed by `TECHNICAL_SERVICE`, `CI`, `IT_PROCESS`, `CONTRACT`, or `SUPPLIER` topology nodes, bridged to the operational topology for transitive impact analysis.

To support small IT governance teams, records can be bootstrapped in bulk from existing institutional catalogs (**Import from catalogs**), verified individually or in bulk with shared evidence (**Bulk verify**, still producing one immutable `ArchitectureSnapshot` and audit entry per record), or imported via CSV with two-step digest confirmation. Adaptive forms show only the canonical link and domain attributes required by the chosen element kind.

Verified baselines (`ArchitectureSnapshot`) are immutable and refuse capture while active elements or relationships remain pending verification or reconciliation (including overdue `next_review` dates, edited canonical catalog records, or principles whose guiding document revision was superseded, expired, or revoked). Target scenarios (`ArchitectureScenario`) belong to an editable `ICTPlanRevision` and plan element transitions (`ArchitectureTransition`) that may link to `GAP` elements via `addressed_gaps` (complementing `AFFECTS` relationships from gaps to affected elements). Approved proposals never alter the confirmed current architecture until realized with acceptance evidence (and, for resources and interfaces, an accepted release stage or implemented change). Unverified drafts without references can be deleted by holders of `governance.architecture.delete`; obsolete elements without active relationships or pending approved transitions can be retired directly with evidence.

Planning evidence records a digest of the gap links for each transition. Successor plan revisions carry the links forward.

The **TOGAF views and matrices** workspace combines the BDAT interactive graph (with layer filters, zoom/fit controls, and shape/color legend), business coverage with unmapped capability/process highlights, application interaction and overlap analysis, data production/consumption with classification and authoritative source, principles/governance traceability, and the transition roadmap. Pending verifications, overdue reviews, and unrealized approved transitions surface on the **Governance overview**, and a daily job (`architecture.schedule_reviews`) sends deduplicated alerts before and after review deadlines or when a principle's guiding document leaves force.
