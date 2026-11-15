# From needs to verified results

iGovManager keeps one solution decision per plan revision. A solution can cover accepted needs from several units. It owns alternatives, a proportional technical assessment, the selected alternative and the decision rationale. Actions are derived from that decision and contribute to measurable goals. Selection precedes action creation; approval and execution authorization remain separate decisions.

Planning identifies suitable solutions, establishes measurable goals and plans potentially shared actions. The revision-owned entity is an iGovManager implementation choice.

| Stage | Deliverable and consolidation condition |
| --- | --- |
| Preparation and direction | Competent owners, scope, dates, institutional references and priorities. |
| Diagnosis and inventory | Qualified needs, expected results and strategic alignment; justified exclusions or postponements. |
| Solutions and goals | Shared accepted needs, justified analysis depth, assessment, choice and measurable goals. |
| Actions and resources | Explicit coverage, primary objective, contributing goals, execution scope, people, dates, budget and risks. |
| Approval and publication | Existing appraisal and approval competencies; frozen visibility-aware snapshot. |
| Execution | Authorized project, activity, routine or service operation within the action scope. |
| Results and revision | Separate physical progress, expenditure and approved outcome evidence; accountable acceptance. |

## Analysis and coverage

Simplified analysis covers capacity, cost, risk and outcomes for bounded reuse and sustainment. Complete analysis applies to new development, procurement, partnerships, significant architecture changes and high risk. It includes the existing security, privacy, accessibility, continuity, lifecycle and transition dimensions. Compare real alternatives; a single viable alternative requires justification. Keeping the current situation never automatically satisfies the need.

Each need has at most one solution in a revision. The solution can combine delivery components through multiple actions. Each action covers explicit needs of that solution and contributes to its goals. The decomposition form carries context but does not generate estimates, dates or delivery claims. Personnel details belong to a plan action. Budget items are counted once per action and fiscal year; alternative lifecycle estimates — initial, annual running, and migration/retirement (`transition_cost`) summed across the configurable comparison horizon (`comparison_years`, default 3 years, via `total_cost_for_comparison`) — are comparison evidence and must be reconciled, not added to the budget again. The assessment workspace filters consolidation readiness per row and collapses secondary dimension details under progressive disclosure. Restrictive declared capacity and budget envelopes block overcommitment.

Strategic macroactions establish direction. Tactical actions supply executable detail and retain their strategic origin. Consolidated plans carry both in the same revision. A revision copy retains origin and evidence; a solution whose consolidated assessment is unchanged keeps its choice, and any other returns to draft for review. A tactical plan can detail a solution chosen in its strategic plan: the copy keeps alternatives, assessment and target scenario (without the strategic transitions) and records its origin, keeping the choice under the same rule. Frozen approved snapshots remain historical evidence.

## Execution and results

Execution links record the action scope and the target's title, description and unit. A changed target must have its link reviewed before starting. Strategic macroactions do not directly authorize operational work. Existing exceptional authorizations retain their scope, decision and regularization deadline. Administrative planning and approval responsibilities are context, preventing circular authorization dependencies.

A task or project completion is delivery evidence, not demand acceptance. Result review requires the accountable owner, approved measurements, a relevant committed target (from the demand's operational benefit, triage project indicator commitments for `EXISTING` demands, or approved plan action commitments) and analysis. Insufficient results keep the need under verification with a next review. Operational handover records support, knowledge, service levels, monitoring and recovery when applicable, prefilling a single linked service and active owner when blank, enforcing read-only fields outside editable states, and displaying pending blockers (task, release stage, and architecture transitions) before acceptance. Procurement allocations retain the assessment and project the procurement's disbursement on plan budget items: one allocation per item, that is, per action, fiscal year and category, with the projected amount. The allocation form offers only the assessments and budget items of the procurement's needs, preselects a single candidate and, left blank, takes the acquisition scope the assessment approved. A complete analysis without a target scenario links to its creation in Enterprise architecture and returns to the assessment. Procurements in supplier selection or contracted, together with the one being checked, cannot project more on an item (and its earlier revisions) than its planned amount, so a procurement that advances can also be committed by its contract. Commitments outside those projections (other contracts and expenses without a contract) count against the same amount, both when a procurement advances and when such a commitment is recorded. An allocation can be removed while its procurement is planned or in preparation; after supplier selection it is preserved. Allocations recorded per action and year before this rule were linked to the action's budget item when it had only one that year; otherwise they must be distributed among the items before the procurement advances, while procurements already in supplier selection keep them. ETP analysis remains independent and material divergence requires plan review.

## Interface and API

The plan workspace places **Solutions and goals** before **Actions and resources**. Open a solution to inspect its needs, alternatives, assessment, decision, goals and actions. Use **Break down into actions** after selection. Restricted needs are not disclosed through a shared solution, serialization or publication.

The `/api/v1/management/planning/value/solutions/` resource uses `plan_revision`, `needs`, `goals`, coordinating `unit`, `owner` and analysis fields. POST `/{id}/select/` with `option` and `reason` uses the same domain operation as the form. Options use `solution`; assessments use `solution` and `option`. The demand-level selection command and mutable global-choice fields are no longer public contracts. Historical columns only preserve provenance.

## Upgrade

Progressive migrations introduce the solution model and execution scopes. An old assessment with identifiable inventory needs becomes a draft solution. Existing alternatives are copied per revision; agreement between the former global decision and assessment preserves the recorded choice and reason as review evidence. Conflicts remain pending. Actions and personnel details are linked only where coverage is unambiguous. No migration manufactures approval, authorized scope, goals or acceptance.

Review imported solutions, consolidate assessments, choose alternatives and fill action scopes before authorizing new execution. Validate fresh installation and upgrades in disposable databases before updating an application database. Existing process execution changes are independent and must be preserved.
