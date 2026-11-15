# Compliance workflows

[Workflow index](README.md) · [Documentation index](../README.md)

## Guided compliance journey

The workspace groups existing routes into Overview, Prepare, Assess, External audits, and Reports. Findings are reached from their source control assessment or external audit report; corrective actions, evidence, decisions and correction verification remain on the finding detail. Finding pages and their forms retain the navigation context of their source. The consolidated findings URL remains available for existing links, without a dedicated tab or quick-navigation entry. My work precedes scoped indicators. A program shows its draft preparation independently of the active revision and running campaigns. Activation readiness, assessment eligibility, and recurrence dates are separate facts; activation never automatically starts or schedules a campaign.

On a draft baseline, Next action shows the first failed readiness check, the role that resolves it and, where available, a link to the relevant form or planning panel. The full checklist remains visible. When all checks pass, the authorized manager activates the revision from that same panel. New campaign is the program's entry for a one-off assessment cycle.

Campaigns, assessments, findings and diligences link the work that the current reader can perform from Next action. The link opens the assessment, review, relevant form or reassessment campaign. Readers without that authority see who acts next. In a finding with a single non-cancelled action, the disposition form preselects that action. The finding owner still chooses the decision and supplies its rationale.

The program journey read API is available at `/api/v1/management/compliance/programs/{id}/journey/`, with `/api/v1/compliance/programs/{id}/journey/` as an alias. It returns authorized preparation and operational information and permitted action links. Finding APIs also expose read-only `followup` dimensions and `next_action`; assessment APIs expose `next_action`. Control test APIs expose read-only reuse provenance and `procedure_compatible`. Existing status codes and routes remain available.

Approved procedure revisions capture a versioned application context. An unchanged test copied to another baseline of the same program can retain its original approved revision through an immutable `ProcedureReuse` record. Context includes program/unit, SCF release and control, procedure content, sources, classification, local configuration, owner/RASCI, default executor and linked resources. Only local snapshot identifiers and operational dates are excluded. Cross-program adoption or any context change needs independent review. Legacy approvals without captured context remain valid for the original test but cannot be reused. Campaigns and recurrence recheck compatibility; previous assessment snapshots do not change.

Finding follow-up separates risk linkage, corrective-measures decisions, open actions, verification, and external responses. Completing an action records its execution. Verification requires an approved, successful retest of the finding. Verification freezes the remediation deadline but does not waive mandatory risk linkage, the corrective-measures decision, unfinished actions or an external reply. Those obligations remain actionable. The derived CLOSED code means that follow-up has no remaining obligations; it is not a mutation or deletion of the original finding. Keeping planning requires a reason and neither accepts risk nor certifies conformity. Existing non-cancelled actions can be selected when recording the decision; the service revalidates both the current finding owner and the action under the program write lock.

Managers receive correction-verification work through idempotent task reconciliation. This is distinct from second-line review of a submitted assessment. Archived program records remain read only; their derived tasks are cancelled and their history and authorized downloads remain available.

The finding BPMN gives formal replies, corrective work and verification independent entries. Its disposition path includes CORRECT, REPLAN and KEEP, followed by execution only for unfinished actions. When verification is pending, start a reassessment from the finding and send the retest evidence for independent review. Verified correction reaches complete follow-up only after the other applicable obligations are fulfilled; it does not close or delete the historical finding.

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
  TaskA4["Attach file or<br/>link evidence"]:::user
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

Diligences and external reports progress independently. Start reassessment using **Reevaluate this control** on the finding. For each related control, the assessor records when the correction was applied, when the retest occurred, what was tested, the sample and result. The retest must follow the correction and the recorded completion of its corrective actions. Select current evidence recorded in that reassessment after the test. The second line sees the finding, the procedure and result recorded by the assessor, and the selected evidence together.

The latest approved targeted retest for each related control drives verification. Every related control needs a passing retest and a conforming assessment. A failed retest or a deficient targeted assessment leaves the finding not verified. Completing a later corrective action makes verification pending again. A campaign started without the finding continues to assess its controls. Its result contributes to program posture. Existing assessments and generated reports remain in history. An active finding with only a generic historical assessment awaits targeted proof.

Compliance and risk management are distinct, integrated responsibilities; see the [SCF GRC fundamentals](https://securecontrolsframework.com/grc-fundamentals). Compliance identifies obligations, assesses controls, records findings, and verifies correction. Every finding creates or links at least one central risk. Findings preserve the source assessment and have no completion/closure lifecycle. Likelihood, impact, treatment, acceptance, and residual-risk monitoring belong to risk management.

### Planning and treatment are separate authorizations

With IT planning enabled, entering risk treatment requires an authorized planning action. Save a new risk as Open first; its form does not create a planning link. The risk's Planning coverage panel shows missing, unauthorized or authorized coverage using the execution gate's direct-action, planned-risk and monitoring-update relationships. Only visible planning records and permitted actions are exposed. Managers can register or consult the risk's demand and maintain links in the planning action form; other users request regularization from their unit's planning management. Approved revisions remain immutable: revise the plan and obtain the required decision, or use the existing bounded urgent-authorization workflow where applicable.

Planning coverage does not approve an external treatment decision. When required, that decision must authorize the current composition of the treatment; adding a mitigation can invalidate the earlier decision. The risk's Next action block lists the missing planning link and the missing step of the external decision (send, await the return, resend after a refusal or a change), each linked to where it is resolved. The return is recorded by another risk manager of the risk's unit: whoever sent the treatment cannot record its decision, so a second person checks what was received. Completing a mitigation requires a completion note, which reaches the risk owner with the completion notice; attachments are optional evidence. The owner records the residual risk evaluation after treatment. Administrative closure of an external audit also leaves its corrective actions independently tracked.

In risk treatment, choose **Use an existing corrective action** to point to an open action from a finding linked to that risk. The executor completes the action and records evidence on the finding. The treatment reads the same action status, owner and deadline. The retest has its own evidence, produced after that execution. In the privileged-access example, the assessor confirms that the two excessive permissions were removed, the reviewer approves the retest, and the risk owner reassesses residual exposure from 9 to 6 and schedules monitoring.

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
