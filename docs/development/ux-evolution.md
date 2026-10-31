# UX evolution — 2026-10-30

Baseline: `usabilidade-completa-20261030-r1`, inspected at
`fd8f7cfa2d30813c48da49e4f1823bc79a0f158a`. Preserve the original report and
screenshots. Technical inspection and automated journeys do not establish
first-time-user learnability.

## Functional preservation matrix

| Area | Personas | Preserved operations and states | Verification |
| --- | --- | --- | --- |
| Personal work | Manager, executor, reader | Mine, pools, following, managed, list/Kanban, saved filters, unit assignment, checklist/not applicable, comments, attachments and transitions | Manager assigns; executor resolves prerequisites and finishes; reader cannot write |
| Governance | Manager, decision maker, auditor | Direction, revisions, organization, decisions, supervision and history | Guidance uses current read/action grants and conveys no additional authority |
| IT planning | Manager, contributor, reader | Cycle, preparation, needs, plan, monitoring, approved/draft versions, revisions and publication | Phase links retain the selected revision; approved history remains intact |
| Risks | Manager, executor, external authority | Policy, program, assessment, treatment, referral, return, external decision and residual exposure | Technical results remain distinct from institutional acceptance |
| Compliance | Preparer, assessor, reviewer, auditor | Program, baseline, campaign, assessment, evidence, exception, external audit, finding and report | Independent review, scoped records and evidence remain required |
| Portfolio and projects | Project manager, team | Portfolio, program, traditional/agile projects, Gantt, typed dependencies/lag, backlog, sprint, team and custom fields | Existing editing, keyboard interactions and textual alternatives remain available |
| Processes and routines | Process owner, executor | Catalog, BPMN, instance, task, improvement, recurrence and occurrences | Guidance follows existing engine state rather than defining another workflow engine |
| Contracts and procurement | Manager, inspector, reviewer | Supplier, contract, instrument, obligation, monitoring, measurement, acceptance, catalog and reversal | Returned monitoring is corrected and independently approved; unit limits remain enforced |
| Management and finance | Budget, financial execution, payment, operations | Services, benefits, indicators/SLAs, change, continuity, performance, appropriation, commitment, recognition, payment and topology | Calculations, formal decisions and financial segregation do not change |
| Versions and releases | Preparer, approver, executor | Release, prerequisites, records and external executor | Preparation, approval and execution remain distinct |
| Operation and transparency | Editor, publisher, auditor, citizen | Source, draft, return, publication, portal, import, export, queue and audit | Source links require source read access; regenerated exports revalidate grants; jobs and downloaded bytes are verified |
| Administration | Administrator, access coordinator | Modules, menus, users, roles, segregation, units, API/MCP, integration, calendar and reference data | Administrative landing remains; guidance does not expose credentials or grant configuration access |

Across all areas, preserve existing URLs, authorized search, filters, comfortable
and compact density, light/dark themes, audit history and unit scope. Advanced
fields remain reachable. This change requires no database migration or breaking
REST/MCP change.

## Implementation contracts

- Export availability is derived from status, expiry and file presence. Expiry
  does not rewrite the persisted status/history. Regeneration is an authenticated
  HTML POST, reusing request admission limits and current resource export grants.
  Resolve the saved logical unit selection again; never copy the old row manifest.
  Reject an unavailable specific unit instead of broadening to all units. REST
  download expiry keeps its existing 410 response; browser downloads render a
  recovery page with the same status.
- Editorial visibility does not imply source visibility. Use each source domain's
  own read rules before exposing its internal URL. Public snapshots remain usable.
- Task completion readiness previews the same validator on a copy, without
  persistence. Confirmation still revalidates live state. Preserve process-specific
  gates, checklist not-applicable semantics and completion at the source module.
  A due date must not be relabeled as a deadline.
- Guidance is a disclosure after local navigation. Overview/help shortcuts reuse
  the final authorized command-palette destinations, including parent-module and
  configuration gates. Search terms enrich existing destinations only. Help links
  preserve analysis scope; planning links retain revision context.
- Gantt visual paths are decorative. Interactive hit targets retain their roles,
  names and keyboard handling. Saved and provisional dependencies also have a
  textual representation; provisional text disappears when the gesture ends.
- Reflow fixes wrap content and constrain flexible/grid children. Wide tables and
  diagrams retain their own scroll areas; document overflow is not globally hidden.

## Follow-up repairs

- The export list and detail share current download eligibility, including the
  resource module and the stored rows' current visibility. A completed file does
  not imply that its requester still has permission to download it. The server's
  download checks and the REST contract remain authoritative and unchanged.
- A fresh fictional testbed creates its own locally effective risk policy, authored
  by Bruno and independently approved by Diego through the existing service. It
  does not backdate the immutable policy created by a historical migration or
  relax `RiskPolicy.current()`. This removes dependence on the migration host's
  date when UTC and the organization's local day differ.
- The demo loader refuses an existing authored policy when there is no completion
  marker. An existing completed demo still follows its read-only verification
  path. Persistent updates must not reload or replace its policy or business data.

## Human and assistive-technology validation

Recruit eight participants: four beginners and four with institutional knowledge,
covering priority roles. Without directing their navigation, observe eligible tasks:
finish work, resolve a return, find the correct revision, perform an assessment and
obtain a report. Counterbalance equivalent before/after tasks. Record independent
completion, errors, requested help, time and confidence. Fix and retest recurring
blocking issues; do not invent scores or results.

Check the Gantt with a real screen reader on a compatible platform, in addition to
Axe, accessible-tree inspection, keyboard and three browser engines. Missing people
or equipment remain explicit pending validation, not an accessibility-conformance
claim.

## Evidence and deployment

Write new screenshots, persona/URL/action/result records, database/job checks,
file hashes, browser results and test logs to a new ignored artifact directory.
Do not overwrite prior evidence or include credentials, cookies or database dumps
in the shared report. Distinguish focused tests, the completed full-suite run,
rendered proof and publication to the persistent environment.

Persistent publication retains all database/media/configuration volumes and
credentials. Verify a restorable backup and fingerprints before replacement;
initialize with verification and asset collection only, without reseeding. Verify
HTTPS readiness, current served assets, authentication and audit after replacement.
