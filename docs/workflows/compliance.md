# Compliance workflows

[Workflow index](README.md) · [Documentation index](../README.md)

## Guided compliance journey

The infrastructure tutorial assigns D. Reis to first-line assessment and operation, and D. Pessoa to independent assessment review and correction confirmation. No third reviewer is mandatory. These are configurable assignments, not hard-coded identities. Initial assessment approval still separates executor/submitter from reviewer; correction confirmation excludes the finding owner and everyone who performed or evidenced the corrective work.

The existing corrective-measures form now records severity and priority rationale. A new action plan supplies the finding deadline only when none exists; it never extends an established deadline. Legacy/API decisions without severity remain pending in the shared follow-up projection. Risk links are still inherited at approval, with no risk-triage task when a risk is already linked.

Assessment guidance asks for scope, period, population, selection and objective evidence, with a separate maturity rationale. Corrective evidence covers the defect, cause, resources and recurrence prevention. Independent reviewers can request targeted checks when needed; a complete new campaign is not mandatory. Risk reassessment must justify probability and impact independently, state the monitoring source, indicator, target, frequency, owner and escalation trigger, and explain the next review date.

New PDF/CSV report snapshots freeze corrective action details and the complete confirmation history: reviewer, date, result, rationale, controls and exact evidence identifiers, names and hashes. Original results and previously generated reports remain unchanged. The reproducible, fictional two-line scenario is stored under `artifacts/jornada-duas-linhas-20261117/fontes/`; sessions and runtime databases are excluded from delivery.

The executor may include an optional corrective proposal while recording the assessment. A complete proposal includes the action, work description, eligible person/position/role and deadline; it retains its author in the assessment and audit history. Approval freezes this proposal with the assessment. It does not assign or authorize corrective work by itself. On the finding page, the operational owner reviews the pre-filled proposal and records CORRECT, REPLAN or KEEP. CORRECT and REPLAN create one action atomically or reuse an existing action. KEEP requires justification and does not accept a risk or prove correction. API clients and earlier assessments without a proposal keep working.

The finding page presents the decision, action evidence and independent correction confirmation together. Failed submissions retain the typed values. Fields for a new action are shown only when needed. Assignments support people, positions and eligible roles. Classification pending is labeled **Severity to classify**, independently of risk linkage. A risk linked during assessment passes to the finding on approval without a risk-triage task.

In the IAC-10 tutorial, D. Pessoa assesses and links risk 1075, F. Tabosa independently approves the assessment, D. Reis owns the operational correction and supplies its evidence, and D. Pessoa independently confirms that correction as second line. Assessment execution and operational ownership are separate assignments. A person who owns the finding/action, completes the action or uploads its evidence cannot confirm the correction. Confirmation is recorded on the finding page, preserves the original assessment and notifies linked risk owners to reassess. It never changes residual risk automatically. Risk treatment still requires its applicable planning coverage and external authorization.


The workspace groups existing routes into Overview, Prepare, Assess, External audits, and Reports. Findings are reached from their source control assessment or external audit report; corrective actions, evidence, decisions and correction verification remain on the finding detail. Finding pages and their forms retain the navigation context of their source. The consolidated findings URL remains available for existing links, without a dedicated tab or quick-navigation entry. My work precedes scoped indicators. A program shows its draft preparation independently of the active revision and running campaigns. Activation readiness, assessment eligibility, and recurrence dates are separate facts; activation never automatically starts or schedules a campaign.

On a draft baseline, Next action shows the first failed readiness check, the role that resolves it and, where available, a link to the relevant form or planning panel. The full checklist remains visible. When all checks pass, the authorized manager activates the revision from that same panel. New campaign is the program's entry for a one-off assessment cycle.

On an active campaign, **View campaign assessments** leads to the pending assessments table. The panel identifies the first pending control, its stage and the person responsible. Work the reader can perform comes first. Readers with no assigned action see the pending control and who acts next. Authorized executors and reviewers open the relevant control from its row. Assessments, findings and diligences link the work that the current reader can perform from Next action. The link opens the assessment, review, relevant form or reassessment campaign. Readers without that authority see who acts next. In a finding with a single non-cancelled action, the disposition form preselects that action. The finding owner still chooses the decision and supplies its rationale.

The program journey read API is available at `/api/v1/management/compliance/programs/{id}/journey/`, with `/api/v1/compliance/programs/{id}/journey/` as an alias. It returns authorized preparation and operational information and permitted action links. Finding APIs also expose read-only `followup` dimensions and `next_action`; assessment APIs expose `next_action`. Control test APIs expose read-only reuse provenance and `procedure_compatible`. Existing status codes and routes remain available.

Approved procedure revisions capture a versioned application context. An unchanged test copied to another baseline of the same program can retain its original approved revision through an immutable `ProcedureReuse` record. Context includes program/unit, SCF release and control, procedure content, sources, classification, local configuration, owner/RASCI, default executor and linked resources. Only local snapshot identifiers and operational dates are excluded. Cross-program adoption or any context change needs independent review. Legacy approvals without captured context remain valid for the original test but cannot be reused. Campaigns and recurrence recheck compatibility; previous assessment snapshots do not change.

Finding follow-up separates risk linkage, corrective-measures decisions, open actions, verification, and external responses. Completing an action records its execution. An independent second-line reviewer confirms or returns the correction using the current evidence attached to its completed actions. Historical approved targeted retests also contribute to verification. Verification freezes the remediation deadline but does not waive mandatory risk linkage, the corrective-measures decision, unfinished actions or an external reply. Those obligations remain actionable. The derived CLOSED code means that follow-up has no remaining obligations; it is not a mutation or deletion of the original finding. Keeping planning requires a reason and neither accepts risk nor certifies conformity. Existing non-cancelled actions can be selected when recording the decision; the service revalidates both the current finding owner and the action under the program write lock.

Independent reviewers receive correction-confirmation work through idempotent task reconciliation. A return routes adjustment work to the finding owner. This is distinct from second-line review of a submitted assessment. Archived program records remain read only; their derived tasks are cancelled and their history and authorized downloads remain available.

The finding BPMN gives formal replies, corrective work and verification independent entries. Its disposition path includes CORRECT, REPLAN and KEEP, followed by execution only for unfinished actions. The confirmation activity separates the reviewer's decision from the automatic calculation of correction and follow-up state. A returned correction requires new corrective work before another decision. KEEP without any non-cancelled action does not qualify for direct confirmation. Verified correction reaches complete follow-up only after the other applicable obligations are fulfilled; it does not close or delete the historical finding.

## 8. Compliance programs and baselines

Unit programs inherit the institutional baseline, define RASCI, and activate through authorized program management. Source changes are detected on read.

Unit revisions inherit an ACTIVE institutional baseline from the same SCF release and may activate with inherited controls alone. Included laws, regulations, and contractual obligations are MCR. Activation reconciles risk/control links to the new revision; removed controls remain identifiable for owner reassessment. Results approved under an earlier revision of the same program and SCF control keep counting in posture, reports and the latest-approved list, labelled with the revision they were assessed under, until the control is retested.

Staleness is calculated on read without a timer. Auditors do not operate compliance. A program permits only one DRAFT revision. A unit draft adopts the institutional revision currently ACTIVE; if that revision is replaced before the draft is activated, the draft can no longer be activated and a manager discards it (it stays in history as replaced, never activated) to adopt the new one.

Archiving a program requires delete permission and a reason, even with open campaigns or audits. All records owned by that program become read only; their original states, evidence, decisions and snapshots remain unchanged. Derived work tasks are cancelled with the archive reason, not completed. Operational lists, dashboards, decision queues, recurrence and deadline alerts exclude archived programs. Historical pages, downloads and CSV/PDF exports remain available to authorized readers. Unit programs keep operating independently against the institutional revision they adopted.

Lists default to non-archived programs and offer archived/all filters. Record APIs keep their original status codes and default visibility, add the read-only `program_archived` flag and accept `program_archived=true|false`. Worklist APIs always exclude archived programs. The same rule applies to previously archived programs; task reconciliation and scheduling idempotently retire their derived work without fabricating missing archive metadata. No historical-state migration or reopening operation is introduced.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartB(("SCF catalog<br/>available"))
  TaskB1["Create institutional<br/>or unit program"]:::user
  TaskB2["Create draft<br/>baseline revision"]:::user
  GwB{"Unit<br/>program?"}
  TaskB3["Adopt ACTIVE institutional baseline<br/>from the same SCF version"]:::user
  TaskB4["Include approved requirements<br/>and DSR controls"]:::user
  TaskB5["Recalculate effective controls,<br/>origins, MCR, and inheritance"]:::svc
  TaskB6["Mode, owner, RASCI,<br/>maturity, cadence, and links"]:::user
  GwB2{"Prerequisites<br/>satisfied?"}
  TaskB7["Report missing requirements<br/>and keep DRAFT"]:::svc
  TaskB8["Activate, replace revision,<br/>and record hash"]:::user
  EndB(("Program ACTIVE"))
  StoreB[("iGovManager<br/>baseline and hash")]:::store

  StartB --> TaskB1 --> TaskB2 --> GwB
  GwB -->|"Yes"| TaskB3 --> TaskB4
  GwB -->|"No"| TaskB4
  TaskB4 --> TaskB5 --> TaskB6 --> GwB2
  TaskB5 --- StoreB
  GwB2 -->|"Yes"| TaskB8 --> EndB
  GwB2 -->|"No"| TaskB7 -->|"Correct"| TaskB6
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00

  StartB2(("Open unit<br/>program"))
  GwOut{"Source baseline<br/>changed?"}
  TaskOut["Flag pending<br/>adoption"]:::svc
  EndOut(("New revision<br/>required"))
  TaskSnapB["View scope and<br/>immutable snapshot"]:::user
  EndSnap(("Data available"))

  StartB2 --> GwOut
  GwOut -->|"Yes"| TaskOut --> EndOut
  GwOut -->|"No"| TaskSnapB --> EndSnap
```


## 9. Control campaigns and assessments

Program managers select controls, the first line executes, and the second line returns or approves. Campaigns complete when every assessment is approved or removed (a campaign whose assessments were all removed is cancelled instead), and removing an assessment moves its control's next due date to the next cycle. A manager can remove an open assessment with a reason, or close a campaign that already has approvals "with open items", which removes the remaining ones with the closing reason. Approving an exception removes the control's open assessments from running campaigns; an exception on a draft baseline does so when that baseline is activated. Removed assessments stay in the campaign for history, and the campaign page shows progress by state.

A designated reviewer is optional. An authorized second-line reviewer other than the executor and submitter can decide when no reviewer is assigned. The executor can withdraw a submission with a reason while it awaits review.

Control owners, default reviewers and executors, assessment executors and reviewers, finding, action and audit request owners can be a person, a **position** (such as the head of unit X) or a **role in a unit**. A position answers through its current occupant: when the seat changes hands, the open assignments and their tasks move to the new occupant, while approved assessments and closed records keep who acted. A vacant head passes to the deputy, any other vacant seat to the unit's head and deputy, then up the unit line. A role means everyone holding it in that unit: any of them may act, all are notified, and one shared task appears in their work. Separation of duties compares who actually executed, submitted and reviewed.

**Visibility.** A campaign is seen by its unit (default), its team (chosen people, positions and roles, plus its creator and the people answering for its assessments, findings and finding actions), chosen units, or everyone with access to compliance. Program managers always see it and change its visibility from the campaign page. Its assessments, findings, evidence, reports and Work tasks follow the campaign, including for readers outside the program's unit. Risks and processes offer the same choice on their forms.

Record examination and interview separately. Campaigns and recurrence link compatible approved tests when available. For each linked test, record Pass or Fail after comparing the observed and expected results, or give a reason for skipping it. An applicable assessment needs documented examination, interview or a completed test and the current maturity. A justified NOT_APPLICABLE conclusion needs neither test results nor maturity.

New assessments use the objectives captured from their control's catalog edition. With the built-in SCF 2026.3 edition, record a justified MET, NOT_MET or NOT_APPLICABLE result for each captured objective. Support applicable objectives with recorded examination, interview or specific completed tests. When the whole control is not applicable, its justification covers the assessment and individual results are optional. A NOT_MET objective rules out CONFORMS. Existing assessment and procedure snapshots keep their original content.

CONFORMS and PARTIAL require current evidence. PARTIAL and NONCONFORMING require a justification. A failed test rules out CONFORMS. For a PARTIAL or NONCONFORMING result or a failed test, link a risk or request risk triage with a reason and deadline. Approval creates the finding. When triage was requested, the approval opens a dated task for the findings coordinators of the program. Linking at least one risk completes the triage task. Assessments already awaiting review keep their applicable submission rules.

The assessment API accepts `examination_notes`, `interview_notes` and `objective_results` on the existing assessment update endpoint. The objective list replaces the prior list when included. Each row takes the frozen objective `code`, `result`, `notes`, optional `methods` (EXAMINE or INTERVIEW) and optional `test_executions` (execution UUIDs from that assessment). To skip a linked test, set its `skip_reason` on the test-execution endpoint and leave `result` empty.

Evidence can carry a validity date; expired evidence is flagged on the assessment. While executing an assessment, current evidence already collected in the program (this control's earlier assessments first) can be reused: the new record points at the same file or link and hash, so nothing is uploaded again, and the original stays in history while it is reused. Campaign cancellation and daily recurrence through next_due are supported. Approval and removal move next_due on the control's rows in the active and draft revisions too, so a campaign from an earlier revision or a pending draft does not reschedule it. Executors of overdue assessments are alerted whether the campaign was scheduled or started by hand. Activating the first revision leaves next_due unset (later revisions carry it over); "Schedule assessments" on the active baseline sets the first due dates, spread evenly over a number of days domain by domain, so a new baseline doesn't make every control due at once. A control already open in another active campaign of the program is left out of a new campaign with a warning (the campaign is refused only when nothing else remains). A unit program does not schedule the CENTRAL controls the organizational program assesses. Authorized managers may reassign an unapproved assessment in an active campaign with a reason. Assessment states and results are stored as English codes (DRAFT, IN_PROGRESS, SUBMITTED, RETURNED, APPROVED, REMOVED; CONFORMS, PARTIAL, NONCONFORMING, NOT_APPLICABLE); audit history, submitted PDCA period snapshots and process events recorded before compliance migration 0003 keep the earlier Portuguese codes and still read as their labels.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartA(("ACTIVE baseline<br/>and defined period"))
  TaskA1["Start campaign, select<br/>controls and optional reviewer"]:::user
  TaskA2["Filter exception/owner/LOCAL,<br/>snapshot criteria and link tests"]:::svc
  TaskA3["Record methods, objective results,<br/>and conclusion"]:::user
  TaskA4["Attach an evidence file"]:::user
  GwA1{"Submission complete?"}
  TaskA5["Submit and freeze<br/>methods, tests and evidence"]:::user
  GwA2{"Reviewer differs<br/>from executor?"}
  TaskA6["Reject review;<br/>keep SUBMITTED"]:::svc
  EndBloq(("Another scoped<br/>reviewer required"))
  GwA3{"Decision"}
  TaskA7["Return with reason"]:::user
  TaskA8["Approve assessment"]:::user
  TaskA9["Freeze, set next date, and create<br/>finding if PARTIAL or NONCONFORMING"]:::svc
  GwA4{"All APPROVED?"}
  EndCamp(("Campaign COMPLETED"))
  EndAval(("Assessment completed;<br/>campaign continues"))
  StoreA[("iGovManager<br/>control snapshot")]:::store

  StartA --> TaskA1 --> TaskA2 --> TaskA3 --> TaskA4 --> GwA1
  TaskA2 --- StoreA
  GwA1 -->|"No"| TaskA3
  GwA1 -->|"Yes"| TaskA5 --> GwA2
  GwA2 -->|"No"| TaskA6 --> EndBloq
  GwA2 -->|"Yes"| GwA3
  GwA3 -->|"Return"| TaskA7 -->|"RETURNED"| TaskA3
  GwA3 -->|"Approve"| TaskA8 --> TaskA9 --> GwA4
  GwA4 -->|"Yes"| EndCamp
  GwA4 -->|"No"| EndAval
```


## 10. External audits, diligences, findings, exceptions, and reports

Diligences and external reports progress independently. On the finding, **Confirm correction** opens a single independent decision on the evidence already attached to the corrective actions. All non-cancelled actions must be completed and each must have current evidence; the finding must have linked controls. The reviewer needs approval authority in the program scope and cannot own the finding or any action, have completed an action, or have uploaded its evidence. The reviewer records PASS or FAIL and explains the evidence and conclusion. This confirmation requires no new campaign or control test and does not change the original control assessment.

Verification compares the latest effective confirmation and approved targeted retest for each related control. A historical retest verifies correction only when it passed within a conforming assessment and remains valid after subsequent corrective work. New non-cancelled actions or later completions invalidate an earlier direct confirmation. A FAIL decision notifies the owner and requires new corrective work before another confirmation. Existing assessments, retests, decisions and generated reports remain in history; a generic historical assessment alone does not prove correction. Regular campaigns continue to assess controls and contribute to program posture independently.

Compliance and risk management are distinct, integrated responsibilities; see the [SCF GRC fundamentals](https://securecontrolsframework.com/grc-fundamentals). Compliance identifies obligations, assesses controls, records findings, and verifies correction. Every finding creates or links at least one central risk. Findings preserve the source assessment and have no completion/closure lifecycle. Likelihood, impact, treatment, acceptance, and residual-risk monitoring belong to risk management.

### Planning and treatment are separate authorizations

With IT planning enabled, entering risk treatment requires an authorized planning action. Save a new risk as Open first; its form does not create a planning link. The risk's Planning coverage panel shows missing, unauthorized or authorized coverage using the execution gate's direct-action, planned-risk and monitoring-update relationships. Only visible planning records and permitted actions are exposed. Managers can register or consult the risk's demand and maintain links in the planning action form; other users request regularization from their unit's planning management. Approved revisions remain immutable: revise the plan and obtain the required decision, or use the existing bounded urgent-authorization workflow where applicable.

Planning coverage does not approve an external treatment decision. When required, that decision must authorize the current composition of the treatment; adding a mitigation can invalidate the earlier decision. The risk's Next action block lists the missing planning link and the missing step of the external decision (send, await the return, resend after a refusal or a change), each linked to where it is resolved. The return is recorded by another risk manager of the risk's unit: whoever sent the treatment cannot record its decision, so a second person checks what was received. Completing a mitigation requires a completion note, which reaches the risk owner with the completion notice; attachments are optional evidence. The owner records the residual risk evaluation after treatment. Administrative closure of an external audit also leaves its corrective actions independently tracked.

Non-cancelled finding actions are automatically linked to the treatment of related open risks. **Use an existing corrective action** remains available for eligible unlinked actions, including restoring a removed association. The executor completes the action and records evidence on the finding. The treatment reads the same action status, owner and deadline. The independent reviewer confirms or returns that correction evidence, and the risk owner separately reassesses residual exposure using the available control results and evidence.

The protocol of an external referral, the guidance received and the referral documents are shown only to the risk managers of the risk's unit: on the treatment page, in the Next action block, in GRC reports with the decision column, in the risk export and in the API. The audit trail is the deliberate exception. Holders of the audit view (by default the third-line auditor) read every recorded field, protocols included, because the trail is the complete evidence record.

Risk creation/linking is transactional and scope-authorized. Linking notifies the risk owner without automatically changing the risk assessment. Control assessments complete within campaigns; later assessments record evolution without replacing historical findings. Risk acceptance neither makes a control compliant nor waives MCR. Finding actions document compliance correction; risk treatment plans remain in the risk register.

External reports need not wait for diligence closure. Third-line auditors read audit/jobs but do not operate compliance. Engagements may close once every diligence is CLOSED and formal responses are handled, without closing findings. Deadline alerts and second-line escalation also cover findings that have no owner yet. Old finding lifecycle records remain immutable history.

Exceptions never suspend MCR: alternative implementations remain subject to assessment. A control has at most one pending or effective exception, requested and decided only on a draft or active baseline of an open program. Historical MCR exceptions must not remove controls from campaigns or dashboard results. Generated reports are asynchronous and immutable when ready.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartEng(("External audit<br/>started"))
  TaskEng["Record company,<br/>scope, and schedule"]:::user
  StartDil(("Diligence received"))
  TaskDil["Link request, owner,<br/>deadline, and documents"]:::user
  TaskDilR["Respond, attach evidence,<br/>or request extension"]:::user
  TaskDilV["Review, send, and<br/>record protocol"]:::user
  EndDil(("Diligence RESPONDED<br/>or CLOSED"))
  StartRep(("External report<br/>received"))
  TaskRep["Link to audit,<br/>hash, and individualize findings"]:::user
  EndRep(("Findings recorded"))
  TimerAud{{"Diligence or<br/>response deadline"}}:::timer
  TaskEsc["Notify owner and escalate<br/>to second line if overdue"]:::svc
  EndEsc(("Alert sent"))
  StoreAud[("iGovManager")]:::store

  StartEng --> TaskEng --> StartDil
  StartDil --> TaskDil --> TaskDilR --> TaskDilV --> EndDil
  StartRep --> TaskRep --> EndRep
  TimerAud --> TaskEsc --> EndEsc
  TaskEsc --- StoreAud
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0

  Assessment["Complete control assessment<br/>within the cycle or campaign"]:::user
  Finding["Preserve finding and<br/>source assessment"]:::user
  RiskLink["Create or link risks<br/>in the central register"]:::user
  RiskFlow["Risk management: assess exposure,<br/>define response and treatment,<br/>monitor residual risk"]:::user
  NextAssessment["Reassess the control<br/>in another cycle or campaign"]:::user
  Response["Review and send response<br/>to the external auditor"]:::user
  Assessment --> Finding --> RiskLink --> RiskFlow --> NextAssessment
  NextAssessment -->|"New result; history preserved"| Assessment
  Finding -->|"External finding"| Response

```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  StartE(("Inherited DSR control<br/>requests exception"))
  TaskE1["Justification, compensating<br/>controls, and validity"]:::user
  GwE{"Decision-maker differs<br/>from requester?"}
  TaskE2["Decide exception"]:::user
  EndEbloq(("Denied; remains<br/>REQUESTED"))
  GwE2{"Approved?"}
  EndErej(("REJECTED"))
  TaskE3["Exclude from campaigns<br/>until expiration"]:::svc
  TimerE{{"Validity expired"}}:::timer
  TaskE4["Mark EXPIRED and<br/>require assessment again"]:::svc
  EndE(("Control reactivated"))

  StartE --> TaskE1 --> GwE
  GwE -->|"No"| EndEbloq
  GwE -->|"Yes"| TaskE2 --> GwE2
  GwE2 -->|"No"| EndErej
  GwE2 -->|"Yes"| TaskE3 --> TimerE --> TaskE4 --> EndE
```

```mermaid
flowchart TB
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartRel(("Report requested"))
  TaskRel["Generate PDF/CSV<br/>asynchronously"]:::svc
  GwRel{"Completed?"}
  TaskRelOk["File, hash, READY"]:::svc
  EndRel(("Immutable"))
  EndRelF(("FAILED")):::err

  StartRel --> TaskRel --> GwRel
  GwRel -->|"Yes"| TaskRelOk --> EndRel
  GwRel -->|"No"| EndRelF
```

### Risk reassessment integrated with controls

**Reassess risk by** holds the reassessment deadline, including for risks without linked controls and for the validity of an acceptance. Approved results of the controls linked to the risk, of the assessments that cite it and of the controls of its related findings appear on the risk's edit and detail pages, with access to those assessments and their existing evidence. Access scope, inherited results and exceptions that suspend their effect are respected: each reader sees only the results they may read.

The risk scheduler notifies the owner when there are results not yet considered, in addition to the existing due dates and escalations. It creates no campaign and no test. Whether results are pending is computed over every linked result, whoever asks, so the owner, the scheduler and other readers agree. Saving the assessment automatically adds a dated entry to the risk history. When the ratings stay the same, the owner enters the reason in **Justification** and saves. Previous entries remain available for comparison. Only the owner's reassessment records the control results it considered; another risk manager's edit (for example, of the inherent rating) carries the previous set forward and leaves the results pending for the owner. Approving a control does not, on its own, change the residual risk or renew an acceptance.

The risk's related controls panel counts only the controls linked directly on the risk; findings and their controls are listed apart.

### Finding actions linked automatically

When risks are linked to a finding, its non-cancelled actions join the treatment of those risks that are still open, and new actions are linked as they are created. The risk owner is notified of each action added this way. Execution happens once: owner, deadline, status and evidence remain on the finding. The link is audited and does not replace planning or treatment authorizations.

An external treatment decision authorizes the composition of the treatment: which finding actions make it up. Adding or cancelling a shared action changes that composition and requires a new decision when one is required. Editing a shared action's title, reassigning it or changing its deadline follows the finding's own workflow and does not invalidate the decision; the sent snapshot keeps the details as they were. Closed risks and archived programs are not reopened.

A justified exclusion by the risk owner is preserved by synchronization. The manual sharing option appears only when an eligible unlinked action exists (for example, to restore a removed association).

Removing a risk from a finding removes that finding's actions from the risk's treatment and the risk's origin in that finding, notifies the risk owner and is audited. Linking the risk again shares the actions again. A closed risk keeps its treatment history, so it cannot be removed from a finding whose actions it holds.

A risk under treatment is overdue when its treatment deadline has passed or when one of its open mitigation actions (a risk task or a shared finding action) is past its own deadline.

For earlier records, `python manage.py sync_finding_risk_actions --actor USERNAME` simulates the reconciliation and rolls it back. Add `--apply` to persist the links with an audit trail, without duplicating actions. The username identifies who is accountable for the maintenance operation; it does not change the action's executor or owner.
