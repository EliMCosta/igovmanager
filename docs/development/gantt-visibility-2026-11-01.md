# Gantt workspace visibility - 2026-11-01

The tutorial showed only two complete schedule rows at 1440 x 900. Project metadata, guidance, schedule indicators and a separate filter summary preceded the chart. Below the chart, an empty selection hint, a read-only explanation and an additional dependency disclosure consumed more of its fitted height.

The Gantt view now keeps project identity, status, navigation and the recalculation warning visible. Project metadata, forecast, progress and guidance are available through the native **Project details** disclosure. The schedule count and column selector share the heading. A single **100%** disclosure exposes the existing zoom commands; Escape closes it and returns focus. Both menus stay within the visible document, including its reserved scrollbar gutter.

The legend contains the filtered totals, instructions, read-only explanation and dependency text alternative. Selection details appear when an item is selected. The normal schedule reserves room for its date header and eight rows; short windows scroll instead of compressing the chart to two rows. Existing workspace expansion remains available.

Text enlargement adjusts the same row and header dimensions in the task list, read-only chart and graphical editor. At 200% text, task rows grow from 48 to 96 px. Returning to the standard size restores the original geometry. This preserves row alignment without changing schedule data.

## Matched comparison

Same synthetic project, actor (`marta.projetos`), filters and 900 px viewport height. Values describe visible layout, not measured task completion or user comprehension.

| Viewport width | Complete rows before | Complete rows after |
| --- | ---: | ---: |
| 1440 px | 2 | 8 |
| 1280 px | 2 | 8 |
| 768 px | 2 | 7 |
| 390 px | 0 | 3 |
| 320 px | 0 | 2 |

At 1440 px the chart starts at 347 px instead of 482.39 px. Visible row area grows from 136.22 to 414.22 px. Full before/after measurements and viewport screenshots are in `artifacts/gantt-clareza-20261101/`.

## Verification and delivery

The targeted Python run covers scheduling, editor authorization and persistence, project changes, rendered controls in Chromium/Firefox, and a real schedule mutation followed by reload. The Playwright run covers columns, hierarchy, scrolling, dependency gestures, draft editing, undo/redo, zoom, expansion and text enlargement. Fixture-dependent cases require separately supplied external fixtures and remain explicitly skipped.

Final results: **84 passed, 1 deselected** in the targeted Python run; **76 passed, 12 skipped** in Chromium/Firefox Playwright. The 14 responsive/text-enlargement Axe checks reported no violations or JavaScript errors. Seven served CSS/JavaScript hashes matched the workspace files. The scenario's persisted outcomes and audit chain were rechecked. Both Git whitespace checks passed and the staged patch SHA-256 remained unchanged.

The rendered tutorial instance is isolated PostgreSQL with fictional data. Browser checks cover widths 1440, 1280, 768, 390 and 320 px, keyboard controls, native project details without JavaScript, and 200% text. Automated Axe checks cover the selected WCAG A/AA rules; they do not establish full accessibility or beginner learnability.

The PDF keeps its 134 pages and 110 illustrated steps. Page 71 and its instructions use the new Gantt view. Page 2 explains the compact controls. Previous PDF/evidence editions remain under `output/history/`; the portable gallery and manifest accompany the current report. The source manifest records both staged and working-tree changes. Existing staged content is preserved; no commit, migration or deployment to a shared environment is part of this update.
