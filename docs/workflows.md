# Platform workflows

These Mermaid diagrams describe implemented GovTIC workflows. See [user stories](user-stories.md) for goals and criteria, and [data flow](data-flow.md) for technical input, persistence, and output paths.

| Shape | Meaning |
| --- | --- |
| Circle | Start/end event |
| Hexagon | Timer |
| Rectangle | Activity |
| Double-border rectangle | Worker activity |
| Diamond | Decision |
| Cylinder | GovTIC persistence |

Light blue denotes user activity; light orange denotes system activity.

## Index

1. [Catalogs and topology](#1-catalogs-and-topology)
2. [Guiding document lifecycle](#2-guiding-document-lifecycle)
3. [ICT objectives, risks, and governance decisions](#3-ict-objectives-risks-and-governance-decisions)
4. [Indicators and contract performance reviews](#4-indicators-and-contract-performance-reviews)
5. [Change assessment and decisions](#5-change-assessment-and-decisions)
6. [Continuity and supplier assessments](#6-continuity-and-supplier-assessments)
7. [Editorial publication](#7-editorial-publication)
8. [Compliance programs and baselines](#8-compliance-programs-and-baselines)
9. [Control campaigns and assessments](#9-control-campaigns-and-assessments)
10. [External audits, diligences, findings, exceptions, and reports](#10-external-audits-diligences-findings-exceptions-and-reports)
11. [Imports, exports, and durable jobs](#11-imports-exports-and-durable-jobs)
12. [GLPI synchronization and webhooks](#12-glpi-synchronization-and-webhooks)
13. [PETI/PDTI planning](#13-petipdti-planning)
14. [Projects and tasks](#14-projects-and-tasks)

## 1. Catalogs and topology

Canonical nodes are maintained by signals. Typed relationships must remain acyclic. Graph, matrix, and impact queries use the same topology. Actors are service architects, contract managers, GovTIC, and authenticated readers.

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
  StoreC[("GovTIC<br/>nodes, edges, and<br/>transitive closure")]:::store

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
  StoreN[("GovTIC<br/>source, content_hash,<br/>objectives or SCF mapping")]:::store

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

Risks have no direct foreign key to ICT objectives; links pass through planning actions. Acceptance requires future validity and review before expiration, within tolerance and below escalation thresholds. Otherwise treatment or formal institutional policy revision is required. Material planning risks must link to the central register; non-material omissions require justification. Monitoring may link risks that become material after plan approval.

Decisions reference a governing body and require governance management authority; ICT objective linkage is optional. IMPLEMENTED closes UI editing. Daily scheduling alerts risk owners about reviews/invalid acceptance and escalates threshold breaches. Objective and decision pending items are calculated on read.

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

## 4. Indicators and contract performance reviews

Measurement and monthly contract review use designated independent reviewers, return for correction, and immutable APPROVED records. Actors are measurement recorders, contract inspectors, and designated reviewers.

Target results are calculated as MET, WARNING, or MISSED. Indicators may target services, processes, contracts, ICT objectives, or institutional objectives. Only the designated reviewer decides.

Approved contract reviews use APPROVED measurements from the same contract. Empty measurement lists are allowed; inconsistent deductions keep the review pending.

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
  StoreM[("GovTIC")]:::store

  StartM --> TaskM1 --> TaskM2 --> TaskM3 --> GwM
  GwM -->|"Return"| TaskM4 -->|"RETURNED"| TaskM1
  GwM -->|"Approve"| TaskM5 --> TaskM6 --> EndM
  TaskM6 --- StoreM
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartF(("Monthly performance review"))
  TaskF1["Consolidate measurements,<br/>gross value, and recommendation"]:::user
  TaskF2["Submit and assign<br/>a different reviewer"]:::user
  TaskF3["Review and validate<br/>scope, deductions, and acceptance"]:::user
  GwF{"Decision"}
  TaskF4["Return with reason"]:::user
  TaskF5["Approve and generate<br/>immutable calculation record"]:::user
  EndF(("APPROVED"))
  StoreF[("GovTIC<br/>calculation record")]:::store

  StartF --> TaskF1 --> TaskF2 --> TaskF3 --> GwF
  GwF -->|"Return"| TaskF4 -->|"RETURNED"| TaskF1
  GwF -->|"Approve"| TaskF5 --> EndF
  TaskF5 --- StoreF
```

## 5. Change assessment and decisions

Changes are registered in GovTIC with a GLPI reference, impact snapshot, designated reviewer, return path, and implemented/failed closure. Actors are change managers, the system, and independent decision-makers.

GLPI Change webhooks do not create assessments. Scope is editable only in DRAFT or RETURNED. Requester, assessor, and owner cannot decide their own change.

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
  StoreMud[("GovTIC<br/>impact snapshot")]:::store

  StartMud --> TaskReg --> TaskSol --> TaskBlast --> TaskConf --> TaskSnap --> TaskDec --> GwMud
  TaskSnap --- StoreMud
  GwMud -->|"Return"| TaskRetM -->|"RETURNED"| TaskReg
  GwMud -->|"Reject"| EndRej
  GwMud -->|"Approve"| TaskExec --> GwRes
  GwRes -->|"Implemented"| EndImpl
  GwRes -->|"Failed"| EndFail
```

## 6. Continuity and supplier assessments

Continuity plans and supplier assessments use designated independent reviewers and return for correction. Editing an APPROVED plan requires renewed review. Actors are plan owners, supplier assessors, reviewers, and the system.

RETIRED ends a plan after planned exercises have been handled; authorized administrators can reassign reviewers. Exercise execution requires planning coverage and does not change plan status. RTO/RPO violations prevent SUCCESS; inconsistent historical results also require a PDCA deviation decision. CANCELLED cancels an exercise.

Supplier overall score is the mean of four dimensions. Improvement plans can be completed after assessment approval.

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

## 7. Editorial publication

Editors prepare allowlisted public fields; designated publishers independently review, return, approve immutable snapshots, and withdraw published content. Valid guiding-document/plan sources are required.

Resources include services, processes, suppliers, contracts, pages, guiding documents, and ICT plans; indicator publication remains disabled. Only the designated publisher decides; authorized administrators may reassign. Withdrawal has no separate request queue. Revoking a guiding document also withdraws its snapshot with the document manager recorded as actor.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartPub(("Resource ready<br/>for disclosure"))
  TaskP1["Prepare draft with<br/>public fields"]:::user
  TaskP2["Adjust title and<br/>submit for review"]:::user
  TaskP3["Review draft"]:::user
  GwP{"Decision"}
  TaskP4["Return with reason"]:::user
  TaskP5["Validate and publish"]:::user
  GwP2{"Valid guiding document<br/>or plan?"}
  TaskP7["New snapshot and checksum;<br/>withdraw previous snapshot"]:::svc
  EndPub(("PUBLISHED"))
  TaskP6["Keep REVIEW<br/>and report error"]:::svc
  EndPerr(("Correction at source"))
  StoreP[("GovTIC<br/>immutable public<br/>snapshot")]:::store

  StartPub --> TaskP1 --> TaskP2 --> TaskP3 --> GwP
  GwP -->|"Return"| TaskP4 -->|"RETURNED"| TaskP1
  GwP -->|"Approve"| TaskP5 --> GwP2
  GwP2 -->|"Yes"| TaskP7 --> EndPub
  TaskP7 --- StoreP
  GwP2 -->|"No"| TaskP6 --> EndPerr
```

```mermaid
flowchart LR
  classDef user fill:#e8f0fe,stroke:#1565c0

  StartRet(("Withdraw publication"))
  TaskRetP["Withdraw current snapshot<br/>with reason"]:::user
  EndRet(("WITHDRAWN"))
  StartRet --> TaskRetP --> EndRet
```

## 8. Compliance programs and baselines

Unit programs inherit the institutional baseline, define RASCI, and activate through authorized program management. Source changes are detected on read.

Unit revisions inherit an ACTIVE institutional baseline from the same SCF release and may activate with inherited controls alone. Included laws, regulations, and contractual obligations are MCR. Activation reconciles risk/control links to the new revision; removed controls remain identifiable for owner reassessment.

Staleness is calculated on read without a timer. Auditors do not operate compliance. A program permits only one DRAFT revision.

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
  StoreB[("GovTIC<br/>baseline and hash")]:::store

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

Program managers select controls, the first line executes, and the second line returns or approves. Campaigns complete when all assessments are APPROVED.

A designated reviewer is optional; otherwise any scoped second-line reviewer other than the executor can decide. CONFORME/PARCIAL require evidence; NÃO CONFORME can submit without evidence, while N/A requires justification. CONFORME requires all existing tests to pass at submission and approval.

Campaign cancellation and daily recurrence through next_due are supported. Reviewer reassignment after campaign start is not supported. Stored status codes retain their historical spelling.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartA(("ACTIVE baseline<br/>and defined period"))
  TaskA1["Start campaign, select<br/>controls and optional reviewer"]:::user
  TaskA2["Filter exception/owner/LOCAL,<br/>snapshot, tests, and notify"]:::svc
  TaskA3["Record result,<br/>maturity, and tests"]:::user
  TaskA4["Attach file or<br/>link evidence"]:::user
  GwA1{"Submission complete?"}
  TaskA5["Submit and freeze<br/>tests and evidence"]:::user
  GwA2{"Reviewer differs<br/>from executor?"}
  TaskA6["Reject review;<br/>keep SUBMETIDA"]:::svc
  EndBloq(("Another scoped<br/>reviewer required"))
  GwA3{"Decision"}
  TaskA7["Return with reason"]:::user
  TaskA8["Approve assessment"]:::user
  TaskA9["Freeze, set next date, and create<br/>finding if PARCIAL or NÃO CONFORME"]:::svc
  GwA4{"All APPROVED?"}
  EndCamp(("Campaign COMPLETED"))
  EndAval(("Assessment completed;<br/>campaign continues"))
  StoreA[("GovTIC<br/>control snapshot")]:::store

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

Diligences and external reports progress independently. Findings support coordination triage and formal responses separately from corrective actions. Actors include first-line owners, second-line reviewers, finding coordinators, local/global managers, and the worker.

Compliance and risk management are distinct, integrated responsibilities; see the [SCF GRC fundamentals](https://securecontrolsframework.com/grc-fundamentals). Compliance identifies obligations, assesses controls, records findings, and verifies correction. Every finding creates or links at least one central risk. Findings preserve the source assessment and have no completion/closure lifecycle. Likelihood, impact, treatment, acceptance, and residual-risk monitoring belong to risk management.

Risk creation/linking is transactional and scope-authorized. Linking notifies the risk owner without automatically changing the risk assessment. Control assessments complete within campaigns; later assessments record evolution without replacing historical findings. Risk acceptance neither makes a control compliant nor waives MCR. Finding actions document compliance correction; risk treatment plans remain in the risk register.

External reports need not wait for diligence closure. Third-line auditors read audit/jobs but do not operate compliance. Engagements may close after diligences and formal responses are handled without closing findings. Old finding lifecycle records remain immutable history.

Exceptions never suspend MCR: alternative implementations remain subject to assessment. Historical MCR exceptions must not remove controls from campaigns or dashboard results. Generated reports are asynchronous and immutable when ready.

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
  StoreAud[("GovTIC")]:::store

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

## 11. Imports, exports, and durable jobs

Validation and application run asynchronously. Failed application rolls a batch back to VALIDATED while its job retries or becomes DEAD. Actors are authorized managers/administrators, web, and worker.

Contract imports move through received, processing, validated, processing, and completed/failed. SCF imports use received, validating, validated, importing, and completed/failed. File size/extension/hash checks precede confirmation and atomic application.

Exports support CSV, XLSX, and PDF with a one-day TTL and recorded download. Jobs progress from pending/retry to running and SUCCEEDED. Failures back off from 30 seconds to one hour; exhausted attempts become DEAD.

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef store fill:#ffcdd2,stroke:#b71c1c

  StartI(("CSV file<br/>selected"))
  GwTipo{"Type"}
  TaskUpC["Upload contract CSV<br/>UTF-8 up to 20 MiB"]:::user
  TaskUpS["Upload SCF catalog"]:::user
  TaskDedup["Validate extension/size<br/>and deduplicate by hash"]:::svc
  TaskEnqV["Enqueue idempotent<br/>validation"]:::svc
  CallVal[["Claim and validate"]]:::job
  GwVal{"Valid file?"}
  TaskFail["Mark FAILED<br/>and record error"]:::svc
  TaskValOk["Persist rows or diff<br/>and mark VALIDATED"]:::svc
  TaskConfI["Inspect result<br/>and confirm"]:::user
  TaskEnqA["Enqueue atomic<br/>application"]:::svc
  CallApp[["Apply import"]]:::job
  EndI(("Contracts updated<br/>or immutable catalog"))
  StoreO[("GovTIC<br/>original CSV and<br/>rows or diff")]:::store

  StartI --> GwTipo
  GwTipo -->|"Contracts"| TaskUpC --> TaskDedup
  GwTipo -->|"SCF"| TaskUpS --> TaskDedup
  TaskDedup --> TaskEnqV --> CallVal --> GwVal
  GwVal -->|"No"| TaskFail
  GwVal -->|"Yes"| TaskValOk --> TaskConfI --> TaskEnqA --> CallApp --> EndI
  CallApp --- StoreO
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartExp(("Export requested"))
  TaskEq["Create CSV, XLSX,<br/>or PDF request and enqueue"]:::user
  CallExp[["Generate export"]]:::job
  GwExp{"Generation succeeded?"}
  TaskReady["Make available for 1 day"]:::svc
  TaskDl["Record download<br/>on file GET"]:::svc
  EndExp(("File downloaded<br/>or expired 410"))
  EndExpF(("FAILED")):::err

  StartExp --> TaskEq --> CallExp --> GwExp
  GwExp -->|"Yes"| TaskReady --> TaskDl --> EndExp
  GwExp -->|"No"| EndExpF
```

## 12. GLPI synchronization and webhooks

GLPI webhooks require valid HMAC and a timestamp within five minutes. Duplicate deliveries are acknowledged without reprocessing. Synchronization runs by connection interval or explicit request.

Normalize configuration items, suppliers, contracts, and links. Existing conflicts remain until explicit reconciliation. CIs/Contract_Item links apply the external version; supplier/contract changes compare local and external baselines and record simultaneous-change conflicts. Authorized administrators choose the winning version and refresh baselines.

Ticket/Change webhooks do not create local ticket/change objects. Bidirectional mode also pushes unmapped local objects through push_unmapped.

```mermaid
flowchart TB
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef job fill:#fff,stroke:#222,stroke-width:3px
  classDef err fill:#ffebee,stroke:#c62828,stroke-width:3px

  StartW(("Webhook received"))
  TaskHmac["Validate five-minute timestamp<br/>and body HMAC"]:::svc
  GwW1{"Valid signature?"}
  EndWbad(("401 / 400 / 404")):::err
  GwW2{"New delivery?"}
  EndWdup(("202 duplicate"))
  TaskEnq["Persist event and<br/>enqueue processing"]:::svc
  CallW[["Synchronize received item"]]:::job
  EndWok(("Event PROCESSED"))

  StartW --> TaskHmac --> GwW1
  GwW1 -->|"No"| EndWbad
  GwW1 -->|"Yes"| GwW2
  GwW2 -->|"No"| EndWdup
  GwW2 -->|"Yes"| TaskEnq --> CallW --> EndWok
```

```mermaid
flowchart TB
  classDef user fill:#e8f0fe,stroke:#1565c0
  classDef svc fill:#fff3e0,stroke:#ef6c00
  classDef store fill:#ffcdd2,stroke:#b71c1c
  classDef timer fill:#f3e5f5,stroke:#6a1b9a

  TimerS{{"Connection interval"}}:::timer
  TaskAuth["Authenticate and fetch<br/>external data"]:::svc
  TaskNorm["Normalize CI, supplier,<br/>contract, and links"]:::svc
  GwConf{"Already in CONFLICT?"}
  EndSkip(("Preserve conflict"))
  GwLocal{"Has local_id?"}
  TaskCreate["Link or create<br/>local object"]:::svc
  GwKind{"Item type"}
  TaskCI["CI / Contract_Item:<br/>apply external version"]:::svc
  GwChg{"Where did it change?"}
  TaskExt["Apply external version"]:::svc
  TaskLoc["Send local version if<br/>bidirectional"]:::svc
  TaskBoth["Record conflict and<br/>preserve baselines"]:::svc
  TaskRec["Choose local or<br/>external version"]:::user
  TaskRes["Apply choice and<br/>refresh baselines"]:::svc
  EndSyn(("SYNCED"))
  StoreG[("GovTIC<br/>local and external<br/>baselines")]:::store

  TimerS --> TaskAuth --> TaskNorm --> GwConf
  GwConf -->|"Yes"| EndSkip
  GwConf -->|"No"| GwLocal
  GwLocal -->|"No"| TaskCreate --> GwKind
  GwLocal -->|"Yes"| GwKind
  GwKind -->|"CI / link"| TaskCI --> EndSyn
  GwKind -->|"Supplier / contract"| GwChg
  GwChg -->|"External"| TaskExt --> EndSyn
  GwChg -->|"Local"| TaskLoc --> EndSyn
  GwChg -->|"Both"| TaskBoth --> TaskRec --> TaskRes --> EndSyn
  TaskRes --- StoreG
```

## 13. PETI/PDTI planning

Planning uses a common versioned foundation, strategic alignment, consolidated or separate plans, three formal gates, snapshot publication, and periodic monitoring. Actors are planning managers, authorized unit contributors, governing-body recorders, monitoring owners, editors, and publishers.

Return, rejection, merging, and manual ranking changes require audited justification. Decision recorders must hold governance.planning.approve, belong to the selected body, and differ from the submitter. Minutes PDF and URL are mutually exclusive alternatives.

ICT objectives derive from selected institutional objective revisions and describe each contribution. Goals link to ICT objectives; actions link to goals and accepted needs with a shared institutional objective. Approval freezes institutional document → institutional objective → ICT objective → goal → action → need. Formal plan performance is monitored at ICT objective level.

New institutional revisions preserve approved plans but flag updates and block new submissions based on superseded sources. Annual revision remaps stable objective identities to current sources. Public PDFs contain only PUBLIC items and visible omission markers.

Annual revision clones foundation and structured content. Preparation changes invalidate all gates; diagnosis changes invalidate inventory and drafts; PETI changes invalidate PETI and PDTI; PDTI-only changes require its final gate alone. Execution updates never create document revisions. Historical plans retain metadata, decisions, and safe PDFs and can be published or used as predecessors, without retroactive structure or monitoring.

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
  GatePETI{"Separate plans?"}
  TaskPETI["Approve PETI"]:::user
  TaskPDTI["Link goals, actions,<br/>and needs; approve PDTI"]:::user
  TaskCon["Approve consolidated<br/>draft"]:::user
  TaskFreeze["Freeze snapshots and<br/>SHA-256; replace previous revision"]:::svc
  JobPDF[["Generate internal<br/>and public PDFs"]]:::job
  EndP(("Plan approved"))
  StoreP[("GovTIC<br/>immutable lineage and decisions")]:::store

  StartP --> TaskPrep --> Gate1
  Gate1 -->|"Return"| TaskPrep
  Gate1 -->|"Approve"| TaskNeeds --> TaskRank --> Gate2
  Gate2 -->|"Return"| TaskNeeds
  Gate2 -->|"Approve"| TaskPlan --> GatePETI
  GatePETI -->|"Yes"| TaskPETI --> TaskPDTI --> TaskFreeze
  GatePETI -->|"No"| TaskCon --> TaskFreeze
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

Project tasks respect dates, membership, and execution unit. Projects cannot close with open tasks. Comments, checklists, followers, attachments, and history support execution; formal decisions remain in the source domain. Derived assignments update only adapter-authorized fields, and source resolution determines task closure.

PlanningActionProjectLink connects planning actions and projects without altering approved snapshots. Sources: [services](../work/services.py), [reconciliation](../work/reconciliation.py), [planning links](../work/planning.py). Related stories are HU-06 and HU-07 in [user stories](user-stories.md).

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
