# Planning, compliance and risk usability follow-up — 2026-10-23

The planning workspace now shows the selected revision's roadmap above its phase navigation. The existing pending-item resolver supplies the links and owners; the first three items are visible and the remainder can be expanded. Shortcuts open phases and plan sections while retaining the selected revision and analysis scope. Read-only and deliberation states have distinct guidance. This replaces the pending list previously limited to the overview.

Planning, compliance preparation and risk coverage share an expandable explanation of their dependencies. It distinguishes approved planning coverage, baseline activation, approved test procedures, assessment campaigns and the treatment's external decision. It explains why finishing a corrective action does not itself verify the control or reassess residual risk.

Risk treatment now presents the sequence before execution, identifies the coordinator and links back to planning coverage. Adding or cancelling an action and editing an existing risk show the effect on an external decision before submission. The guide and warnings are translated into Brazilian Portuguese. Existing authorization, decision invalidation, historical records and mutation services are unchanged.

## Verification

Evidence is retained under `artifacts/tests/usabilidade-prioridades-2026-10-23/`. The source acceptance database and deployment are preserved; browser mutations use disposable PostgreSQL clones with separate sessions, local worker, storage and Mailpit.

- The selected SQLite regression run passed 191 tests, with 5 deselected. The tests cover planning workspace behavior, institutional GRC and risk planning guidance.
- Six focused planning tests passed, including pending-item navigation across five phases and rendered Brazilian Portuguese guidance. A focused treatment-warning regression also passed.
- `tests/acceptance/planning-roadmap.browser.cjs` checks an already running isolated journey without mutations (the durable runner invokes it before disposing of the Chromium clone): keyboard activation of a shortcut, selected-revision preservation, widths 1440/768/390 and enlarged text. Its axe scan passed 29 rules with no violations.
- Ruff, JavaScript syntax and whitespace checks passed. The Portuguese catalog compiled successfully.

The complete integrated journey passed in Chromium, Firefox and WebKit: 107 illustrated records, six hash-verified downloads and eight automatic accessibility scans without violations per browser. Planning authorization, final compliant assessment, closed risk with residual score 6 and preserved audit history were checked in each isolated database. See `artifacts/tests/usabilidade-prioridades-2026-10-23/RELATORIO.html` for the full report. The complementary `compliance.spec.js` suite was not rerun; this does not close its earlier coverage gaps.

## Review corrections

The roadmap now recognizes an approved planning base and foundation deliberations, and keeps any pending items visible beside a plan deliberation. Read-only guidance no longer assumes that a draft exists. External-decision warnings use the same explicit-flag or escalation-threshold rule as the domain gate, including when an existing decision has already been approved. The Portuguese entries include their template references.

The journey records a stable planning-step key, revision and actor. The roadmap check validates those fields and rejects a missing revision before opening a browser. Its reusable check also runs independently of the long GRC journey through `tests/acceptance/test_planning_roadmap.py`.

Correction validation: 208 integration tests and 1,282 process-reference/catalog/translation tests passed, followed by six focused roadmap checks after the final wording changes. The focused Chromium browser test passed keyboard navigation, selected-revision preservation, widths 1440/768/390, enlarged text and axe with no violations. Screenshots and results are under `artifacts/tests/acceptance/planning-roadmap-review/`. Ruff, JavaScript syntax, Portuguese compilation and staged/unstaged whitespace checks passed.

The broader `test_browser_planning_complete_journey[CONSOLIDATED]` did not complete: the first run reached publication and failed there; a retry timed out filling the hidden `score_VALOR` field in the existing journey script. These attempts do not establish a complete repeat of the earlier end-to-end evidence above.

## Boundaries

This change addresses the two high-priority findings from the simulated usability report. It also provides brief contextual explanations of the institutional concepts. Campaign-page restructuring and a searchable risk selector were medium-priority recommendations and are outside this patch.

The automated journey uses known routes and personas; it does not establish learnability for untrained people. The extra shortcut test proves one actual keyboard navigation path. Automatic accessibility checks and responsive captures are sampled evidence, not a full accessibility certification. There is no performance improvement claim and no deployment or commit in this work.
