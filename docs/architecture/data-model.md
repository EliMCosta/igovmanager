# Data model

[Index](README.md) · [Documentation](../README.md)

Logical overview of the implemented Django models. Diagrams show selected relationships, omitting audit fields and supporting tables. Full physical types, nullability, indexes, and constraints remain defined by models and migrations.

## Conventions

- Most entities inherit UUID id, created_at, and updated_at from TimeStampedUUIDModel. Django users and some operational records use sequential keys; AccessRole and Capability use code.
- In ER diagrams, || means exactly one, o| zero or one, and o{ zero or many. Many-to-many relationships use automatic intermediary tables or explicit models.
- Diagram names match Python classes. PROTECT, CASCADE, and SET_NULL differ by relation; there is no universal deletion policy.
- Models, services, signals, and constraints jointly enforce rules. Saving does not automatically run all Django validation; reuse domain services.
- PostgreSQL is the operational reference. SQLite does not establish PostgreSQL trigger or concurrency guarantees.

## Identity and authorization

```mermaid
erDiagram
    User ||--o{ RoleAssignment : receives
    AccessRole ||--o{ RoleAssignment : grants
    OrganizationUnit o|--o{ RoleAssignment : scopes
    AccessRole }o--o{ Capability : groups
    OrganizationUnit o|--o{ OrganizationUnit : parent_unit
    User ||--o| UserIdentity : identifies
    User ||--o| TotpCredential : protects
```


OrganizationUnit stores code, name, and parent. Only read inherits down the hierarchy: an assignment reads its unit and every descendant, while other actions need an assignment at the unit itself or a global one. Unit-less direction records (guiding documents and institutional objectives, governance bodies, organizational IT objectives and indicators with their measurements, catalog versions) are common to readers of their module at any unit, and so is the supplier registry; other unit-less records need a global assignment. RoleAssignment links user, role, optional unit, and assignment source; global and local assignments have separate uniqueness rules. Active AccessRole records group protected capabilities. UserIdentity records local/LDAP source and stable provider identity. TotpCredential and TotpEnrollmentAuthorization represent individual second-factor credentials and enrollment authorization. Language preferences are presentation settings and do not alter identity or paths.

Sources: [core models](../../core/models.py), [permissions](../../core/permissions.py), [unit scope](../../core/unit_scope.py).

## Portfolio, contracts, and topology

```mermaid
erDiagram
    OrganizationUnit ||--o{ Service : owns
    OrganizationUnit ||--o{ ITProcess : owns
    ITProcess o|--o{ ITProcess : parent_process
    Supplier ||--o{ Contract : supplies
    OrganizationUnit ||--o{ Contract : manages
    Contract ||--o{ ContractInstrument : has
    Contract ||--o{ FinancialEntry : records
    Contract ||--o{ ContractObligation : requires
    Contract ||--o{ ContractPerformanceReview : consolidates
    Service o|--o| TopologyNode : represents
    ITProcess o|--o| TopologyNode : represents
    Contract o|--o| TopologyNode : represents
    Supplier o|--o| TopologyNode : represents
    TopologyNode ||--o{ TopologyEdge : source
    TopologyNode ||--o{ TopologyEdge : target
    TopologyNode ||--o{ TopologyReachability : ancestor
    TopologyNode ||--o{ TopologyReachability : descendant
```


TopologyNode may represent a local record or external component; local references are optional one-to-one relationships. TopologyEdge is canonical and unique by source, target, and relationship. Derived TopologyReachability is unique by ancestor/descendant. Services, processes, and contracts relate through topology without assuming direct foreign keys between all three.

Instruments track contract amendments; ContractAssignment records responsible people. ContractPerformanceReview links measurements through a many-to-many relation and stores the review calculation record. SupplierEvaluation, ChangeAssessment, ContinuityPlan, and ContinuityExercise preserve oversight lifecycles. Continuity plans target services or processes subject to model validation.

Sources: [governance models](../../governance/models/), [topology](../../governance/services/topology.py), [contracts](../../governance/services/contracts.py).

## Documents, strategy, and planning

```mermaid
erDiagram
    GuidingDocument ||--o{ GuidingDocumentRevision : versions
    GuidingDocument ||--o{ InstitutionalObjective : identifies_objective
    GuidingDocumentRevision ||--o{ InstitutionalObjectiveVersion : describes_objective
    InstitutionalObjective ||--o{ InstitutionalObjectiveVersion : versions
    PlanningCycle ||--o{ PlanningFoundationRevision : versions_foundation
    PlanningFoundationRevision ||--o{ PlanningGuidingDocument : selects
    GuidingDocumentRevision ||--o{ PlanningGuidingDocument : underpins
    PlanningCycle ||--o{ ICTPlan : organizes
    ICTPlan ||--o{ ICTPlanRevision : versions
    PlanningFoundationRevision ||--o{ ICTPlanRevision : underpins
    ICTPlanRevision ||--o{ ICTStrategicObjectiveVersion : describes_ict_objective
    ICTStrategicObjective ||--o{ ICTStrategicObjectiveVersion : versions
    ICTStrategicObjectiveVersion ||--o{ ICTObjectiveAlignment : derives
    InstitutionalObjectiveVersion ||--o{ ICTObjectiveAlignment : guides
    ICTStrategicObjectiveVersion ||--o{ PlanningIndicatorCommitment : key_results
    ICTStrategicObjectiveVersion ||--o{ PlanningGoal : strategic_goals
    ICTStrategicObjectiveVersion ||--o{ PlanningTacticalObjective : breaks_down
    PlanningTacticalObjective }o--o{ Program : groups
    PlanningTacticalObjective ||--o{ PlanningOperationalObjective : breaks_down
    PlanningOperationalObjective |o--o{ PlanningAction : aligns
    ICTStrategicObjectiveVersion |o--o{ PlanningAction : aligns
    PlanningTacticalObjective |o--o{ PlanningAction : aligns
    PlanningAction }o--o{ Task : standalone_execution
    PlanningAction }o--o{ Routine : recurring_execution
    Routine ||--o{ RoutineSchedule : versions
    Routine ||--o{ RoutineOccurrence : emits
    RoutineOccurrence ||--|| Task : materializes
    PlanningGoal |o--o{ PlanningAction : optionally_targets
    PlanningAction }o--o{ PlanningNeed : addresses
    PlanningPersonnelAction }o--o{ PlanningNeed : addresses
    PlanningDemand |o--o{ PlanningNeed : adopted_as
    ICTPlanRevision ||--o{ PlanningMonitoringPeriod : monitors
    ICTPlanRevision ||--o{ PlanningArtifact : documents
```


These are structural cardinalities; submission rules impose additional minimums such as alignments and accepted needs. PlanningGuidingDocument inherits its foundation foreign key from PlanningFoundationContent; goals and actions inherit plan_revision from ICTPlanRevisionContent.

| Group | Domain role |
| --- | --- |
| InstitutionalTheme, InstitutionalObjectiveVersion, InstitutionalIndicatorTarget | Themes, versioned institutional objectives, and annual indicator targets in institutional plans. |
| PlanningNeedCampaign, PlanningNeed, PlanningNeedAlignment, PlanningNeedScore | Collection, alignment to objective versions, and prioritization in the common foundation. A need adopted from a demand keeps it as `inventory_item`. |
| PlanningPersonnelAction | Personnel plan entries (training, hiring, reallocation); they may meet accepted ICT staff needs, which counts as covering them like a plan action does. |
| ICTStrategicObjective, ICTStrategicObjectiveVersion | Stable ICT objective identity and revision-specific content. |
| PlanningTacticalObjective, PlanningOperationalObjective | Tactical breakdown of an IT strategic objective (with programs, M2M to `work.Program`) and its operational objectives (optional program among the tactical objective's). Revision content, cloned with each new revision. |
| PlanningIndicatorCommitment, PlanningGoal, PlanningAction | Indicator commitments and goals hang from exactly one objective level (strategic, tactical, or operational; enforced by check constraints). Strategic commitments are the key results; the others are KPIs/KRIs of their level. Strategic-plan actions are macro actions under strategic goals; tactical and consolidated actions require an operational objective and may point to a macro action. Actions aggregate milestones, budgets, and risks and reach projects through `PlanningActionProjectLink`. |
| PlanningDecision | Foundation, plan, or period decision with governing body, recorder, opinion, and evidence. |
| PlanningMonitoringPeriod and update models | Execution progress separate from approved document content. |
| PlanningArtifact | Generated PDFs and signed counterparts with controlled status and withdrawal. |

Identity, revisions, and monitoring have separate lifecycles. Current-revision/foundation references do not remove history. Approval freezes snapshots/hashes. PlanningActionProjectLink connects execution to projects without modifying approved content.

Sources: [governance models](../../governance/models/), [planning](../../governance/services/planning.py), [documents](../../governance/services/guiding_documents.py).

## Indicators, risks, and compliance

Built-in SCF risk and threat entries belong to an immutable SCFReferenceEdition,
alongside SCFCatalogRelease records. Complete control releases are bundled and
installed by upgrade migrations; legacy imported releases retain their identities
and links. Releases with the same version number can coexist by origin (builtin
or preserved import), and baselines bind to a specific release UUID.
GovernanceRisk optionally
links SCFRiskCatalogEntry and SCFThreatCatalogEntry through separate many-to-many
relations. Source references do not change assessment scores, treatment decisions,
or the directly linked ProgramControl records. The complete control-rating matrix
is a hashed, edition-specific JSON asset, resolved by exact version and control code.
See [source data and reproduction](../../compliance/reference_data/README.md).

```mermaid
erDiagram
    PerformanceIndicator ||--o{ IndicatorMeasurement : measures
    GovernanceRisk ||--o{ GovernanceRiskAssessment : assesses
    RiskPolicy ||--o{ GovernanceRiskAssessment : configures
    GovernanceRisk ||--o{ GovernanceRiskControl : relates
    ProgramControl ||--o{ GovernanceRiskControl : mitigates
    SCFCatalogRelease ||--o{ SCFControl : versions
    ComplianceProgram ||--o{ BaselineRevision : versions
    SCFCatalogRelease ||--o{ BaselineRevision : references
    BaselineRevision ||--o{ ProgramControl : composes
    SCFControl ||--o{ ProgramControl : instantiates
    ComplianceProgram ||--o{ AssessmentCampaign : runs
    BaselineRevision ||--o{ AssessmentCampaign : underpins
    AssessmentCampaign ||--o{ ControlAssessment : groups
    ProgramControl ||--o{ ControlAssessment : verifies
    ControlAssessment ||--o{ TestExecution : records
    ControlAssessment o|--o{ EvidenceArtifact : evidences
    ControlAssessment o|--o{ ComplianceFinding : originates
    ExternalAuditReport o|--o{ ComplianceFinding : originates
    ComplianceFinding ||--o{ FindingAction : addresses
    ExternalAuditEngagement ||--o{ ExternalAuditDiligence : receives
    ExternalAuditDiligence ||--o{ ExternalAuditDiligenceResponse : owns
```


PerformanceIndicator centralizes indicators and validated scope references to services, processes, contracts, ICT objectives, or institutional objectives. IndicatorMeasurement stores values, periods, evidence, and review, and can feed planning monitoring.

BaselineRequirementSnapshot preserves normative sources, including document revision. BaselineDirectControl stores direct selection. ProgramControl materializes a control within a baseline and links it to the portfolio; responsibility, test, and exception records are separate models. Activated catalogs/baseline composition are not freely editable.

EvidenceArtifact can link to an assessment, test execution, or finding action as validated. Metadata and private-file references live in the database; binaries do not. Findings have actions, responses, extensions, and many-to-many risk links. Diligences have separate artifacts, responses, and extensions. ComplianceReport tracks asynchronous generation.

Sources: [compliance models](../../compliance/models.py), [programs](../../compliance/services/programs.py), [workflow](../../compliance/services/workflow.py), [risks](../../governance/services/risks.py).

### Process execution monitoring

```mermaid
erDiagram
    ProcessDefinition ||--o{ ProcessExecution : "started under"
    ProcessDefinition ||--o{ ProcessEvent : "recorded under"
    ProcessExecution ||--o{ ActivityOccurrence : projects
    ProcessExecution ||--o{ ProcessEvent : observes
    AuditEvent ||--o| ProcessEvent : evidences
    ProcessEvent |o--o| ProcessEvent : corrects
    PerformanceIndicator ||--o| IndicatorOperationalSource : "prepared from"
    IndicatorMeasurement ||--o| MeasurementComputation : "computed by"
```

ProcessDefinition freezes a catalog process key, catalog version, and mapping version (unique together) with its mapped activities. ProcessExecution (UUID) references its source record logically through `subject_type`/`subject_id` and a `cycle` number. The pair (process key, subject, cycle) is unique, so a record can serve several processes and start over without reopening a finished execution. It also has a responsible unit, a predecessor (previous revision or cycle), state (RUNNING/COMPLETED/CANCELLED), coverage (FULL/PARTIAL), and projected times and counters. ActivityOccurrence is a projection rebuilt from events: activity, attempt, entry and exit, responsible. ProcessEvent is append-only, enforced by model guards and, on PostgreSQL, by a trigger. Each event links to its AuditEvent, at most once per execution, a collection mode (live, recovered, backfill, correction), and an optional `corrects` link. OperationalEvent is the append-only count of one audited operation of a workflow without cases: process key, catalog task, unit and its AuditEvent (unique per process). Like ProcessEvent, it is protected by model guards and, on PostgreSQL, by a trigger. MeasurementComputation and IndicatorOperationalSource connect operational measures to the existing measurement review; computations are immutable.

Sources: [execution models](../../governance/execution_models.py), [collection and measures](../../governance/services/process_execution.py), [workflow](../workflows/process-execution-monitoring.md).

## Projects and tasks

```mermaid
erDiagram
    Project ||--o{ ProjectMember : has
    User ||--o{ ProjectMember : participates
    Project o|--o{ Task : organizes
    User o|--o{ Task : executes
    Task ||--o{ TaskChecklistItem : details
    Task ||--o{ TaskComment : discusses
    Task ||--o{ TaskAttachment : attaches
    Task ||--o{ TaskActivity : records
    PlanningAction ||--o{ PlanningActionProjectLink : links
    Project ||--o{ PlanningActionProjectLink : executes
```


Project stores an optional lead unit, manager, period, priority, status, and optional primary institutional objective. Codes are unique within scope, and project/user membership is unique. Tasks may exist without a project but require an owner, required role, or required capability. TaskPoolPolicy defines pool rules by scope and requirement.

Custom task fields (TaskFieldDefinition) belong to exactly one project or one TaskTemplate; values live in `Task.custom_values` by key. A task template is a global task type: its fields plus defaults (description, acceptance criteria, kind, priority, estimate, checklist) applied when a task is created from it. `Task.template` is set at creation and never changes; a task's fields are its project's plus its template's, and one key cannot come from both. Routines (`Routine.template`) and flow steps (`FlowTemplateStep.task_template`) name a template and keep preset values in `custom_values`; the tasks they generate start from it, and source-created tasks take template and presets only at creation. Generated tasks skip required fields at creation: whoever carries the task out fills in its values (also on source-managed tasks), and every task needs its required fields before completion ([custom fields](../../work/custom_fields.py), [task templates](../../work/task_templates.py)).

A project template (ProjectTemplate) is a global project model: settings (description, approach, priority, Scrum resources, scheduling mode), charter texts, a WBS of items with durations and dependencies, stakeholders, risks and estimated costs. Items refer to their parent, predecessors and cost delivery by code, and every save replaces the rows, which nothing outside the template references. `create_project(template=...)` seeds the project: a template with its own deliveries replaces the default Main delivery, items become tasks (assigned to the manager unless they name a role or permission) scheduled automatically from the planned start, and the charter, stakeholders, risks (owned by the manager) and costs follow. `Project.template` is set at creation and never changes. `template_from_project` mirrors a project the actor can see in detail into a new inactive template, numbering items by outline position and leaving out cancelled and source-managed tasks, people, dates and progress ([project templates](../../work/project_templates.py)).

Derived tasks use source_type, source_object_id, unique source_key, and source_snapshot. This is a logical reference rather than a database-enforced polymorphic foreign key. Adapters and reconciliation maintain source correspondence. Followers, activities, comments, checklists, and attachments support collaboration.

Risks, contracts, decisions and compliance findings carry comments and followers too. RecordComment and RecordFollower name the record by `kind` and `record_id`, a logical reference like the one of derived tasks. Comments are immutable. Whoever takes part in tasks of the record's unit may comment; readers and auditors read the discussion and may follow it. Mentions and followers are notified under the record's own notification category, and each comment adds a `COMMENT_ADDED` event to the record's audit trail ([discussion](../../work/discussion.py)).

Sources: [work models](../../work/models.py), [reconciliation](../../work/reconciliation.py), [planning links](../../work/planning.py).

### Flows of records

A flow of a record is a ProcessInstance of the kind's default ITProcess with `context` (the registered kind code), `subject_id` and `target_date` set; at most one open instance exists per record. ITProcess `flow_type` and `default_for_flow_type` (one default per kind) say which process runs for a kind; the platform creates one per kind in a root unit, marked `builtin` ([built-in processes](../../governance/services/builtin_processes.py)), which keeps its kind and is never retired. Its tasks have source type `governance.processtoken`. CalendarDay holds institutional calendar exceptions.

Sources: [flow models](../../work/flow_models.py), [flow engine](../../work/flows.py).

## Publication, integration, and operations

```mermaid
erDiagram
    Publication ||--o{ PublishedSnapshot : publishes
    GLPIConnection ||--o{ ExternalMapping : synchronizes
    GLPIConnection ||--o{ WebhookEvent : receives
    ImportBatch ||--o{ ImportRow : validates
```


| Entity | Data and guarantees |
| --- | --- |
| Publication | Resource/source identifier, slug, draft, the draft as last returned by the reviewer (so the resubmission shows what changed), and editorial status; source linkage is logical. |
| PublishedSnapshot | Unique revision per publication, slug, title, JSON payload, checksum, approver, and timestamps. Only withdrawal is mutable; no routine deletion. |
| ExternalMapping | Connection, external type/ID, local identity, hashes/baselines, and conflict state. Constraints prevent duplicate mappings and conflicting external owners within defined scopes. |
| WebhookEvent | Received body and state; unique connection/delivery ID. |
| BackgroundJob | Type, JSON payload, priority, state, attempts, lock, and idempotency key. Enqueueing deduplication does not remove the need for retry-safe handlers. |
| ImportBatch, ImportRow | Uploaded file, validation, normalized rows, and results; unique row number within each batch. |
| ExportRequest | Requester, format, filters, generated file, status, and expiration. |
| AuditEvent | Actor, action, object, metadata, and chained hashes, with PostgreSQL protection. |
| Notification | Recipient, content, read status, and email delivery state. |

English route/source changes do not rewrite stored identifiers, enum codes, user slugs, historical snapshots, or audit data. Original-value lookup tables remain where historical records require them.

Sources: [governance models](../../governance/models/), [integration models](../../integrations/models.py), [core models](../../core/models.py). See [data flow](data-flow.md) for read/write paths.

## Extended domain boundaries

The diagrams above are deliberately selective. These additional model families have independent scope, revision, and transition rules; they are not interchangeable with topology or generic tasks.

| Domain | Principal records and links | Implementation |
| --- | --- | --- |
| Enterprise architecture | Elements, relations, snapshots, scenarios, and transitions; planning solution assessments, procurement allocations, and operational handovers connect planning to realized architecture. | [Architecture models](../../governance/architecture_models.py), [services](../../governance/services/architecture.py) |
| Process improvement | `ProcessCycle` belongs to an IT process/unit; `ProcessModelRevision` versions its BPMN model, and deliveries track implementation evidence; a pending referral names the destination manager asked to create or link its record. | [BPM models](../../governance/bpm_models.py) |
| Planning execution and review | Annexes and management commitments belong to plan revisions; execution authorizations, management reviews, and improvements retain their own decisions/evidence. | [PDCA models](../../governance/pdca_models.py), [services](../../governance/services/pdca.py) |
| Needs and value | Value streams, demands, solution options, result reviews, procurements, resource envelopes, and strategic references connect demand and delivery. A procurement has a lead need and optional participating needs, and is organized in lots; each awarded lot belongs to one contract, a contract may comprise several lots, and the procurement becomes contracted once no lot is open and at least one was awarded. | [Value models](../../governance/planning_value_models.py) |
| Acquisitions | Catalogs/versioned items and import profiles are distinct from operational acquisition items, consumption, and contract ceilings. An item belongs to exactly one need, planning action, procurement lot, or contract, and carries its qualification (specification, quantity rationale, estimated unit price, delivery, warranty, expense classification, sustainability). Lot items consolidate approved action items allocated to the procurement (`AcquisitionItemSource`, quantities bounded by each planned maximum); awarding a lot creates the contract items. A consumption is the provisional receipt; `AcquisitionAcceptance` records the definitive acceptance of a whole receipt, so a partial refusal reverses the receipt and records a new one. On contract items the contract reviewer records the receipt (`management.acquisition-consumption.create` with contract supervision in the contract's unit), and the contract manager records supply conditions, reversals, operations and the acceptance (`management.acquisition-consumption.approve` with contract management); whoever recorded a receipt cannot accept it. | [Acquisition models](../../governance/acquisition_models.py) |
| Portfolio and Scrum | Programs, management portfolios, memberships/relations, and executive reports organize projects; backlog items, sprints, and sprint items structure iterative execution. | [PPM models](../../work/ppm_models.py), [Scrum models](../../work/scrum_models.py) |
| Service management | Service workflow definitions and operational measurements integrate with external transactional systems and governed evidence. | [Service models](../../governance/service_management_models.py), [operational integration models](../../integrations/operational_models.py) |
| Governed releases | Item versions/dependencies, releases/stages, and deployment states connect to executor/execution/callback records. Business release records are separate from application container upgrades. | [Release models](../../governance/release_models.py), [transport models](../../integrations/release_models.py) |

Use the associated service and API serializer for exact required relations and writable fields. Database migration history remains the physical-schema authority; documentation does not duplicate every column or constraint.
