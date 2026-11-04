# UI clarity refinement - 2026-11-01

The management workspace now uses one reading surface, with fewer nested card outlines and no permanent card elevation. Record summaries, task counters and PPM figures use plain cells. The active sidebar destination has a clear indicator while its containing branch stays neutral. Secondary navigation, content tabs and view switches have distinct treatments.

Twenty-three management templates now put contextual navigation after their heading. The schedule confirmation page has a page title without repeating the preview heading. The login concentrates on credentials, contingency TOTP and recovery guidance in one column. The public portal uses a smaller display title and leaves repeated catalog shortcuts to the collapsed-menu layout.

Disabled Gantt editing keeps its explanation outside the collapsed legend. Shared resize observers batch layout changes into the next animation frame; this removes the WebKit observer-delivery errors reproduced when opening the Scrum backlog. No error is filtered out of the browser tests.

No routes, public APIs, permissions, migrations or dependencies changed. Body text remains 16 px and table text 14 px at the default text setting. Theme and density preferences, explicit filter application, action labels and workflow decisions retain their existing contracts.

## Rendered comparison

The local comparison gallery is `artifacts/ui-clean-20261102/comparison.html`. It covers eleven surfaces at 1440 x 900 with synthetic data: overview, login, portal, form, project work, Kanban, Gantt, settings, risk, planning and contract details. Record details use the same rendered response with the original and current assets. Their offline fixture simulates an active session; session recovery is not assessed by those captures.

| Observation | Before | After |
| --- | ---: | ---: |
| Bordered panels in the risk detail | 13 | 8 |
| Bordered panels in the contract detail | 19 | 11 |
| Elevated panels in the risk detail | 13 | 0 |
| Elevated panels in the contract detail | 19 | 0 |
| Gantt top in the shared visual fixture | 265 px | 265 px |
| First service card in the populated portal | 722.4 px | 705.8 px |

`comparison.json` records the measurements, unchanged headings and input names, unchanged body/table sizes, and absence of document overflow. These are presentation measurements, not evidence of faster task completion or human learnability.

## Verification

- The final frontend, form-section, integrated Gantt, project-view and multiselect suites passed: six pytest cases, with Chromium/Firefox/WebKit coverage where supported. The real Django journeys use disposable databases; project edits and status transitions are checked after submission.
- Action and contextual-navigation browser suites passed separately after the Gantt explanation and resize repairs. The action matrix contains 108 browser/language/width/theme/density combinations, with contrast checks and keyboard/menu recovery.
- Record details passed 96 layout checks in Chromium and Firefox across 320, 390, 768 and 1440 px, both themes and both densities. Twenty-four cases also checked 200% text. Twelve Axe audits with WCAG 2 A/AA, 2.1 A/AA and 2.2 AA tags found no violations. The harness also checks that no modal obscures the record and reports no page errors.
- The three-browser frontend matrix covers 24 fixtures, six widths (320 through 1920 px) and both themes, plus enlarged text and interaction checks.
- All 86 focused token, branding and navigation tests passed after the final source changes. Build, Ruff lint, formatting of changed Python files, JavaScript syntax, Django checks, catalog validation and both Git whitespace checks passed. Existing translation-header warnings remain.

## Full-suite limits and baseline evidence

The complete portable run finished with **9,970 passed and 10 failed**. Two failures related to this change were resolved: the portal display size now uses its typography token, and the branding test checks the logo in the header and footer instead of requiring the removed login-side-panel copy. The 86-test focused rerun passed. This is not a completed green full-suite run on the final sources.

The other **eight failures were reproduced on an untouched archive of commit `72af91751c813754335d6e19e3dbc0ac7207cb4f`**:

- The control-assessment implementation digest in the process-review registry is stale for `compliance/views.py#assessment_execute`.
- Seven demo-data tests fail with overlapping indicator-measurement periods, including all five demo-load variants, rollback/retry and replay verification.

`baseline-comparison.json`, `portable.log` and `baseline-failures.log` preserve the test identities and results. Whole-repository formatting also reports two pre-existing files (`compliance/services/workflow.py` and `tests/integration/test_usability_improvements.py`); the same result was verified in the original archive. Their source was left untouched.

No PostgreSQL release qualification, human screen-reader session, field-performance measurement, shared-testbed deployment or production publication was performed. Shared application data and containers were not rebuilt or reset. The changes remain local and uncommitted.
