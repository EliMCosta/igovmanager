# Production gap map: Tasks, Projects, Services, Products

Date: 2026-09-24. Branch `dev` at `2851202`. Read-only audit: no application code was changed.

## Summary

The code paths are mostly complete. Routes, the API, module gating, audit, attachments, translations and migrations are in good shape. Three kinds of problem stop these four features from being used in production:

1. **Access and bootstrap.** Out of the box, no built-in business role can create or manage tasks, projects, programs/portfolios or products. Project activation also depends on Planning and the Products/Services catalog, and there is no supported way to exempt legacy projects.
2. **Scale.** Access filtering, dependency loading and PPM/API serializers scan whole tables or run per-row queries. One site-wide advisory lock serializes every task and project write. SQLite tests hide both problems.
3. **Lifecycle rules.** Service/product lifecycle and unit changes have no transition rules, so records become stranded or inconsistent.

## Checks run

| Check | Result |
| --- | --- |
| `makemigrations --check --dry-run` (sqlite test settings) | No changes |
| `manage.py check` / `check --deploy` (prod-like env) | 0 issues |
| Focused tests: task queries/regressions/personal, F008/F014 regressions, project configuration/approaches, Gantt editor + dependency types, PPM, portfolio, service management, catalog versions | All pass |
| Job handlers vs. enqueued job types | 29/29 matched |
| **Not run** | Full suite, Playwright acceptance, PostgreSQL, SMTP, real deployment |

Status labels: **Confirmed** means verified in code or at runtime; **Suspected** means inferred from reading the code and not reproduced.

## Resolution (2026-09-24, `dev` after `2851202`)

Decisions taken: D1 built-in roles; D2 planning gates only while the Planning module is enabled; D3 products are an internal catalog (no publication, agreements or GLPI sync); D4 no real data exists, so B4 needs only a guard and docs. The findings below are kept as audited.

| ID | Status | Commit(s) |
| --- | --- | --- |
| B1 | Fixed: protected `PROJECT_MANAGER`, task participation for business roles, products for `SERVICE_ARCHITECT` and VIEWER, go-live access docs | `ba08ccd` |
| B2 | Fixed: PDCA gates apply only while Planning is enabled; activation checklist in the UI | `a9f531a` |
| B3 | Fixed: adapter for all GRC pending source types | `83d1baa` |
| B4 | Fixed: `upgrade` refuses pre-consolidation databases; releases, deployment and acceptance docs | `66c3403` |
| T-H1 | Fixed: task access decided in SQL | `010611d` |
| T-H2 | Fixed: sync failures no longer roll back the source save; partial runs load only their keys; the indicator query is planned once | `2da5a58`, `b8bd2c3` |
| T-H3 | Fixed | `70b6390` |
| P-H1 | Partly: the Gantt editor payload is built after commit. The global lock stays, by measurement: under 4 board moves and 4 source saves every wait is on it, but bypassing it for source saves moved the wait to the global audit-chain lock and lowered throughput (208 → 188 operations in 20 s). Per-project locks pay off only after the audit chain stops serializing writes. | `863cb4a` |
| P-H2 | Fixed: component walk and cycle check expand one level per indexed query | `9568c9c` |
| P-H3 | Fixed | `0a3b0c0` |
| P-H4 | Fixed: PPM views load facts for the shown projects; partial loads keep cross-page edges | `bc045b0` |
| P-H5 | Fixed: light list serializer, schedule rollups annotated | `deb1d84` |
| S-H1–S-H4 | Fixed | `838c56b`, `5c61ff7`, `17670df` |
| S-H5 | Fixed | `26f0fa1` |
| PR-H1 | Decided D3: internal catalog, documented; detail links services, shows risks and continuity | `49f32fb` |
| I-H1 | Fixed | `3d673be` |
| M1, M3 | Fixed; the task page assignment picker got its search wrapper in a follow-up | `70b6390`, `342e9d2`, `11eb402` |
| M2, M5 | Fixed | `9b39537` |
| M4 | Fixed: API list rows load as one batch | `1270003` |
| M6 | Not reproduced: the regression test for restricted planning revisions passes without changes | `eabe585` |
| M7 | Partly: package auto-close saves with activity. Schedule apply still writes project dates and rollups with `update()`, which is audited and validated by the simulation, but skips `full_clean`. | `420364b`, `d79485a` (PostgreSQL row lock) |
| M8, M11 | Fixed | `420364b` |
| M9 | Partly: drafts no longer expire at midnight. Calendar stepping and whole-graph recompute did not show in profiles of the seeded Gantt pages; left as is. | `34a8abf` |
| M10 | Partly: moves save only changed cards. `tasks_in` skipped: the Scrum backlog renders in 30 ms / 17 queries on the seed. | `34a8abf` |
| M12, M13 | Fixed | `205b68b`, `cdf9fbe` |
| M14, M16 | Fixed | `17670df` |
| M15 | Fixed | `5c61ff7` |
| M17 | Fixed: version summaries and agreement coverage load per page | `80504c9` |
| M18 | Fixed | `358f6d9` |
| M19 | Partly: loopback SMTP rejected, dead-job alert fires on new deaths only. Job/notification purge not added; add it when table growth is measured. | `358f6d9` |
| M20 | Fixed: asset-drift check and optional acceptance run. The `migration` marker already selected `tests/migrations` (applied in `tests/conftest.py`). No CI host yet. | `376f73f` |
| Low | Fixed: attachment label, assignment reasons, WAITING/BLOCKED reasons, pool policy scope, `source_type` index, sprint rules, JS translations, translated-text digests, completion prompt, service governance gate, inactive owners, slug race, msgids, 404 scoping, "· Meta", S3 CA overlay and check, Python 3.13 pin, `bootstrap_admin` docs, `RELEASE_*` forwarding, job error location in observability docs. Open: attachment orphan on rollback, notification titles in the recipient's language, Mon–Fri calendars, one query per release stage, PPM code collision 500, API unit filter, service import/export. | `5edb406`, `82dd08a`, `420364b`, `8613db7`, `34a8abf`, `49f32fb`, `3f3da1f`, `16fd257`, `ba08ccd` |

### Performance, before and after

In-process benchmark on PostgreSQL 15 over the same seed: 11,447 tasks (472 source-managed, 500 pool), 40 cross-project dependencies, 2 portfolios and 10 programs, 5 Scrum projects. Median of 5–7 runs; writes roll back. Reproduce with `python -m tests.performance.query_benchmark`.

| Scenario | Before ms | After ms | Before queries | After queries |
| --- | ---: | ---: | ---: | ---: |
| Task access filter, global / scoped / reader | 488 / 1,568 / 1,539 | 64 / 37 / 34 | 501 / 969 / 1,194 | 6 / 6 / 7 |
| Task list, global / scoped / pools | 120 / 922 / 1,104 | 110 / 97 / 79 | 26 / 33 / 144 | 28 / 30 / 27 |
| Task API, global / scoped | 120 / 1,156 | 103 / 114 | 16 / 266 | 19 / 43 |
| Board move, global / scoped | 744 / 1,645 | 53 / 59 | 620 / 1,089 | 123 / 125 |
| Cross-project transition | 57 | 60 | 118 | 121 |
| Governance source save | 243 | 113 | 50 | 49 |
| Project API list | 2,506 | 515 | 1,306 | 46 |
| Project list, global / scoped | 197 / 680 | 200 / 203 | 41 / 68 | 46 / 70 |
| PPM portfolio page | 223 | 124 | 35 | 37 |
| Service API list | 400 | 18 | 108 | 10 |
| Gantt page / Gantt data API | 287 / 215 | 286 / 229 | 40 / 31 | 45 / 38 |

Tradeoffs: the task API adds a fixed batch of about 3 queries for small global pages. The Gantt pages were not changed: their time is per-row permission and transition checks plus model loading for a 735-task component, not SQL. The project API list no longer returns `tasks`, `outcomes` and `release_summary` (read them from the detail; see the [API reference](../reference/api.md)).

---

## Blockers

| ID | Area | Finding | Evidence | Fix direction |
| --- | --- | --- | --- | --- |
| B1 | Tasks, Projects, Products | **No built-in role grants `management.tasks`, `portfolio.projects`, `portfolio.programs`, `portfolio.management_portfolios` or `portfolio.products` management.** VIEWER gets read access, except products, which it can't read either. ADMIN is excluded from business data. The tests assert this design (`tests/integration/test_work.py:30`), but no documentation says a custom role is required. Confirmed. | `core/access_control.py:170-185` (VIEWER excludes `PRODUCTS_MANAGE`), `:186-300` (no role lists these capabilities); `core/permissions.py:273` | Decide between adding protected roles (e.g. `PROJECT_MANAGER`, and `PRODUCTS_MANAGE` on `SERVICE_ARCHITECT`) and a mandatory go-live step that creates custom roles. Either way, document it in `docs/operations/deployment.md`. |
| B2 | Projects | **Projects can't be activated without approved planning and a populated catalog.** A `pre_save` signal calls `pdca.require_project`, which needs a linked `PlanningAction` in its date window plus an approved plan or urgent authorization. `require_portfolio_ready` also needs at least one product or service with an active owner. `legacy_unplanned` is `editable=False`, nothing sets it, and the activation signal ignores it (only task start honours it). Confirmed. | `governance/signals.py:320-326`, `governance/services/pdca.py:314`, `work/project_configuration.py:137-151`, `work/models.py:152`, `work/services.py:966` | Honour `legacy_unplanned` in the signal and add an audited admin action or command to set it. Document the prerequisites in workflows §14. |
| B3 | Tasks | **GRC pool tasks are invisible.** BPM process-review tasks and compliance exception-decision tasks have no assignee and a `source_type` with no registered adapter. The fallback allows only the assignee or participants, so nobody can see, claim or be alerted about them. Confirmed at runtime: `get_adapter('compliance.controlexception') is None`. | `governance/services/bpm.py:809`, `compliance/services/workflow.py:703`, `work/adapters.py:65-74` | Register an adapter for these source types that delegates to the owning module's view and claim rule. Add a test that asserts visibility, not just that the row exists. |
| B4 | Infra | **The consolidated migrations (`005c345`) can't upgrade an existing database.** Names are reused with new content and there is no `replaces`. Running `migrate` gives `InconsistentMigrationHistory`, and `--fake-initial` does not help. The data migrations for notification/task links, backlog unification and schedule preservation are gone. This only blocks if a pilot or staging database with real data exists. Confirmed. | `deploy/operations.py:534`, `docs/operations/releases.md:53`, `deployment.md:21` | Make `operations.upgrade` refuse early when old-history rows are present, and document "fresh install or export/import". |

## High

### Tasks
| ID | Finding | Evidence | Fix direction |
| --- | --- | --- | --- |
| T-H1 | The access filter runs per-task Python checks over unbounded sets: all source-managed tasks including closed history, or all unassigned open tasks. Each check costs several queries. `task_list` runs it twice, the API and `move_task` run it again, and performance seeds only create manual tasks. Confirmed. | `work/permissions.py:318-325, 380-390`, `work/views.py:618-623`, `work/board_views.py:84` | SQL `Exists` subquery per source type; restrict the counters to open tasks. |
| T-H2 | Source→task reconciliation runs synchronously inside every save on 26 source models. It takes the global lock, loads all governance/compliance tasks, and any sync error rolls back the business save. Confirmed. | `work/signals.py:96-146`, `work/reconciliation.py:61` | Look up by `source_key`; defer with `on_commit` or a job. |
| T-H3 | If any key fails, reconciliation returns before closing stale tasks. The job then goes DEAD, and this repeats every day. Confirmed. | `work/reconciliation.py:176-177, 327-328`, `work/jobs.py:14` | Close stale tasks for the keys that succeeded and log the failing key. |

### Projects
| ID | Finding | Evidence | Fix direction |
| --- | --- | --- | --- |
| P-H1 | One Postgres advisory lock (key 734821057) serializes every task, kanban, OKR, Scrum, PPM and catalog write across the site. Gantt apply holds it while it builds the response. SQLite makes it a no-op. Confirmed. | `work/project_services.py:48-52`, `work/models.py:792`, `work/gantt_services.py:780` | Lock per connected project group (sorted ids); build responses after commit. |
| P-H2 | `connected_projects` and the cycle check load the whole `TaskDependency` table on every Gantt page and every task status change (through `mark_schedule_dirty`), and 2–4 times per apply. Confirmed. | `work/project_services.py:224, 609-621` | Recursive CTE from the starting project, or a stored component id. |
| P-H3 | Closing a project that has cross-project links freezes scheduling in the linked projects. `review_mutation` rejects any change, including unlinking. No test covers this. Confirmed. | `work/scheduling.py:120-123` | Treat closed projects as fixed anchors and always allow unlinking, or block closure while external links exist. |
| P-H4 | The PPM dashboard, executive summary, associations, consolidated Gantt and detail views load every visible project's task facts, and only then paginate. Confirmed. | `work/ppm_queries.py:569`, `work/ppm_api.py:477,502,563,604`, `work/ppm_views.py:407` | `defer_task_facts=True`; load facts only for the page's ids. |
| P-H5 | The project API list prefetches every task. Per row it recomputes forecast, progress, outcomes and releases, and runs `can_view_project_detail` up to five times, so a page costs roughly projects × tasks queries. Confirmed. | `work/api.py:98`, `work/serializers.py:166-300` | Annotate the aggregates, precompute visibility, and use a light list serializer. |

### Services
| ID | Finding | Evidence | Fix direction |
| --- | --- | --- | --- |
| S-H1 | Changing a service's unit strands its dependents. Agreements, benefits, improvements, indicators, continuity plans and operational rules keep the old unit and can no longer be edited. An approved `ChangePolicy` from the old unit still authorises changes. Confirmed. | `governance/service_management_models.py:24-46`, `governance/models.py:6417, 7404`, `governance/release_signals.py:76` | Block unit changes while dependents exist, or move everything in one transaction. |
| S-H2 | The service detail page renders `service.indicators.all` and `service.continuity_plans.all` without a permission filter; the product page filters them. Confirmed. | `templates/management/service_detail.html:44-45` vs `governance/management_views/portfolio.py:125-126` | Pass scoped querysets. |
| S-H3 | Lifecycle is a free `<select>` (API uses `fields="__all__"`). A service can go RETIRED with live agreements, rules or dependents, then straight back to ACTIVE, and RETIRED items can still be selected in new links. Confirmed. | `governance/forms.py:795-834`; no guard in `governance/services/` | Small transition function with retirement preconditions and a required reason; filter pickers by lifecycle. |
| S-H4 | The public portal ignores lifecycle. PLANNED services can be published, and RETIRED ones stay public. Confirmed. | `governance/services/publication.py:382-400` | Allow publishing only ACTIVE services; flag or withdraw the publication on retirement. |
| S-H5 | One GLPI ticket whose period falls outside the agreement's validity raises in `ingest_observation` and aborts the connection's sync. The same ticket fails again on every run. Suspected. | `integrations/operations.py:77, 200`, `governance/services/service_management.py:382-387`, `integrations/jobs.py:68-82` | Handle errors per record in `import_record`; check the owner's indicator permission when the rule is configured. |

### Products
| ID | Finding | Evidence | Fix direction |
| --- | --- | --- | --- |
| PR-H1 | Products lack features services have. They can't be published (not in `PublicationResource`), they have no agreements, benefits or improvements, they aren't synced from GLPI, the detail page doesn't show linked risks, and "services served" are plain text. `continuity_improvement` drops the product. Confirmed. | `governance/publication_models.py:30`, `governance/service_management.py:568`, `integrations/models.py:158`, `templates/management/portfolio_detail.html:13` | Product decision (see D3): implement or document as internal-only. |

### Infra
| ID | Finding | Evidence | Fix direction |
| --- | --- | --- | --- |
| I-H1 | The worker crash-loops on any non-database exception in `schedule_periodic_jobs()`. The loop catches only `DatabaseError`. `schedule_releases()` runs `reconcile_release_tasks` and stage `save()` inline, and only the `start_execution` call is wrapped. On failure the process exits, `restart: unless-stopped` restarts it into the same error, and every queue stops: task emails, `work.reconcile`, deadline alerts. Confirmed structurally; not triggered at runtime. | `core/management/commands/runworker.py:67-83`, `core/scheduler.py:11-20`, `governance/services/releases.py:1047-1071` | Catch `Exception` for each scheduling step, log it, and continue. |

## Medium

| ID | Area | Finding | Evidence |
| --- | --- | --- | --- |
| M1 | Tasks | The plan-supersede reconcile reuses the daily unique key, so it does nothing once the daily job exists. | `governance/services/planning.py:2983`, `core/scheduler.py:63` |
| M2 | Tasks | The Domain filter repeats options because `distinct()` keeps the model's default ordering. Fix: `.order_by().distinct()`. | `work/views.py:638`, `task_list.html:63` |
| M3 | Tasks | Tasks can be assigned to users who can't open them, and the form lists every active user. | `work/services.py:816-863`, `work/forms.py:547` |
| M4 | Tasks | The API task list computes transitions, contributions, `children.exists()` and parent visibility for each row. | `work/serializers.py:324-366` |
| M5 | Tasks, Projects | Module toggles don't stop background jobs or signals. `release-project-create` creates projects while Projects is disabled. Schedule simulate/apply skip the Gantt-enabled check. | `work/jobs.py`, `core/navigation.py:2342`, `work/project_api.py:123-139` |
| M6 | Tasks | F008 visibility fix covers only PlanningNeed/Demand; other sources that have visibility fields (objective versions, foundation and plan revisions) fall through to a plain domain read. Suspected. | `work/source_adapters.py:87-102` |
| M7 | Projects | Schedule apply, rollup and delivery auto-close use `QuerySet.update`, which skips `full_clean`, AuditEvent and TaskActivity. | `work/project_services.py:186, 851`, `work/services.py:492` |
| M8 | Projects | Closed projects can still be edited and can gain members. Cancel doesn't reject pending change requests and leaves PLANNED sprints stuck. | `work/services.py:353, 509, 543`, `work/project_services.py:1085`, `work/scrum_services.py:91,112` |
| M9 | Projects | Gantt cost: 200 operations each recompute the whole graph, calendar add steps one day at a time (up to 36,500), and the fingerprint includes statuses and today's date, so drafts get a 409 after midnight. | `work/gantt_services.py:472-501`, `work/project_services.py:526-594` |
| M10 | Projects | Scrum: `BacklogItem.tasks` rebuilds the parent map for each item. A card move saves the whole column and bumps `updated_at`, so concurrent drags get a 409. | `work/scrum_models.py:55`, `work/scrum_services.py:511` |
| M11 | Projects | Programs/portfolios can be created already COMPLETED or CANCELLED, can be completed while children are active, and `associate` accepts closed parents. | `work/ppm_services.py:145-151` |
| M12 | Projects | Owner, manager and member dropdowns list every active user across units, unbounded. | `work/forms.py:157,250`, `work/ppm_forms.py:492` |
| M13 | Projects | `MODULES` labels are translated at import time (same pattern as F015). | `core/module_access.py:52-80` |
| M14 | Services | Approving an agreement needs both `SERVICES_MANAGE` read and `GOVERNANCE_MANAGE` approve, and no built-in role has both. Service Architects can't see auto-created breach improvements. | `governance/services/service_management.py:31-49`, `core/access_control.py:187-266` |
| M15 | Services | Changing `service_type` doesn't re-check existing topology edges. | `governance/signals.py:45-55`, `governance/services/topology.py:32` |
| M16 | Services, Products | API `destroy` cascades the topology node and silently removes it from change targets, policies and approved objective versions. The UI has no delete. | `governance/api.py:543-581`, `governance/topology_models.py:48,84` |
| M17 | Services, Products | N+1 queries: `agreement_coverage` (2+ per agreement on each list load), `outcomes()` loads all changes, and `get_version_summary` costs about 100 queries per API page. | `governance/services/service_outcomes.py:37,141`, `governance/portfolio_serializers.py:77` |
| M18 | Infra | `GOVTIC_PUBLIC_URL` is not required by `production_check`, so email links become relative (F005 can come back). | `compose.yml`, `governance/jobs.py:106` |
| M19 | Infra | SMTP defaults to `localhost`, which the container doesn't provide. Every notification ends DEAD after 8 attempts, and `GovTICDeadJobs` fires permanently because there's no retention. | `compose.yml:61-62`, `deploy/observability/alerts.yml:35` |
| M20 | Infra | No CI. `release_check.sh` doesn't run Playwright, has no asset-drift `git diff --exit-code`, and its `-m "postgres or migration"` selects no migration tests. | `deploy/release_check.sh` |

## Low

- **Tasks**
  - `TaskAttachment.file` is labelled "CSV File" (`work/models.py:~995`).
  - Reassignment always sends the reason "Task assigned".
  - Project tasks can be set to WAITING or BLOCKED without a reason.
  - Pool policy: the view checks `create`, the service requires `update`.
  - The API ignores the active unit filter, and PATCH `assignee` is silently ignored.
  - An attachment file is orphaned if the transaction rolls back.
  - Notification titles use the actor's language.
  - No index on `source_type` or `origin`; `source_key__endswith` scans.
- **Projects**
  - Sprints: no overlap check, and an expired sprint can be started.
  - Hard-coded Portuguese in `gantt-editor.js`, `project-workspace.js` and `ppm-gantt.js`.
  - Preview digests contain translated text, so switching language gives a false 409.
  - The completion confirm says "cannot be undone", but reopen exists.
  - Calendars are Mon–Fri only, with no holidays.
  - One query per release stage.
  - Concurrent PPM code collision returns 500 (suspected).
- **Services and products**
  - The "Service governance" button has no module or capability gate.
  - An inactive current owner blocks form save, and the API accepts an inactive owner.
  - The slug loop can race.
  - No CSV/XLSX import or export for services.
  - Awkward msgids ("Service up.", "business capacity", RETIRING = "Withdrawal").
  - `portfolio_form` returns 403 instead of 404 for out-of-scope items.
  - `"· Meta"` is untranslated.
- **Infra**
  - `MEDIA_S3_CA_BUNDLE` has no mount overlay and no readability check.
  - `BackgroundJob` and `Notification` tables are never purged.
  - Logs drop exception messages.
  - The dev interpreter is 3.14; the image uses 3.13.
  - `bootstrap_admin` is missing from `deployment.md`.
  - `RELEASE_*` variables are not forwarded by `compose.yml`.

## KPI and OKR follow-ups (out of scope for the first delivery)

- "Promote KPI to KR" shortcut: create a plan or project KR from an indicator with the current level as baseline.
- Unify `ServiceAgreement.availability_target` with the indicator target; indicators for SLA response/resolution times; link `ContractObligation` to indicators.
- Version indicator targets once approved measurements exist (today a target change re-evaluates history).
- Weighted KRs in objective progress (currently a simple average).

## Decisions needed

| ID | Question | Options |
| --- | --- | --- |
| D1 | How are tasks, projects, programs and products granted at go-live? (B1) | Add protected roles (recommended: fewer manual steps, testable), **or** a documented custom-role runbook step |
| D2 | Must projects work without Planning or the catalog? (B2) | Keep strict PDCA gating and add only a legacy exemption path, **or** make the gate conditional on the Planning module being enabled |
| D3 | Product scope for v1 (PR-H1) | Full parity with services (publication, agreements, GLPI), **or** internal catalog only, documented |
| D4 | Is there any existing database with real data? (B4) | No: B4 is moot, only the docs need fixing. Yes: an export/import path is required before upgrade |

## Suggested order to reach production

1. **Go-live unblockers:** B1 and D1, B2 and D2, B3, I-H1, M18, M19. These are small, targeted diffs.
2. **Correctness and confidentiality:** S-H1–S-H4, M3, M6, M14, M16, T-H3, P-H3.
3. **Scale:** first seed `tests/performance` with source-managed tasks, cross-project dependencies and PPM portfolios, and measure on PostgreSQL. Then address T-H1, T-H2, P-H1, P-H2, P-H4, P-H5 and M17 in order of measured cost.
4. **Release gate:** CI that runs `release_check.sh`, Playwright and an asset-drift check, with the migration marker fixed (M20); update docs for B4.
5. The Medium and Low items in the tables above.

## Already production-ready

- **Routes and navigation:** all task, project, Scrum, PPM, Gantt, service and product routes and API viewsets are registered. Module gating fails closed and treats HTML and API the same way.
- **Access checks:** permissions are enforced in the services layer, and the API covers everything the HTML does.
- **Audit:** every save, delete and M2M change is audited. Activities and comments are immutable, and tasks and projects can't be deleted.
- **Concurrency:** claims are race-safe (row lock, 409 on conflict), and board and schedule preview use optimistic tokens.
- **Project closure:** projects can't close with open tasks, and reopening requires a justification.
- **Attachments:** private media or S3 with no public ACL, downloaded through an authorized, audited view, with content checks on upload.
- **Earlier fixes:** F004, F005, F006, F007, F008 (partial, see M6) and F014 are fixed, and their regression tests pass.
- **Service management:** approvals, immutable revisions and duplicate-safe source ingestion are in place; catalog-version protection covers form, API and admin.
- **Topology:** edge rules and cycle prevention work, and reachability uses a recursive CTE.
- **Settings:** the prod checks fail closed (secrets, hosts, CSRF, HSTS, least-privilege DB role, pending migrations), and the image is non-root with pinned digests and compiled assets and messages.
- **Worker:** daily jobs are scheduled for reconcile, deadline alerts, OKR reminders and service reviews, with retries, stale-lease recovery, a heartbeat, and alerts.
- **Translations:** pt_BR and es catalogs are complete.
- **Tests:** there are acceptance specs for work, boards, projects, Scrum, PPM, Gantt, service management, catalog versions and releases (not run in this audit).
