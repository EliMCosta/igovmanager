# UI information hierarchy - 2026-11-01

The tutorial screenshots exposed guidance competing with the record and its next action. On a first visit, JavaScript expanded an entire journey guide. Planning also placed revision explanations and an expanded roadmap above its phase navigation. An unsuccessful assessment submission repeated the same prerequisites in a flash message and a draft panel.

The application keeps its existing visual system and authorization rules. The journey guide now uses a native disclosure, closed by default and opened explicitly. Its longer title and instructions remain inside. Planning phase navigation precedes explanatory material; read-only revision roadmaps are collapsed, while editable work and unresolved prerequisites remain expanded. Additional pending items and revision background remain available through disclosures, including the PDCA link.

Assessment prerequisites retain their original string values and validation rules. Each now carries an optional section anchor through the existing `Issue` type. Execution renders the prerequisites once, linked to focusable conclusion, test, or evidence headings. After an incomplete submission the short status confirms the saved draft. State or permission errors outside the prerequisites retain their warning. The save/redirect behavior continues to preserve typed values and evidence.

## Rendered comparison

The comparison used the same two records, actors and viewport (1440 x 900), with a new browser context for each visit. It measures presentation, not user comprehension or task completion time.

| Surface | Before | After |
| --- | ---: | ---: |
| Planning guide height | 360.94 px | 42 px |
| Contract guide height | 423.13 px | 42 px |
| Contract next-action top | 765.91 px | 384.78 px |
| Planning roadmap top | 881.33 px | 499.39 px |

Evidence is in `artifacts/ui-clareza-20261101/antes.json`, `depois-comparavel.json`, and their PNGs. The comparison database was reused without changing its business records.

## Verification

- The six targeted integration files completed with **125 passed**. Coverage includes saved values and evidence, actionable prerequisite links, and visibility of campaign/state errors alongside those prerequisites.
- Chromium and Firefox checked planning, contract and assessment screens at 1440, 768, 390 and 320 px: **24 checks**, no horizontal document overflow, no reported JavaScript errors and no Axe violations for the selected WCAG 2 A/AA, 2.1 AA and 2.2 AA rules.
- The three surfaces were additionally checked at 390 px with 200% text in both engines. Keyboard checks covered opening/closing help and the roadmap, and following prerequisite links to their sections.
- Native help also opened and closed by keyboard with JavaScript disabled on planning and contract screens. Served JavaScript and CSS SHA-256 values matched the workspace assets.
- The tutorial journeys were recaptured on the changed application in a separate synthetic PostgreSQL instance. Workflow outcomes and the audit chain were checked against the database, and the exported contract PDF was downloaded.
- Ruff, JavaScript syntax, CSS compilation, message-catalog compilation and Git whitespace checks passed. Existing gettext metadata and Python dependency deprecation warnings remain.

## Tutorial and limits

The updated PDF and portable evidence gallery replace the current deliverables under `output/`. The previous edition is retained under `output/history/tutorial-20261031/`. The source hashes and working-tree base commit are recorded in the new evidence manifest; no commit or production publication is implied.

The new capture date is 2026-11-01. The synthetic scenario keeps 2026-10-31 as its reference date. The ordinary month-rollover seed produced overlapping indicator measurements, so the isolated replay froze only the scenario's setup clock at the original reference instant; browser interactions then used the actual clock. No production data or shared testbed was reset.

Automation and screenshots do not establish beginner learnability, screen-reader usability, full WCAG conformance or field performance. No human screen-reader session, full repository test suite or production deployment was performed.
