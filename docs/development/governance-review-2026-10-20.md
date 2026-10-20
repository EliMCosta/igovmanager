# Governance module and integration review — 2026-10-20

Third pass after [codebase-review-2026-10-20.md](codebase-review-2026-10-20.md) and [its second pass](codebase-review-2026-10-20-pass2.md) (F01–F42, fixed in `e6c37316` and `234296c8`). Finding numbers are prefixed `G` so they do not collide with those.

## Review baseline

- Repository: GovTIC, commit `d0a824a7`, `dev` branch. While the review ran, another session had uncommitted edits in `governance/models/strategy.py`, `serializers.py`, `services/architecture.py`, `services/guiding_documents.py` and `services/oversight.py`. No finding below sits in code those edits change.
- Scope: the `governance` app and its seams with core (permissions, unit scope, module switches), work (tasks, projects), compliance, integrations (release transport) and the API/MCP layer.
- Method: seven area reviews (planning core; planning value/assurance/PDCA/portfolio; contracts/acquisition/finance/public pages; BPM/BPMS; GRC/risk/oversight; service management/releases/architecture; API/MCP/cross-cutting). A finding counts only with a reproducer that asserts the correct behavior and fails on the current code. I re-ran every reproducer after the reviews; all fail as described.
- Reproducers: `artifacts/governance-review-2026-10-20/<area>/` (git-ignored). Run with
  `PYTHONPATH=$PWD .venv/bin/python -m pytest -c pyproject.toml --rootdir=artifacts/governance-review-2026-10-20 -n 0 -p no:cacheprovider <file>`.

## Confirmed findings

24 findings, **13 P2** and **11 P3**, no P1. Five extend earlier fixes to siblings they missed (F22, F23, F27, F31, `234296c8`).

| ID | P | Behavior | Location |
| --- | --- | --- | --- |
| G01 | P2 | PDCA improvement API bypasses the service: no owner task, foreign task accepted, task swap defeats verification | `governance/pdca_api.py:253-283` |
| G02 | P2 | Regularized urgent authorizations alert daily forever after the plan term ends (F23 incomplete) | `governance/services/pdca.py:1117-1150` |
| G03 | P2 | Linking a project to an urgently authorized action voids the authorization; the project cannot start | `governance/services/pdca.py:198-258` |
| G04 | P2 | Project process starts ignore the disabled processes module, page and API (`234296c8` incomplete) | `governance/services/bpms_engine.py:471-545` |
| G05 | P2 | Timers whose due time is not UTC never fire | `governance/services/bpms_engine.py:1952,2062` |
| G06 | P2 | Approving a plan revision blocks an indicator in the recreated period for good | `governance/services/planning.py:3792-3815,4986-5013` |
| G07 | P2 | GRC performance report includes restricted planning indicator measurements | `governance/services/grc_reports.py:407-422` |
| G08 | P2 | No change policy can be created: the topology-node picker is always empty | `governance/service_management_api.py:38-79` |
| G09 | P2 | Editor of a pending version or agreement revision can approve it (separation of duties) | `governance/services/releases.py:389-396`, `service_management.py:364-370` |
| G10 | P2 | Consecutive service-measurement windows: second ingest fails, coverage stays INCOMPLETE | `governance/services/service_management.py:701-705` |
| G11 | P2 | Production stage cannot be rolled back or reactivated once its change is consolidated | `governance/services/service_management.py:619-635` |
| G12 | P2 | With Planning on, the change's plan-action gate fires only after the production deploy ran | `governance/services/releases.py:1248-1250`, `release_activation.py:78-80` |
| G13 | P2 | Supplier-evaluation form previews another unit's contract evidence via `?unit=` | `governance/management_views/supplier_evaluations.py:271-292` |
| G14 | P3 | Demand referred to operation can be re-triaged elsewhere, orphaning the referral task | `governance/services/planning_assurance.py:1054-1139` |
| G15 | P3 | Late-work alerts keep going out while the processes module is off | `governance/jobs.py:353-358` |
| G16 | P3 | Final period cannot record a multi-period indicator when plan length is not a multiple (F22 incomplete) | `governance/services/planning.py:4829-4872` |
| G17 | P3 | Monitoring API updates restricted objectives, risks and indicator commitments the page hides | `governance/api.py` `update_objective`/`update_indicator`/`update_risk` |
| G18 | P3 | Cycle API accepts deliberation bodies where nobody can decide | `governance/api.py:1459-1480` |
| G19 | P3 | Referral follow-up task title exposes the restricted treatment protocol | `governance/services/institutional_risks.py:642` |
| G20 | P3 | Creating a GRC report from a template gives 500 when that period's report exists | `governance/grc_views.py:280-312` |
| G21 | P3 | Accepted risk cannot be closed after its acceptance expired | `governance/services/risks.py:298-306`, `models/risk.py:549-566` |
| G22 | P3 | Undated administrative change ignored for the current value once a dated addendum exists (F27 incomplete) | `governance/models/contracts.py:241-253` |
| G23 | P3 | Marking a recurring obligation due near 9999-12-31 compliant gives 500 (F31 incomplete) | `governance/models/oversight.py:490-504` |
| G24 | P3 | API module map differs from the pages: value API and objective versions stay open with their module off | `core/module_api.py` |

### G01 — P2: the PDCA improvement API bypasses `create_improvement`

`PlanningImprovementViewSet` calls `serializer.save()` directly; the page goes through `pdca.create_improvement` (`services/pdca.py:973-1029`), which requires an explicit task to belong to the owner, otherwise creates/links the owner's task and notifies, and offers only the action's tasks. `task_id` also stays editable after the period is APPROVED (`pdca_models.py:356-371`).

- POST without task → 201, no task, no notification. POST with someone else's task → 201 (expected 400). PATCH `task` to an unrelated DONE task on an approved period → 200; a second monitor's `verify` then completes the improvement while its real task is TODO.
- Reproducer: `planning-extended/test_pdca_improvement_api.py` (3 tests).
- Correction: route create through `create_improvement`; make `task` read-only after creation (or re-validate it in the service).

### G02 — P2: regularized urgent authorizations alert daily after the plan term ends

F23 excluded only SUPERSEDED revisions. `schedule_authorization_alerts` still alerts whenever `approved_revision(revision, today)` is false, which holds for the current APPROVED revision after `end_date`; the dedup key contains `today`. Cycle owner, action owner, requester, recorder and body chair get a notice every day.

- Observed: 0 alerts in the window; after it, 1 alert and 4 notifications over 2 days. Expected 0.
- Reproducer: `planning-extended/test_authorization_alerts_after_plan_end.py`.
- Correction: treat an authorization as regularized once an APPROVED revision ever covered it, regardless of today's date.

### G03 — P2: linking a project after an urgent authorization voids it

`action_definition` includes `"projects"` from `project_links` although its own comment says execution links must not void an authorization (tasks and routines are excluded). `same_action_definition` then fails, `action_authorized` turns False, and project activation is refused ("Revision 1 … is still a draft…"). The existing test links the project before requesting the authorization.

- Reproducer: `planning-extended/test_urgent_authorization_project_link.py`.
- Correction: drop project links from the authorization digest, like tasks and routines.

### G04 — P2: project process starts ignore the disabled processes module

`234296c8` guarded `start_in_context` only. `start_in_project` has no module check; the page routes (`management_urls.py:661-685`) and `work/project_api.py:336-372` require only the `projects` module, and `HTML_EXTRA_REQUIREMENTS` has no `project-process*` entry, so the tab is never hidden. With processes off, page POST 302 and API 201 each create a RUNNING instance; its `bpms.signal` job then refuses every attempt and goes dead, so the run never gets tasks.

- Reproducers: `bpms/test_module_switch.py` (page and API), `api-crosscutting/test_modules.py::test_disabled_processes_module_refuses_starting_a_process_in_a_project`.
- Correction: same module check at the top of `start_in_project`; add `("management", "project-process*"): ("processes",)` to `HTML_EXTRA_REQUIREMENTS`.

### G05 — P2: timers whose due time is not UTC never fire

`_schedule` stores the in-memory `due_at.isoformat()` in the job payload; `_fire` compares it with `due_at.isoformat()` read back from the database (always UTC). `add_months` (P1M, P1Y) and date-only timers produce local time under the organization time zone, and date-time timers keep the typed offset (the engine's own validation message suggests "-03:00"). Strings differ → `_fire` treats the job as stale, the job succeeds, the token waits forever with no incident. Also affects boundary timers and cycle repetitions (`_repeat`).

- Observed: payload `…09:00:00-03:00`, database `…12:00:00+00:00`; instance still RUNNING after due.
- Reproducer: `bpms/test_timer_local_zone.py` (3 cases).
- Correction: compare instants (parse the payload) or store the UTC isoformat.

### G06 — P2: approving a plan revision blocks an indicator in the recreated period

`_supersede_approved_plan_revisions` cancels draft measurements and the new revision gets periods with the same dates. `uniq_indicator_period` (`models/indicators.py:719-722`) has no state condition, `set_planning_indicator_measurement` reuses only APPROVED rows, and a CANCELLED row cannot be edited or deleted. Recording fails with "There is already a measurement for this indicator and period; approve it to reuse it."; the period can never be submitted, and if it is the last one, the results report is blocked.

- Reproducer: `planning-core/test_planning_core.py::test_revised_plan_period_can_measure_an_indicator_whose_draft_the_supersede_cancelled`.
- Correction: make the unique constraint conditional on non-cancelled state, preserving the cancelled measurement and its historical links.

### G07 — P2: GRC performance report includes restricted planning measurements

`performance_rows` selects every APPROVED measurement with `indicator__unit_id=report.unit_id` without the visibility filter (`planning_access.visible_indicator_measurements_for_units`) that the indicator list, measurement API and contract reviews apply. `can_report` only needs governance export plus compliance view.

- Observed: measurement hidden from the preparer elsewhere, yet the snapshot holds `['Indicator', 'IND-RESTRICTED-GRC', …, 12.3456]`. It reaches preview, frozen snapshot, PDF/CSV and, once validated, every unit reader and the third line.
- Reproducer: `grc/test_performance_report_restricted.py`.
- Correction: filter through `visible_indicator_measurements(…, report.created_by)`.

### G08 — P2: no change policy can be created

`related_queryset` ends in `release_api.scoped` → `authorized_queryset`, which returns `none()` for `governance.topologynode` (no `DEFAULT_SCOPE_CAPABILITIES` entry). Page form and serializer share it, and `allowed_nodes` is required: page "Select a valid choice", API 400. STANDARD-change auto-authorization and policy automatic rollback are therefore unreachable. `CapacityMetric.component` has the same empty picker (optional field). Tests add nodes only through the ORM.

- Reproducer: `services-releases/test_policy_scope.py` (page and API).
- Correction: TopologyNode branch using `scoped_topology_nodes(actor)`, as `services/architecture.py:224-227` does.

### G09 — P2: an editor of a pending version or agreement revision can approve it

`approve_version` excludes only `owner` and `created_by`; `approve_record` excludes the owner and submitters. Later edits and their authors are not recorded. B PATCHes A's draft version `content` (or lowers an SLA `availability_target` 99.50 → 90.00) and approves it: 200, `approved_by`=B. Guiding documents (`guiding_documents.py:455`) and BPM revisions (`bpm.py:1424-1433`) already bar every editor.

- Reproducer: `services-releases/test_self_approval.py` (2 tests).
- Correction: track editors of a pending record and exclude them in the service, candidate lists and page actions.

### G10 — P2: consecutive service-measurement windows break the second ingest

`_project_observation` uses `localdate(period_end)` as an inclusive end, while observations are half-open everywhere else (its own overlap test, `agreement_coverage`). Window [d1, d2) becomes a d1–d2 measurement; [d2, d3) raises "This period overlaps another measurement of the indicator." and rolls back the ingest; coverage reports INCOMPLETE 50%. A monthly feed fails from its second month, and a single month lands in a period ending on the 1st, so `prepare_contract_review` cannot find it.

- Reproducer: `services-releases/test_observation_periods.py`.
- Correction: derive the inclusive end from `period_end - 1µs` when the end is exclusive.

### G11 — P2: production stages cannot be rolled back or reactivated after consolidation

`consolidate_change` moves the change out of APPROVED on the first terminal result of its last mandatory stage; `validate_rollback` (`releases.py:1183-1197`) and ACTIVATE (`release_activation.py:49-51`) require APPROVED. Failed production deploy → manual ROLLBACK inside the window refused ("Reversion requires approved change…"); the `service_management.rollback` job is refused the same way (its existing test covers only a TEST target); ACTIVATE → DEACTIVATE → reactivate refused ("Activation requires an approved change.").

- Reproducer: `services-releases/test_production_rollback.py` (3 tests).
- Correction: accept the stage's own consolidated change (IMPLEMENTED/FAILED) inside its window, or consolidate only when no reversal remains possible.

### G12 — P2: the change's plan-action gate fires after the production deploy

`start_execution` and `start_activation` call `require_source_execution` on the release only. The change's gate (`execution_authority.guard_source_save`) runs from `consolidate_change`. With Planning enforced and the change's EXECUTE task unlinked, the deploy runs, the stage is DEPLOYED, and `accept_stage` is refused ("Link this activity or its routine to an authorized plan action before starting."); an executor's SUCCEEDED ACTIVATE callback gets 409.

- Reproducer: `services-releases/test_production_rollback.py::test_successful_production_stage_can_be_accepted`.
- Correction: also `require_source_execution(stage.change)` before starting.

### G13 — P2: supplier-evaluation preview shows another unit's contract evidence

`_draft_evidence` builds an unsaved evaluation with the unit straight from `?unit=`, never checked against `_limit_form_units`. `supplier_period_evidence` falls back to summary mode (the draft names the user as evaluator) and aggregates the supplier's contracts in that unit and its subunits — the root unit covers the whole organization. Saving is refused by `SupplierEvaluation.clean`, the GET preview is not.

- Observed: a manager of one unit without contract access sees another unit's 777.0000 deduction and the obligation "Secret foreign duty".
- Reproducer: `contracts-finance/test_evaluation_evidence_unit.py`.
- Correction: ignore/refuse a `unit` outside the form's allowed units before building the preview.

### G14 — P3: a demand referred to operation can be re-triaged elsewhere

The "preserve the existing referral" guard runs only when the new disposition is OPERATION or IMPROVEMENT. Re-triage to PLANNING/EXISTING/DEFERRED clears `triage_service` but leaves `triage_task` TODO with the service owner (and any service improvement); afterwards the guard blocks returning to OPERATION.

- Reproducer: `planning-extended/test_retriage_orphans_referral.py`.
- Correction: apply the guard to every disposition change, or cancel the referral task and improvement on re-triage.

### G15 — P3: late-work alerts while the processes module is off

`process_monitoring_alerts` (`jobs.py:353-358`) → `alert_overdue` (`process_execution.py:903`) has no module check, unlike the five `bpms.*` jobs. It sends "Work past its target" and an owner summary linking to pages that answer 403.

- Reproducer: `bpms/test_monitoring_alerts_module.py`.
- Correction: skip the job while the module is off.

### G16 — P3: final period cannot record a multi-period indicator (F22 incomplete)

`commitment_due_in_period` makes an indicator always due in the last period, and `measurement_window` gives it a full periodicity window. In an 18-month quarterly plan with an annual indicator, Q4's window 2026-10-20..2027-10-19 overlaps Q6's 2027-04-20..2028-04-19; `validate_measurement_overlap` refuses Q6, so the last period cannot be submitted. Only for plan lengths that are not multiples of the periodicity.

- Reproducer: `planning-core/test_planning_core.py::test_annual_indicator_final_period_of_an_18_month_quarterly_plan_can_be_measured`.
- Correction: clip the final window to start after the previous measurement window ends.

### G17 — P3: monitoring API updates restricted items the page hides

`update_objective`, `update_indicator` and `update_risk` omit `_ensure_restricted_visible` (their siblings `update_action`/`update_personnel` call it); `set_planning_indicator_measurement` has no visibility check, and `update_risk` does not filter the risk by the period's revision. An item owner with planning.contribute but no restricted access gets 200 on all three; the indicator response reveals `"result":"MISSED"`.

- Reproducer: `planning-core/test_planning_core.py` (3 `test_api_*_restricted_*` tests).
- Correction: call `_ensure_restricted_visible` in all three; restrict risks to the period's revision.

### G18 — P3: cycle API accepts bodies where nobody can decide

The page runs `unstaffed_cycle_bodies` (R4-PLAN-01, `management_views/planning.py:482-490`); `PlanningCycleViewSet` create/update does not. A body made only of the coordinator returns 201 and the cycle stalls at its first gate.

- Reproducer: `planning-core/test_planning_core.py::test_api_cycle_creation_refuses_a_body_nobody_can_decide_in_as_the_page_does`.
- Correction: run the same check in the serializer/viewset.

### G19 — P3: referral follow-up task exposes the restricted protocol

`schedule_referral_followups` titles the task `"Charge external return: {referral.reference}"`; the task source (`work/source_adapters.py:257`) is visible to any risk reader, while the treatment page, `treatment_issues` and `send_treatment` deliberately keep the protocol to `can_manage_risk`. A VIEWER + PROJECT_MANAGER of the unit sees `PROTO-SECRET-4711`.

- Reproducer: `grc/test_referral_protocol.py` (control test passes).
- Correction: use the risk code in the task text.

### G20 — P3: report from a template gives 500 when the period's report exists

`report_edit?profile=` sets `item.profile` outside the form, so ModelForm skips `unique_scheduled_grc_report` (profile, period_start, version) and `form.save()` hits the database constraint. `schedule_reports` creates exactly that report for every quarterly template, so the template link breaks after the scheduler ran. The API correctly returns 400.

- Reproducer: `grc/test_report_from_profile.py` (API control passes).
- Correction: check the uniqueness in the form/view and link to the existing report.

### G21 — P3: accepted risk cannot be closed after its acceptance expired

`record_risk_snapshot` carries `accepted_until` into the CLOSURE snapshot, and `GovernanceRiskAssessment.clean` validates any ACCEPT snapshot as a fresh acceptance (future date, score within tolerance). Closing returns 200 with "The validity of acceptance must be future."; the owner must invent a new date that is frozen into the closure. Same block when a later policy lowered the tolerance.

- Reproducer: `grc/test_close_expired_acceptance.py`.
- Correction: skip acceptance validity checks for CLOSURE snapshots.

### G22 — P3: undated administrative change ignored once a dated addendum exists (F27 incomplete)

F27 stopped an undated instrument from sorting before its own type; `instruments_in_value_order` still sorts an undated apostille as the earliest date, so any dated addendum keeps setting the value. Dates are optional on non-original instruments (form, API, import). Current value, balance, accrual/cash schedules and the over-commitment warning use the superseded value.

- Observed: 1200.0000; expected 1300.00.
- Reproducer: `contracts-finance/test_value_order.py`.
- Correction: order undated instruments by creation after dated ones across all types.

### G23 — P3: recurring obligation due near 9999-12-31 gives 500 (F31 incomplete)

`ContractObligation.next_due_date` adds recurrence months without an upper bound (`ValueError: year 10000 is out of range`) via `save()` → `schedule_next_occurrence()`; page and API.

- Reproducer: `contracts-finance/test_obligation_far_date.py`.
- Correction: bound obligation deadlines like F31's ledger dates, or skip scheduling past `date.max`.

### G24 — P3: API module map differs from the pages

`ModuleAvailabilityMiddleware` gates API routes by `core/module_api.py` only. `planning_value_api.*` is mapped to `planning-cycles` while its pages also need `planning-demands`; `ICTStrategicObjectiveVersionViewSet`/`ICTObjectiveAlignmentViewSet` map to `planning-objectives` while the pages editing the same records need `planning-cycles`. With the module off, page 403 and API 200 (a PATCH renamed an objective). MCP re-enters the API, so MCP keys bypass it too.

- Reproducer: `api-crosscutting/test_modules.py` (3 tests).
- Correction: align the mappings and add a guard test comparing `API_MODULES` with the mirrored page routes (API paths already mirror `/manage/` paths, so the pairs can be derived).
- Flagged by the reviewer's path-mirror script but not executed: `PlanningOperationalHandoverViewSet` (API needs `architecture`, page does not), `PlanningProcurementAllocationViewSet` (API `architecture`, page `planning-demands`), `acquisition_api.CompatibilityViewSet` (API `acquisition-catalogs`, page under `acquisition-items`). The guard test would settle these.

## Hypotheses tested and discarded

Expression evaluator escape; engine task completion/claim/reassign by non-assignees; message idempotency and HTTP replay (F05 holds); manual-executor forged callback (F07 holds); renewal restart (F02 holds); MCP path validation, read-only keys, DELETE ban, kill switch, OAuth/PKCE; global search and export scoping; public portal leakage; page-vs-API scoping for contracts, ledger, finance, acquisitions, publications, supplier evaluations, demands, lots and procurements; release/stage edits after approval; topology cycles; risk/continuity API bypasses; GRC downloads; restricted snapshot redaction; cross-revision FK injection through planning serializers.

## Fixes

All 24 findings are fixed. Every reproducer under `artifacts/governance-review-2026-10-20/` now passes. In two of them the test itself was wrong and was corrected: the G15 reproducer had a debug line that indexed an empty list once the alerts stopped, and the G11/G12 reproducers needed `plan_source_execution(change)` once G12 enforced the plan gate. Each finding has a regression test in the suite:

| ID | Fix | Regression test |
| --- | --- | --- |
| G01 | API create goes through `pdca.create_improvement`; a linked task cannot be swapped | `test_pdca_monitoring.py::test_improvement_api_creates_through_the_service_and_keeps_its_task` |
| G02 | An approved revision regularizes its authorizations for good | `test_pdca_authorization.py::test_regularized_authorization_stops_alerting_after_the_plan_term` |
| G03 | Project links are left out of the authorized action definition | `test_pdca_authorization.py::test_project_linked_after_an_urgent_authorization_can_start` |
| G04 | `start_in_project` checks the processes module; project-process pages and API actions require it | `test_project_processes.py`, `test_api_project_processes.py`, `test_module_configuration.py::test_project_processes_close_with_the_processes_module` |
| G05 | `_fire` compares instants, so old queued payloads also fire | `test_bpms_timers.py` (4 tests, including a legacy payload) |
| G06 | A recreated period gets a new measurement; the cancelled measurement and its historical links remain immutable | `test_planning_monitoring_reentry.py::test_revised_plan_period_preserves_the_measurement_the_supersede_cancelled` |
| G07 | Performance rows filtered by `visible_indicator_measurements` | `test_institutional_grc.py::test_performance_report_leaves_out_planning_measurements_restricted_from_the_preparer` |
| G08 | `release_api.scoped` offers `scoped_topology_nodes` | `test_service_management_changes.py::test_a_change_policy_scope_takes_the_unit_topology_nodes_on_the_page_and_the_api` |
| G09 | Editors (audit `UPDATE` actors) are excluded from approving versions and agreements | `test_releases_management.py::test_an_editor_of_a_draft_version_cannot_approve_it`, `test_service_management_handoffs.py::test_an_editor_of_a_pending_agreement_revision_cannot_approve_it` |
| G10 | Half-open observation end converted with `period_end - 1µs` | `test_service_management_operations.py::test_consecutive_observation_windows_project_to_consecutive_measurements` |
| G11 | Rollback accepts the stage's own APPROVED/IMPLEMENTED/FAILED change; activation accepts APPROVED/IMPLEMENTED | `test_service_management_changes.py` (2 tests), `test_job_workflows.py::test_policy_rollback_job_reverses_a_failed_production_deployment` |
| G12 | DEPLOY and ACTIVATE also gate the stage's change | `test_service_management_changes.py::test_a_production_deploy_is_refused_up_front_without_the_change_plan_action` |
| G13 | Evidence preview ignores a unit outside the form's units | `test_supplier_evaluation_evidence.py::test_draft_evidence_ignores_a_unit_the_evaluator_cannot_pick` |
| G14 | The referral guard applies to every disposition | `test_planning_assurance.py::test_routine_and_improvement_referrals_are_idempotent` |
| G15 | `process_monitoring_alerts` skips while the module is off | `test_bpms_monitoring.py::test_no_late_work_alerts_while_the_processes_module_is_off` |
| G16 | Measurement windows are aligned on the plan start | `test_planning_monitoring_reentry.py::test_final_period_of_an_uneven_plan_measures_a_multi_period_indicator` |
| G17 | `_ensure_restricted_visible` on objective, indicator and risk updates; risk scoped to the period's revision | `test_planning_flows.py::test_monitoring_api_refuses_restricted_items_the_page_hides` |
| G18 | Cycle API runs `unstaffed_cycle_bodies` | `test_planning_deliberation_bodies.py::test_the_cycle_api_refuses_a_body_in_which_no_one_can_record_its_stage` |
| G19 | Follow-up task named after the risk code | `test_institutional_grc.py::test_referral_followup_task_names_the_risk_not_the_restricted_protocol` |
| G20 | Form checks (profile, period, version) uniqueness | `test_grc_usability.py::test_report_from_a_template_whose_period_is_taken_shows_a_field_error` |
| G21 | Closure snapshots skip the acceptance validity checks | `test_risk_governance.py::test_an_accepted_risk_closes_after_its_acceptance_lapsed` |
| G22 | Undated instruments sort after every dated one | `test_contracts.py::test_an_undated_administrative_change_follows_every_dated_instrument` |
| G23 | Obligation deadlines limited to the year 2200 | `test_obligation_recurrence.py::test_a_deadline_past_the_year_2200_is_refused_before_the_next_is_scheduled` |
| G24 | API module map aligned with the pages (including compliance catalog/control/exception) | `test_api_hierarchy.py::test_api_collections_close_with_the_modules_of_their_mirrored_pages`, `test_module_configuration.py` (3 tests) |

Process reference: the catalog texts for rollback (G11), version and agreement independence (G09), deployment request (G12) and triage (G14) were updated, together with their diagrams and pt_BR/es entries. Attestations were re-recorded for continuity-exercises, demand-solutions, execution-authorization, execution-monitoring-maintenance, planning-foundation, planning-monitoring, release-delivery, risk-treatment, service-improvement, service-levels, service-practices, strategic-plan and tactical-plan.

Left out on purpose:
- G01: an owner can still link an unrelated finished task of their own to an improvement that has none.
- G07: a snapshot prepared by a planning-team member still carries restricted rows to the unit's readers.
- G09: adding or removing a dependency does not count as authorship; an editor's approval task stays listed until the next reconciliation (the approval itself is refused); change policies keep the owner/submitter rule.
- G11: a production change that is rolled back stays IMPLEMENTED.
- G21: closing is still refused when a lowered policy puts the residual score at or above the escalation threshold, because that requires an external decision.

## Staged review follow-up

- Preserve cancelled measurements instead of reopening them. Migration `0005_preserve_measurement_history_and_hash_version` limits period uniqueness to non-cancelled measurements. Planning and service-observation lookups ignore cancelled rows; historical links, values and authorship stay intact.
- Version guiding-document content hashes. Existing submissions retain version 1 (which omitted reference values); every new submission uses version 2, including reference values. Approval checks the submission's stored version, which is immutable during review. The migration preserves existing hashes and the database identity guards, including SQLite relationship triggers.
- Compare affected process references with the final implementation and refresh their source attestations, including guiding documents, architecture and change control. The workflow steps remain the same; these repairs preserve historical records and strengthen validation within those steps.

Validation: 2,236 SQLite tests passed (affected suites, indicator oversight, process-reference contracts and migration replay); seven disposable PostgreSQL tests passed, including legacy hash migration and simultaneous competing inserts into the live-measurement unique index. Ruff, formatting, Django checks, migration-drift and whitespace checks passed. The disposable PostgreSQL container was removed by exact ID and task label. The original staged patch was preserved byte-for-byte; these follow-up repairs are unstaged and uncommitted. No application database migration was applied.
