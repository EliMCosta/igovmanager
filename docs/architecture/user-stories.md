# User stories

[Index](README.md) · [Documentation](../README.md)

This catalog summarizes implemented behavior with observable criteria and maintenance references. It is neither a future-feature backlog nor a claim of complete test coverage. Actors describe responsibilities; actual authority depends on capabilities, organizational scope, and workflow participation as described in [architecture](README.md).

## Access and transparency

### HU-01 — Read public information

As a citizen, I want to read approved ICT information to monitor organizational services and governance.

- The portal requires no authentication.
- Only published, non-withdrawn snapshots are shown; source edits do not change public versions.
- Restricted planning content is excluded from public projections.

References: [publication](../../governance/services/publication.py), [portal tests](../../tests/integration/test_publication.py), [workflow 7](../workflows/publication-jobs-integrations.md#7-editorial-publication).

### HU-02 — Administer access by responsibility

As an administrator, I want to assign roles and capabilities globally or by unit to limit each user's operations.

- LDAP synchronizes identity and assignments; the emergency local account requires TOTP.
- An assignment reads its unit and the units below it; write authority stays in the assigned unit.
- The menu, page tabs, list pages, and overview cards follow one read rule per destination; a list the user cannot read answers 403 instead of an empty list.
- Overviews of users whose scope has subordinate units add a "By unit" table; choosing a row selects that unit.
- Built-in roles are protected: they cannot be disabled, deleted or unprotected. Custom roles use the capability catalog. Incompatible auditor combinations are rejected.

References: [access control](../../core/access_control.py), [navigation](../../core/navigation.py), [dashboard](../../governance/services/dashboard.py), [authentication tests](../../tests/security/test_authentication.py), [scope tests](../../tests/security/test_unit_scope.py), [read rule tests](../../tests/security/test_navigation_read_rules.py).

## Portfolio, strategy, and execution

### HU-03 — Maintain catalogs and dependencies

As a portfolio owner, I want to maintain processes, services, and dependencies to understand outage and change impact.

- Records maintain canonical topology nodes.
- Invalid relationship types and cycles are rejected; graph, matrix, and impact use the same topology.

References: [topology service](../../governance/services/topology.py), [tests](../../tests/integration/test_topology.py), [workflow 1](../workflows/governance.md#1-catalogs-and-topology).

### HU-04 — Version guiding documents and institutional plans

As a governance manager, I want to draft and submit document revisions to preserve guidance and approval history.

- Institutional plans structure identity, themes, objectives, and annual indicator targets.
- Revisions are reviewed; approved versions retain content and source.
- New institutional revisions do not rewrite ICT plans approved against earlier versions.

References: [documents](../../governance/services/guiding_documents.py), [institutional plan tests](../../tests/integration/test_institutional_indicator_targets.py), [workflow 2](../workflows/governance.md#2-guiding-document-lifecycle).

### HU-05 — Draft and approve IT strategic and tactical plans

As a planning team, we want to prioritize needs and derive ICT objectives, goals, and actions from institutional objectives.

- Cycles support consolidated or separate IT strategic and tactical plans.
- Work plan, inventory, and final draft pass formal gates; a separate tactical plan depends on an approved strategic plan.
- Key results live only on IT strategic objectives; each unit's IT tactical plan breaks them into tactical objectives (KPIs/KRIs, goals, programs) and operational objectives (KPIs, goals, actions linked to projects).
- Decision recorders differ from submitters and satisfy governing-body requirements.
- Approval freezes content/hashes and schedules PDFs; publication requires a separate editorial review.

References: [planning](../../governance/services/planning.py), [tests](../../tests/integration/test_planning_flows.py), [workflow 13](../workflows/planning-and-work.md#13-it-strategic-and-tactical-planning).

### HU-06 — Monitor plans and projects

As an execution owner, I want to record periodic progress and link projects to actions to monitor approved plans.

- Action, indicator, budget, and risk updates belong to monitoring periods.
- Official dashboards use the latest approved period; provisional data does not replace it.
- Operational action/project links do not rewrite approved document snapshots.

References: [planning](../../governance/services/planning.py), [project links](../../work/planning.py), [planning workspace tests](../../tests/integration/test_planning_workspace_projects.py).

### HU-07 — Organize projects and tasks

As a project manager or executor, I want to distribute and track tasks within my responsibility.

- Tasks may be personal, project-based, or module-derived, and require an owner or role/capability requirement.
- Pool claiming enforces eligibility and scope.
- Within a status, tasks sort by urgent, high, normal, then low priority; deadline and title break ties.
- Projects cannot close with open tasks. Tasks support comments, checklists, attachments, and history.
- Managed tasks follow source workflows, including completion.

References: [work services](../../work/services.py), [tests](../../tests/integration/test_work.py), [task integration](../../tests/integration/test_work_integration.py), [queries and permissions](../../tests/integration/test_task_queries.py), [workflow 14](../workflows/planning-and-work.md#14-projects-and-tasks).

## Oversight and compliance

### HU-08 — Review contracts and suppliers

As a contract manager or inspector, I want to record instruments, obligations, financial values, and measurements for periodic oversight.

- Instruments determine current contract value and validity.
- Measurements require independent review; performance reviews consolidate approved measurements, deductions, and acceptance recommendations.
- Supplier assessments also require review and support improvement tracking.

References: [contracts](../../governance/services/contracts.py), [oversight](../../governance/services/oversight.py), [tests](../../tests/integration/test_governance_oversight_indicators.py), [workflow 4](../workflows/governance.md#4-indicators-and-contract-performance-reviews).

### HU-09 — Assess risks, changes, and continuity

As a governance owner, I want to record risks, assess impact, and exercise continuity plans to support treatment decisions.

- Risk assessments retain their governing policy and analysis results.
- Changes reference GLPI, capture topology impact, and require decisions separate from request/assessment.
- Continuity plans and exercises record recovery objectives/results; editing approved plans requires renewed review.

References: [risks](../../governance/services/risks.py), [oversight](../../governance/services/oversight.py), [risk tests](../../tests/integration/test_risk_governance.py), [workflow 5](../workflows/governance.md#5-change-assessment-and-decisions), [workflow 6](../workflows/governance.md#6-continuity-and-supplier-assessments).

### HU-10 — Define the compliance baseline

As a compliance manager, I want to select controls and normative requirements for a versioned program baseline.

- SCF import requires validation and confirmation; catalog versions preserve imported data.
- Risk readers browse built-in SCF risk and threat catalogs and their original control ratings, even before controls are imported. Authorized risk editors link versioned references without changing the institutional assessment. New editions ship with application releases and preserve prior references.
- Baselines combine requirements, direct controls, applicable inheritance, owners, and readiness conditions.
- Activation freezes composition; changes require a new revision.

References: [programs](../../compliance/services/programs.py), [tests](../../tests/integration/test_compliance_baselines.py), [workflow 8](../workflows/compliance.md#8-compliance-programs-and-baselines).

### HU-11 — Execute control assessments

As a control executor, I want to record tests and evidence and submit a verifiable result for review.

- Campaigns use a baseline and generate eligible control assessments.
- Executors cannot approve their own assessments; return permits correction before approval.
- Approved partial/noncompliant results create findings. Evidence is private and requires authorized access.

References: [workflow](../../compliance/services/workflow.py), [evidence](../../compliance/services/evidence.py), [campaign tests](../../tests/integration/test_compliance_campaigns.py), [assessment tests](../../tests/integration/test_compliance_assessments.py), [workflow 9](../workflows/compliance.md#9-control-campaigns-and-assessments).

### HU-12 — Handle findings and external audits

As an audit-response owner, I want to record diligences, findings, actions, and responses to track deadlines and audit completion.

- Engagements group diligences and reports; findings originate from internal assessments or external reports.
- Responses support preparation, review, and recorded delivery; extensions retain request and decision.
- Findings preserve source observations and have no completion/closure lifecycle. Control assessments complete within campaigns; later assessments demonstrate change.
- Every finding creates or links central risks. Risk assessment and treatment belong to risk management.

References: [findings](../../compliance/services/findings.py), [diligences](../../compliance/services/diligences.py), [audit tests](../../tests/integration/test_compliance_external_audits.py), [report tests](../../tests/integration/test_compliance_reports.py), [workflow 10](../workflows/compliance.md#10-external-audits-diligences-findings-exceptions-and-reports).

## Publication and operations

### HU-13 — Publish with independent review

As an editor, I want another user to approve a prepared version before disclosing authorized content.

- Publishers cannot approve revisions they submitted.
- Approval creates immutable snapshots; withdrawal removes public exposure while preserving history.

References: [publication](../../governance/services/publication.py), [tests](../../tests/integration/test_publication.py), [workflow 7](../workflows/publication-jobs-integrations.md#7-editorial-publication).

### HU-14 — Integrate GLPI data

As an integration administrator, I want to synchronize inventory and suppliers between iGovManager and GLPI. Contracts are managed only in iGovManager.

- Connections define API version, direction, and interval; mappings preserve external/local identity.
- Webhooks require valid signatures/timestamps and deduplicate repeated deliveries.
- Supplier conflicts preserve baselines until explicit reconciliation. Tickets stay in GLPI.

References: [synchronization](../../integrations/sync.py), [tests](../../tests/integration/test_glpi_sync.py), [webhooks](../../tests/integration/test_webhook_glpi.py), [workflow 12](../workflows/publication-jobs-integrations.md#12-glpi-synchronization-and-webhooks).

### HU-15 — Import, export, and track processing

As an authorized user, I want to validate imports and request output files with traceable processing.

- Imports require validation and confirmation before application.
- Workers generate exports/reports; users can inspect status and errors.
- Jobs retain attempts and terminal failures; authorized operators can retry them.

References: [imports](../../governance/services/imports.py), [queue](../../core/jobs.py), [tests](../../tests/integration/test_import_export.py), [workflow 11](../workflows/publication-jobs-integrations.md#11-imports-exports-and-durable-jobs).

### HU-16 — Inspect audit trails

As an authorized auditor, I want to inspect events and evidence to verify authorship and operation order.

- Events record actor, action, and chained hashes; PostgreSQL protects against changes/deletion.
- Read access respects resource permissions. Auditor access does not authorize compliance management.

References: [audit](../../core/audit.py), [permissions](../../core/permissions.py), [tests](../../tests/audit/test_jobs_audit.py).
