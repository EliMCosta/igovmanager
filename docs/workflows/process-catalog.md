# Implemented process coverage

The catalog is maintained in `governance/process_reference/catalog.json`. Catalog **2.0.0**, schema **2**, documents 54 built-in processes, 267 activities and 307 tasks across seven categories and 19 groups: 654 classification entries and 321 BPMN artifacts. Every activity, including a single-task activity, has an explicit task diagram.

The catalog covers governance and management work that an institution follows up. Platform mechanics (imports and exports, background jobs, GLPI synchronization and webhooks, configurable-flow administration and adoption of these references) are not documented as processes; their job handlers are listed as exclusions in the coverage inventory.

Browse [Platform workflows](/manage/portfolio/processes/reference/) from Portfolio → Processes. The compact overview opens activity diagrams; each task has a stable identifier, individual documentation, performer, human/automated type, trigger, inputs, results, prerequisites, completion evidence and authorized application destinations. Text links and breadcrumbs provide equivalent keyboard navigation. The institutional process owner and the documented task performer are separate responsibilities.

Catalog text is English source. `makemessages` extracts the displayed fields (`process_reference.display_strings()`) under the `process reference` context, and the screens translate them when rendering, so digests, frozen snapshots and adopted copies keep the source text. Translate new or changed catalog text in every `locale/*/LC_MESSAGES/django.po`; untranslated text is shown in English.

The independent [coverage inventory](../../governance/process_reference/coverage.json) maps business entry points, registered flow types, source-derived responsibility families, financial entry types and registered workflow handlers to canonical tasks and implementation evidence. Notification transport and internal helpers have explicit exclusion rationales. CI compares the inventory with the actual registries and source responsibilities, rather than accepting a minimum process count.

| Process | Documentation | Reviewed implementation |
| --- | --- | --- |
| GOVTIC-1.1.1 · Version and approve guiding documents | [Reference](/manage/portfolio/processes/reference/guiding-documents/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/guiding_documents.py](../../governance/services/guiding_documents.py) |
| GOVTIC-1.1.2 · Record and follow governance decisions | [Reference](/manage/portfolio/processes/reference/governance-decisions/) | [governance/management_views/strategy.py](../../governance/management_views/strategy.py) |
| GOVTIC-1.2.1 · Maintain portfolio catalogs and dependencies | [Reference](/manage/portfolio/processes/reference/catalog-topology/) | [governance/management_views/portfolio.py](../../governance/management_views/portfolio.py), [governance/services/topology.py](../../governance/services/topology.py), [governance/signals.py](../../governance/signals.py) |
| GOVTIC-1.2.2 · Assess and realize architecture transitions | [Reference](/manage/portfolio/processes/reference/architecture-transition/) | [governance/services/architecture.py](../../governance/services/architecture.py) |
| GOVTIC-2.1.1 · Approve the planning work plan | [Reference](/manage/portfolio/processes/reference/planning-foundation/) | [governance/services/planning.py](../../governance/services/planning.py) |
| GOVTIC-2.1.2 · Collect and prioritize planning needs | [Reference](/manage/portfolio/processes/reference/needs-inventory/) | [governance/services/planning.py](../../governance/services/planning.py) |
| GOVTIC-2.2.1 · Approve the IT strategic plan | [Reference](/manage/portfolio/processes/reference/strategic-plan/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/planning.py](../../governance/services/planning.py) |
| GOVTIC-2.2.2 · Approve the IT tactical plan | [Reference](/manage/portfolio/processes/reference/tactical-plan/) | [governance/services/planning.py](../../governance/services/planning.py) |
| GOVTIC-2.3.1 · Qualify needs and select solutions | [Reference](/manage/portfolio/processes/reference/demand-solutions/) | [governance/services/pdca.py](../../governance/services/pdca.py), [governance/services/planning.py](../../governance/services/planning.py), [governance/services/planning_assurance.py](../../governance/services/planning_assurance.py), [governance/services/planning_solutions.py](../../governance/services/planning_solutions.py), [governance/services/planning_value.py](../../governance/services/planning_value.py) |
| GOVTIC-2.3.2 · Assure proposals and resource commitments | [Reference](/manage/portfolio/processes/reference/planning-assurance/) | [governance/services/planning_assurance.py](../../governance/services/planning_assurance.py) |
| GOVTIC-2.3.3 · Coordinate portfolios and programs | [Reference](/manage/portfolio/processes/reference/portfolio-programs/) | [work/ppm_services.py](../../work/ppm_services.py) |
| GOVTIC-2.4.1 · Budget appropriations and movements | [Reference](/manage/portfolio/processes/reference/budget-appropriations/) | [governance/finance_models.py](../../governance/finance_models.py), [governance/management_views/finance.py](../../governance/management_views/finance.py), [governance/services/finance.py](../../governance/services/finance.py) |
| GOVTIC-2.4.2 · Financial commitment, recognition and payment | [Reference](/manage/portfolio/processes/reference/financial-ledger/) | [governance/models/contracts.py](../../governance/models/contracts.py), [governance/services/finance_imports.py](../../governance/services/finance_imports.py) |
| GOVTIC-2.4.3 · Financial forecasts and reporting | [Reference](/manage/portfolio/processes/reference/financial-reporting/) | [governance/finance_models.py](../../governance/finance_models.py), [governance/management_views/finance.py](../../governance/management_views/finance.py), [governance/services/finance.py](../../governance/services/finance.py) |
| GOVTIC-3.1.1 · Authorize and manage project delivery | [Reference](/manage/portfolio/processes/reference/project-delivery/) | [governance/services/pdca.py](../../governance/services/pdca.py), [work/services.py](../../work/services.py) |
| GOVTIC-3.1.2 · Assign and execute tasks | [Reference](/manage/portfolio/processes/reference/task-execution/) | [work/jobs.py](../../work/jobs.py), [work/reconciliation.py](../../work/reconciliation.py), [work/services.py](../../work/services.py), [work/task_workflow.py](../../work/task_workflow.py) |
| GOVTIC-3.1.3 · Plan and review Scrum delivery | [Reference](/manage/portfolio/processes/reference/scrum-delivery/) | [work/scrum_services.py](../../work/scrum_services.py) |
| GOVTIC-3.1.4 · Simulate and baseline project schedules | [Reference](/manage/portfolio/processes/reference/project-scheduling/) | [work/gantt_services.py](../../work/gantt_services.py), [work/project_services.py](../../work/project_services.py) |
| GOVTIC-3.1.6 · Decide project change requests | [Reference](/manage/portfolio/processes/reference/project-changes/) | [work/project_services.py](../../work/project_services.py) |
| GOVTIC-3.1.7 · Recurring work and routine lifecycle | [Reference](/manage/portfolio/processes/reference/routine-lifecycle/) | [work/jobs.py](../../work/jobs.py), [work/routines.py](../../work/routines.py), [work/services.py](../../work/services.py) |
| GOVTIC-3.2.1 · Govern service practices and policies | [Reference](/manage/portfolio/processes/reference/service-practices/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/service_management.py](../../governance/services/service_management.py) |
| GOVTIC-3.2.2 · Evaluate service-level evidence | [Reference](/manage/portfolio/processes/reference/service-levels/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/oversight.py](../../governance/services/oversight.py), [governance/services/service_management.py](../../governance/services/service_management.py), [governance/services/service_outcomes.py](../../governance/services/service_outcomes.py), [integrations/operations.py](../../integrations/operations.py) |
| GOVTIC-3.2.3 · Accept operational handover | [Reference](/manage/portfolio/processes/reference/service-handover/) | [governance/services/planning_assurance.py](../../governance/services/planning_assurance.py) |
| GOVTIC-3.2.4 · Detect and reconcile configuration drift | [Reference](/manage/portfolio/processes/reference/configuration-verification/) | [governance/services/service_management.py](../../governance/services/service_management.py) |
| GOVTIC-3.3.1 · Assess and authorize changes | [Reference](/manage/portfolio/processes/reference/change-control/) | [governance/services/oversight.py](../../governance/services/oversight.py), [governance/services/service_management.py](../../governance/services/service_management.py) |
| GOVTIC-3.3.2 · Approve and accept release delivery | [Reference](/manage/portfolio/processes/reference/release-delivery/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/release_activation.py](../../governance/services/release_activation.py), [governance/services/releases.py](../../governance/services/releases.py), [integrations/release_transport.py](../../integrations/release_transport.py) |
| GOVTIC-4.1.1 · Import and publish acquisition catalogs | [Reference](/manage/portfolio/processes/reference/acquisition-catalogs/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/acquisitions.py](../../governance/services/acquisitions.py) |
| GOVTIC-4.1.2 · Record acquisition supply and consumption | [Reference](/manage/portfolio/processes/reference/acquisition-execution/) | [governance/services/acquisition_execution.py](../../governance/services/acquisition_execution.py) |
| GOVTIC-4.1.3 · Procurement and configured delivery flow | [Reference](/manage/portfolio/processes/reference/procurement-flow/) | [governance/services/planning_value.py](../../governance/services/planning_value.py), [work/flows.py](../../work/flows.py), [work/services.py](../../work/services.py) |
| GOVTIC-4.2.1 · Maintain contracts and obligations | [Reference](/manage/portfolio/processes/reference/contract-administration/) | [governance/management_views/contracts.py](../../governance/management_views/contracts.py), [governance/services/contracts.py](../../governance/services/contracts.py) |
| GOVTIC-4.2.2 · Approve contract execution monitoring | [Reference](/manage/portfolio/processes/reference/contract-review/) | [governance/services/oversight.py](../../governance/services/oversight.py) |
| GOVTIC-4.2.3 · Assess supplier performance | [Reference](/manage/portfolio/processes/reference/supplier-evaluation/) | [governance/services/oversight.py](../../governance/services/oversight.py) |
| GOVTIC-4.2.4 · Contract renewal and configured flow | [Reference](/manage/portfolio/processes/reference/contract-renewal/) | [governance/flow_types.py](../../governance/flow_types.py), [governance/jobs.py](../../governance/jobs.py), [work/flows.py](../../work/flows.py), [work/jobs.py](../../work/jobs.py), [work/services.py](../../work/services.py) |
| GOVTIC-5.1.1 · Assess and respond to institutional risks | [Reference](/manage/portfolio/processes/reference/risk-assessment/) | [governance/jobs.py](../../governance/jobs.py), [governance/management_views/risks.py](../../governance/management_views/risks.py), [governance/services/risks.py](../../governance/services/risks.py) |
| GOVTIC-5.1.2 · Coordinate risk treatment and escalation | [Reference](/manage/portfolio/processes/reference/risk-treatment/) | [governance/services/institutional_risks.py](../../governance/services/institutional_risks.py) |
| GOVTIC-5.2.1 · Activate compliance program baselines | [Reference](/manage/portfolio/processes/reference/compliance-baseline/) | [compliance/services/programs.py](../../compliance/services/programs.py) |
| GOVTIC-5.2.2 · Execute and review control assessments | [Reference](/manage/portfolio/processes/reference/control-assessment/) | [compliance/jobs.py](../../compliance/jobs.py), [compliance/services/workflow.py](../../compliance/services/workflow.py) |
| GOVTIC-5.2.3 · Decide control exceptions | [Reference](/manage/portfolio/processes/reference/control-exception/) | [compliance/services/workflow.py](../../compliance/services/workflow.py) |
| GOVTIC-5.2.4 · Generate assurance and risk reports | [Reference](/manage/portfolio/processes/reference/compliance-reports/) | [compliance/jobs.py](../../compliance/jobs.py), [compliance/services/reports.py](../../compliance/services/reports.py), [governance/jobs.py](../../governance/jobs.py), [governance/services/grc_reports.py](../../governance/services/grc_reports.py) |
| GOVTIC-5.2.5 · Control-test procedure review | [Reference](/manage/portfolio/processes/reference/control-test-procedures/) | [compliance/services/procedures.py](../../compliance/services/procedures.py) |
| GOVTIC-5.3.1 · Respond to audit diligences | [Reference](/manage/portfolio/processes/reference/audit-diligence/) | [compliance/services/diligences.py](../../compliance/services/diligences.py) |
| GOVTIC-5.3.2 · Coordinate findings and formal responses | [Reference](/manage/portfolio/processes/reference/finding-response/) | [compliance/services/findings.py](../../compliance/services/findings.py) |
| GOVTIC-5.3.3 · Finding disposition and control adjustment | [Reference](/manage/portfolio/processes/reference/finding-dispositions/) | [compliance/services/dispositions.py](../../compliance/services/dispositions.py) |
| GOVTIC-5.4.1 · Approve continuity plans | [Reference](/manage/portfolio/processes/reference/continuity-plans/) | [governance/services/oversight.py](../../governance/services/oversight.py) |
| GOVTIC-5.4.2 · Execute and evaluate continuity exercises | [Reference](/manage/portfolio/processes/reference/continuity-exercises/) | [governance/services/oversight.py](../../governance/services/oversight.py), [governance/services/service_management.py](../../governance/services/service_management.py) |
| GOVTIC-6.1.1 · Record and approve indicator measurements | [Reference](/manage/portfolio/processes/reference/measurement-approval/) | [governance/services/oversight.py](../../governance/services/oversight.py), [governance/services/process_monitoring.py](../../governance/services/process_monitoring.py) |
| GOVTIC-6.1.2 · Approve planning monitoring and management reviews | [Reference](/manage/portfolio/processes/reference/planning-monitoring/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/pdca.py](../../governance/services/pdca.py), [governance/services/planning.py](../../governance/services/planning.py) |
| GOVTIC-6.1.3 · Decide urgent execution authorizations | [Reference](/manage/portfolio/processes/reference/execution-authorization/) | [governance/services/pdca.py](../../governance/services/pdca.py) |
| GOVTIC-6.1.4 · Execution-monitoring maintenance | [Reference](/manage/portfolio/processes/reference/execution-monitoring-maintenance/) | [governance/jobs.py](../../governance/jobs.py), [governance/services/process_execution.py](../../governance/services/process_execution.py) |
| GOVTIC-6.2.1 · Analyze, redesign and improve processes | [Reference](/manage/portfolio/processes/reference/process-improvement/) | [governance/services/bpm.py](../../governance/services/bpm.py) |
| GOVTIC-6.2.2 · Verify service improvements and capability | [Reference](/manage/portfolio/processes/reference/service-improvement/) | [governance/services/service_management.py](../../governance/services/service_management.py), [governance/services/service_outcomes.py](../../governance/services/service_outcomes.py) |
| GOVTIC-7.1.1 · Publish institutional information | [Reference](/manage/portfolio/processes/reference/publication/) | [governance/services/publication.py](../../governance/services/publication.py) |
| GOVTIC-7.1.2 · Inspect and verify audit evidence | [Reference](/manage/portfolio/processes/reference/audit-inspection/) | [core/audit.py](../../core/audit.py), [core/management/commands/verify_audit.py](../../core/management/commands/verify_audit.py) |
| GOVTIC-7.2.1 · Administer units, roles and access | [Reference](/manage/portfolio/processes/reference/identity-access/) | [core/access_control.py](../../core/access_control.py), [core/mfa.py](../../core/mfa.py), [core/permissions.py](../../core/permissions.py), [governance/management_views/settings.py](../../governance/management_views/settings.py) |
## Task semantics and compatibility

A task is a meaningful operation by an identifiable actor with an identifiable result. Assignment, claiming, preparation, independent approval and automated processing are separate where their responsibility differs. Validation and locking details remain controls of the real operation. Activity `nodes` reference canonical tasks using `task_key`; explicit `flows` express decisions, returns, cancellation, optional work and dependencies. No runtime component guesses a task sequence from classification order.

Process and activity identities and overview element identifiers remain stable for execution-monitoring overlays. Unchanged task identities are preserved. Replaced composite tasks have legacy-reference redirects to their activity and replacement tasks; classification codes are appended, never reassigned to different work. The compatibility fixture records the 1.3 identities.

New adoptions store schema-2 documentation in existing JSON fields. Existing snapshots, local edits, approvals and running flow steps are preserved; no database migration or REST contract change is needed. Links in adopted outlines follow authorized descendants of that managed hierarchy and their frozen snapshots. A missing or inaccessible descendant remains frozen text, with no fallback to current content. **View current platform reference** is the explicit route to newer documentation. Legacy snapshots without the new fields remain readable.

## Configurable template diagrams

The existing template detail page diagrams saved step codes, titles, descriptions, actors, durations and predecessor relationships. Parallel gateways express multiple prerequisites and independent branches. Display order does not invent dependencies. Empty configurations retain their textual empty state. Starting a run remains the domain service's action; template edits never rewrite its frozen steps.

Registered flow types declare their built-in reference through `reference_process_key`. References link matching templates; managed processes link only templates explicitly associated with them. Reading templates requires the existing **global `settings.flows.read`** permission. Editing, duplication and calendar changes retain their existing update permission; no role receives new grants.

`frontend/process-diagram-builder.js` is shared by offline generation and the browser bundle. The browser creates BPMN in memory and displays it with the read-only viewer. Web requests start no Node subprocess. Zoom and BPMN/SVG exports remain available, and saved steps, responsibilities and dependencies remain readable when JavaScript fails.

## Maintaining the catalog

1. Review the business operation and its source service. Update the independent coverage inventory for new workflows, registered flow types, source-task families and job handlers; justify exclusions individually.
2. Author task instructions, responsible actor, type, trigger, inputs, outputs, prerequisites, evidence, destinations and precise implementation references. Keep task content canonical. Aggregate activity descriptions and process source-review inventories are derived from tasks; diagram labels resolve their canonical entries.
3. Update explicit activity and overview graphs, preserving existing IDs. Use labeled decisions, justified return paths and parallel gateways where appropriate. Keep internal validation in instructions and controls. Increment the catalog version and update counts and this guide together.
4. Run `node frontend/build-process-diagrams.mjs --screenshots`. The shared graph builder writes BPMN XML and DI, then bpmn-js imports and renders every overview and activity artifact, rejecting import warnings. Inspect layouts in `artifacts/tests/process-reference/diagrams/`. Run `npm run build` after frontend changes.
5. Run `.venv/bin/python -m pytest tests/unit/test_process_reference_contract.py tests/integration/test_process_reference.py tests/integration/test_flows.py -n0` and affected domain suites. Test adoption and concurrent operations with disposable PostgreSQL using `tests.settings.postgres`. Run `.venv/bin/python -m pytest tests/acceptance/test_process_reference.py --run-browser -n0` for responsive, keyboard, accessibility, export and script-failure checks.
6. Only after semantic comparison, record source fingerprints using `.venv/bin/python -m tests.support.process_reference --record PROCESS_KEY [PROCESS_KEY ...]`. Fingerprints hash Python ASTs, including the current contract process, and never refresh as a side effect of BPMN generation. A hash is a review trigger, not evidence of behavioral equivalence.

Canonical process content is English; new interface controls are translated into Portuguese and Spanish. Domain services continue to own execution and authorization.

## Validation of 2.0.0

Validated on 2026-10-01. The process-reference, flow and browser suite passed 759 checks. The affected domain suite passed 612 checks. Disposable PostgreSQL passed 47 adoption/flow checks and a subsequent four-check adoption, concurrency and frozen/legacy navigation recheck. These runs overlap and their counts are not additive.

All 353 BPMN artifacts imported without viewer warnings, rendered to SVG/PNG and received layout review. After separating incoming and outgoing task connections, the final diagram and browser run passed 711 checks. Browser coverage includes desktop/mobile drill-down, keyboard navigation, accessibility, BPMN/SVG exports, escaped template labels and JavaScript-failure fallback. Screenshots and layout review sheets are retained under `artifacts/tests/process-reference/`.

Source fingerprints, English content and Portuguese/Spanish controls passed validation. Asset compilation, Ruff and whitespace checks passed. Django detected no required database migration; application databases were not migrated.

## Changes in 2.0.0

- All 50 previous processes now include task-specific documentation and explicit activity graphs. New references cover routines, flow administration, procurement and renewal, appropriations, financial entries and reporting, procedure review, finding dispositions and execution-monitoring maintenance.
- Assignment versus claiming, plan preparation versus independent decisions, version approval and automated release results are documented separately. Routine pauses and generation, ledger ordering and reversals, and independent procedure review have semantic regression coverage.
- Withdrawal, retirement, exception revocation, supplier-action completion and risk-policy preparation/approval have their own responsible actors, results and task diagrams.
- Overview drill-down, single-task diagrams, template diagrams and frozen-documentation navigation use stable identities and authorized links.

## Alignment changes in 1.2.0

- Plans are named IT strategic plan and IT tactical plan (one per managerial unit in separate-plan cycles). Project-level OKRs and their activity were removed; key results exist only on IT strategic objectives.
- Tactical plan preparation defines tactical objectives (KPIs/KRIs, goals, programs) under the strategic objectives, then operational objectives with KPIs, goals and actions. The strategic plan keeps key results, strategic goals and macro actions. Monitoring recomputes tactical and operational progress from their KPIs.

## Alignment changes in 1.1.1

- Service observations retain source evidence while compatible intervals contribute to a duration-weighted draft; reviewed or conflicting measurements require reconciliation. Coverage completeness uses exact durations.
- Contract export downloads recheck current access to the exported records and their original units.
- Tasks, governance risks and compliance findings can also be exported (CSV, XLSX, PDF) from their lists with the current search filters. Each needs the export action of its capability, and the download is refused unless every exported row is still within the downloader's export scope. Contract exports also carry committed, recognized, paid and available amounts.
- Organizational analysis filters were compared with the existing governance, contract, access and job workflows before refreshing their review attestations.

## Alignment changes in 1.1.0

- IT strategic and tactical plans now distinguish committee appraisal, final approval and reuse of proven equivalent decisions. Planning rules distinguish internal approval from recording external decisions; campaign closure precedes scoring.
- Project completion includes charter checks. Architecture capture requires verified records. Service observations require an approved agreement, while release execution evidence follows its own path.
- Releases distinguish functional acceptance, external activation, automatic completion and explicit closure of failed or rolled-back outcomes.
- Periodic GRC reports require independent snapshot review; formal audit responses apply only to external findings. Assessment reassignment and continuity review-required outcomes reflect current services.
- BPM adoption belongs to the process owner and effectiveness verification to an independent reviewer. Individual measurement review excludes values governed by a planning monitoring period. Optional treatment referrals, tasks, baselines and objective carry-forward have explicit bypasses.
- GLPI diagrams include configured operational projections and signed request routing, preserving the distinction between external operational records and local change approval.

## Adoption and monitoring

The catalog is packaged with the application and requires no seed command or external documentation server. The `reference_key`, `reference_version` and `reference_snapshot` fields on managed processes record optional provenance; migrations do not populate institutional records.

Adoption creates the selected process and its activity/task descendants and reuses or creates classification ancestors in one unit. Ownership and next review are chosen at adoption. The frozen reference copy is preserved across later software updates and local process edits. A conflicting code aborts the whole adoption, and repeated adoption returns the existing managed process.

Configure institutional indicator targets using Add indicator, record evidence and submit measurements for independent review. Monitoring uses approved measurements. The catalog provides measurement definitions and data sources; it does not fabricate process measurements. For the platform workflows listed in [process execution monitoring](process-execution-monitoring.md), observed executions can prepare a **draft** measurement that still goes through independent review.

Starting an improvement copies the adopted BPMN into an AS IS draft when no baseline exists. Normal independent model approval and readiness rules apply. Adopted reference documentation is not an institutional approval or executable workflow.

Canonical content is English. Interface controls follow the existing English, Portuguese and Spanish localization conventions.
