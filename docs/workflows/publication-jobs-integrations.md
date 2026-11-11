# Publication, jobs, and integration workflows

[Workflow index](README.md) · [Documentation index](../README.md)

## 7. Editorial publication

Editors prepare allowlisted public fields; designated publishers independently review, return, approve immutable snapshots, and withdraw published content. Valid guiding-document/plan sources are required.

Resources include services, processes, suppliers, contracts, pages, guiding documents, and ICT plans; indicator publication remains disabled. Only the designated publisher decides; authorized administrators may reassign. Withdrawal has no separate request queue. Revoking a guiding document also withdraws its snapshot with the document manager recorded as actor.

Drafts, returns and reviews are visible only to people who prepare, review or audit publications in the publication's unit. Page managers additionally see organizational-page drafts, but page management alone grants no access to other resources' drafts. Other readers of the register (pages, API and MCP) see only publications with a current public version, and see that version rather than a draft in progress. Read reaches the units below an assignment, but draft visibility does not, except for auditors.

Institutional drafts require global editorial or audit authority; a plan draft requires coverage of every unit in its scope. Readers see the approved snapshot's title, publication status and publication time, including in searches and sorting. Reopening a publication does not disclose its new title or current editor before approval.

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
  StoreP[("iGovManager<br/>immutable public<br/>snapshot")]:::store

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


## 11. Imports, exports, and durable jobs

Validation and application run asynchronously. Failed application rolls a batch back to VALIDATED while its job retries or becomes DEAD. Actors are authorized managers/administrators, web, and worker.

Contract imports move through received, processing, validated, processing, and completed/failed. File size/extension/hash checks precede confirmation and atomic application. SCF catalogs are bundled with application releases and installed by data migrations. Previous SCF import records remain read-only; upload and confirmation endpoints are removed, and queued legacy SCF jobs drain without changing catalogs or import history.

Exports support CSV, XLSX, PDF, and the interactive HTML report with a one-day TTL and recorded download; a daily job removes the file of an expired export and keeps its record. Jobs progress from pending/retry to running and SUCCEEDED. Failures back off from 30 seconds to one hour; exhausted attempts become DEAD. Each person chooses, per notification category (the key prefix; contract renewal alerts count as contracts), an e-mail per notification, a daily digest, or no e-mail; notifications always stay in the platform, and the drawer lists unread ones first. A digest that fails to send stays queued and its job retries, unless the mail server refuses the address, which marks it failed; digests already sent are not repeated.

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
  StoreO[("iGovManager<br/>original CSV and<br/>rows or diff")]:::store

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

The item type must be signed in the JSON body, or fixed by a per-item-type subscription URL. Unsigned query-string/header overrides are rejected. The integrations page lists bound subscription URLs and offers **Create webhook subscription** to authorized integration creators. Its secret is shown once in a non-cacheable provisioning response, never in the connection list. The existing subscription API supports enable/disable and secret rotation.

Normalize configuration items and suppliers. Contracts are not synchronized: they are managed only in iGovManager. Existing conflicts remain until explicit reconciliation. CIs apply the external version; supplier changes compare local and external baselines and record simultaneous-change conflicts. GLPI knows only active and inactive suppliers, so a blocked supplier is compared and sent as active and its block and sanction stay local; a GLPI supplier not yet mapped links to the unmapped local supplier with the same tax identifier in the connection's tax country (a differing first content becomes a conflict), and the push skips local suppliers GLPI already lists. Authorized administrators choose the winning version and refresh baselines.

Outgoing supplier baselines advance only to values confirmed by GLPI readback. If the local record changes during the request, synchronization preserves the newer local version as a conflict for reconciliation. An edit committed after that check still differs from the confirmed baseline and is detected by the next synchronization.

Incoming supplier changes from a webhook and their baselines commit together. A local edit that follows the applied update remains detectable by the next synchronization.

Tickets, problems and changes are read only when the connection has an operational unit and owner: they become read-only operational records, never local tickets or changes. GLPI remains authoritative for their lifecycle. In bidirectional mode, linked local change updates may send private governance follow-ups; dispatch rechecks the connection and owner's authority and reconciles an ambiguous remote result before another submission. Operational rules require the triggering event's priority, and a rule whose owner lost authority is skipped and logged without rolling back an otherwise valid imported fact. Synchronization reads records incrementally, from one hour before the start of the last complete operational read recorded in `operational_synced_at`, and retries records in error directly. Changing the connection endpoint or authentication credentials clears this cursor and cached OAuth tokens so the next run reads all history visible with the new access. Blank or unchanged secrets and webhook secret changes preserve the cursor. Listed records and direct retries, including failed attempts, consume the same item budget; supplier pushes receive only the remaining budget. A failing item type does not stop the others or the supplier push, but the run ends failed and keeps the previous `last_sync_at`. Bidirectional mode also pushes unmapped local objects through push_unmapped.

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
  TaskNorm["Normalize CI<br/>and supplier"]:::svc
  GwConf{"Already in CONFLICT?"}
  EndSkip(("Preserve conflict"))
  GwLocal{"Has local_id?"}
  TaskCreate["Link or create<br/>local object"]:::svc
  GwKind{"Item type"}
  TaskCI["CI:<br/>apply external version"]:::svc
  GwChg{"Where did it change?"}
  TaskExt["Apply external version"]:::svc
  TaskLoc["Send local version if<br/>bidirectional"]:::svc
  TaskBoth["Record conflict and<br/>preserve baselines"]:::svc
  TaskRec["Choose local or<br/>external version"]:::user
  TaskRes["Apply choice and<br/>refresh baselines"]:::svc
  EndSyn(("SYNCED"))
  StoreG[("iGovManager<br/>local and external<br/>baselines")]:::store

  TimerS --> TaskAuth --> TaskNorm --> GwConf
  GwConf -->|"Yes"| EndSkip
  GwConf -->|"No"| GwLocal
  GwLocal -->|"No"| TaskCreate --> GwKind
  GwLocal -->|"Yes"| GwKind
  GwKind -->|"CI"| TaskCI --> EndSyn
  GwKind -->|"Supplier"| GwChg
  GwChg -->|"External"| TaskExt --> EndSyn
  GwChg -->|"Local"| TaskLoc --> EndSyn
  GwChg -->|"Both"| TaskBoth --> TaskRec --> TaskRes --> EndSyn
  TaskRes --- StoreG
```
