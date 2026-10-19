# Platform workflows

[Documentation index](../README.md) · [User stories](../architecture/user-stories.md) · [Data flow](../architecture/data-flow.md)

The in-platform [process reference catalog](/manage/portfolio/processes/reference/) provides BPMN diagrams and adoptable process documentation. See the [coverage and maintenance guide](process-catalog.md) for its implementation references.

Read governance before planning/work, then assurance and platform workflows relevant to your change. Existing numbered headings remain stable for cross-references.

| Guide | Workflows |
| --- | --- |
| [Organizational analysis](organizational-analysis.md) | URL scopes, institutional context, personal responsibilities and exports |
| [Governance](governance.md) | 1. Catalogs/topology; 2. Guiding documents; 3. Objectives, risks, decisions; 4. Indicators/contracts; 5. Changes; 6. Continuity/suppliers |
| [Budget and finance](budget-and-finance.md) | Appropriations and movements, the ledger with expenses without a contract, accrual and cash projections, carried-over commitments, CSV import |
| [Planning and work](planning-and-work.md) | 13. IT strategic and tactical plans; 14. Projects/tasks; execution authorization and management review |
| [Flexible execution](flexible-execution.md) | Action alignment, standalone activities, routines and recovery |
| [Executable processes](executable-processes.md) | Modeling an executable TO BE, element codes, values and expressions, performers, process tasks, triggers, start forms and record events, service actions, requests, test runs, operating instances, who sees their data, retention and monitoring |
| [Process execution monitoring](process-execution-monitoring.md) | Observed executions of platform workflows, collection guarantees, operational measures, draft institutional measurements |
| [Flows of records](record-flows.md) | Built-in processes of procurements and contract renewals, institutional calendar, task generation, projection and latest start; registering new kinds of record |
| [Compliance](compliance.md) | 8. Programs/baselines; 9. Campaigns/assessments; 10. Audits, findings, exceptions, reports |
| [Publication, jobs, and integrations](publication-jobs-integrations.md) | 7. Publication; 11. Imports/exports/jobs; 12. GLPI synchronization/webhooks |

Diagrams summarize behavior; services and constraints enforce it. Read permissions, unit scope, actor segregation, and revision preconditions alongside transitions. Logical dependency arrows need not be database foreign keys. Concurrency and immutable-record guarantees require PostgreSQL verification.
