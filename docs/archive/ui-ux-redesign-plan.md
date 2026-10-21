# GovTIC — UX/UI Redesign Plan (benchmark: IBM OpenPages, Jira, ClickUp, MS Project, ServiceNow GRC)

> Historical proposal. The observations below describe an earlier state and are not current implementation claims. Use [frontend conventions](../development/frontend.md) and [the archive index](README.md) for context.

## 1. Objective

Elevate the GovTIC frontend to the visual and interaction quality of commercial GRC/work-management platforms, without changing the architecture: server-rendered Django templates, HTMX for partial updates, vendored JS only (no CDN per CSP), Tailwind v4 build (`frontend/*.css` → `static/css/igovmanager.css`), capability-driven UI gating, pt-BR/es i18n, WCAG 2.2 AA baseline.

**Design thesis:** calm, dense, trustworthy enterprise workspace — restrained chrome, readable information density, clear workspace/navigation/context regions (Product/Workspace mode + Data/Dashboard mode per frontend-design skill).

## 2. Current state (verified)

**Strengths to preserve**
- Centralized tokens in `frontend/tokens.css` (colors, radii, 2 shadows, motion, dark theme via `[data-theme=dark]`, print reset).
- Component classes in `frontend/components.css`: `.ui-button`, `.ui-input`, `.ui-table`, `.ui-badge`, `.ui-tabs`, `.ui-menu`, `.ui-tooltip`, `.ui-progress`.
- Strong a11y baseline: skip links, aria-live announcers, focus-visible styles, keyboard alternatives to kanban drag, axe-core audits in `tests/acceptance/ui-refresh.browser.cjs` and `tests/acceptance/action-ui.browser.cjs`.
- Navigation/breadcrumbs/local-nav centrally declared in `core/navigation.py`; permission-aware rendering via `module_link`.
- Accessible table-based charts on dashboards; vendored frappe-gantt with token mapping; IBM Plex Sans variable font self-hosted.

**Weaknesses**
- No spacing/typography/elevation scales — hardcoded values across 4,176-line `frontend/layouts.css`; rhythm and density inconsistent.
- Flat color system: one primary + 5 semantic tones; no neutral scale, no hover/active surface variants; dark-theme palette ad hoc.
- Two parallel hand-written stylesheets outside the Tailwind build (`static/css/project-workspace.css` 31.6 KB, `static/css/ppm.css`) with their own `--project-*` tokens — drift risk.
- ~650 template class attributes mix raw Tailwind utilities with component classes → visual inconsistency.
- Interaction model fragmented: `<details>` popovers, one native `<dialog>`, one custom dialog (`project-task-dialog.js`), server-side tabs via querystring; no unified modal/drawer/toast/skeleton patterns.
- Icon sprite (`static/img/icons.svg`, ~37–74 symbols) hand-maintained, sparse coverage.
- Dark mode follows system only; no user toggle; no density setting.

## 3. Gap map vs commercial references

### Design foundation
| # | Gap | Reference |
|---|---|---|
| F1 | No full color scales (neutral 25–950, primary/semantic with hover/active); flat palette limits hierarchy depth | Jira/Atlassian, ServiceNow, Carbon (OpenPages) |
| F2 | No spacing or typography scale tokens; 4 heading sizes only; no eyebrow/caption/numeric variants | Carbon type scale, Atlassian |
| F3 | Only 2 shadows; no elevation levels distinguishing card / dropdown / popover / modal / sticky bar | Atlassian elevation, Carbon |
| F4 | Motion limited to 2 durations; no enter/exit transitions, no skeleton shimmer tokens | ClickUp/ServiceNow polish |
| F5 | No z-index scale (sticky bars, sidebar, popovers, modals risk collisions) | all |

### Components & patterns
| # | Gap | Reference |
|---|---|---|
| C1 | Tables: not sortable, no sticky headers, no row selection/bulk actions, no density toggle, no active-filter chips | Jira issue navigator, ServiceNow lists, OpenPages grids |
| C2 | No standardized page-header pattern (eyebrow/title/description/actions/tabs) — each of ~190 templates composes ad hoc | Jira/OpenPages object pages |
| C3 | No unified modal system; popovers via `<details>`; one custom dialog with bespoke focus code | ServiceNow/Jira dialogs & drawers |
| C4 | No toast system for async feedback (only page-load flash messages) | all |
| C5 | No skeleton/loading states; HTMX requests lack consistent pending indicators | ClickUp/Jira perceived performance |
| C6 | Empty states exist but inconsistent (no shared component, no no-results/error/permission variants) | all |
| C7 | Detail views are stacked panels — no two-column layout with summary rail, no status stepper in object header | Jira issue view, ServiceNow record |
| C8 | Forms: sticky actions exist, but no section anchor nav for long forms, no inline/async validation styling | OpenPages/ServiceNow forms |
| C9 | Metric cards good but no delta indicators/trend slot; CSS-only charts lack hover interaction | OpenPages/ServiceNow dashboards |
| C10 | Kanban cards minimal (no assignee avatar, due date, tag row); column headers lack WIP/count polish | Jira/ClickUp boards |
| C11 | Gantt (frappe-gantt) looks dated; toolbar and row list need modernization to approach MS Project feel | MS Project, ClickUp Gantt |

### Navigation & shell
| # | Gap | Reference |
|---|---|---|
| N1 | Sidebar: `<details>` accordions only — no collapse-to-icon rail, no active-trail emphasis, no section badges | ServiceNow/Jira sidebar |
| N2 | No global search / command palette (Cmd+K) — all references have one | Jira/ClickUp/ServiceNow |
| N3 | Notifications = bell + pill only; no notification center drawer | ServiceNow/Jira |
| N4 | No user-facing theme toggle (system-only) and no density setting | all |
| N5 | Topbar crowded; user menu minimal | ServiceNow |

### Process/consistency
| # | Gap |
|---|---|
| P1 | `project-workspace.css` / `ppm.css` outside token system; duplicate `--project-*` palette |
| P2 | Raw Tailwind utilities sprinkled in ~650 places instead of composed component classes |
| P3 | Icon coverage sparse; some hardcoded pt-BR strings bypass i18n (e.g. `templates/management/task_detail.html:35`) |
| P4 | Public portal (`templates/public/`) uses a divergent visual language; should inherit refined tokens |

## 4. Refactor plan

Execution rule: work in small end-to-end slices; after each phase run `npm run build` (css), `.venv/bin/python -m pytest tests -q` for affected areas, and relevant Playwright specs. Keep capability gating, i18n (`{% trans %}`), and CSP self-hosting intact. No new JS framework; any new lib must be vendored via `frontend/build.mjs`.

### Phase 0 — Design tokens & foundations (`frontend/tokens.css`, `frontend/app.css`)
1. Full color scales: `--gov-neutral-25…950`, `--gov-primary-50…900`, semantic scales (success/warning/danger/info/violet) with `-soft/-solid/-hover/-active` surface variants; re-derive dark theme from scales; verify every text/background pair ≥ 4.5:1 (use a locally available contrast checker).
2. Typography scale tokens: display/title-lg/title/body/body-sm/caption + weights and line-heights; apply to base layer in `components.css`.
3. Spacing scale (`--gov-space-1…12`, 4px base) and elevation scale (`--gov-elevation-1…4`: card, sticky, popover, modal) + `--gov-z-*` scale (base/sticky/sidebar/overlay/popover/modal/toast).
4. Motion tokens: durations (instant/fast/base/slow), easing set, keyframes (fade-in, slide-up, shimmer) honoring `prefers-reduced-motion`.
5. Density foundation: `--gov-control-height`, row padding, font-size driven by `[data-density=comfortable|compact]` (default comfortable).
6. User theme control: extend `templates/_preferences.html` + `static/js/theme.js` with light/dark/system choice persisted in localStorage, keeping the blocking pre-paint script.
7. Fold `--project-*` palette (from `project-workspace.css`) and PPM accents into the shared token set; both files consume `--gov-*` tokens (file split kept for now).

### Phase 1 — Component library (`frontend/components.css` + new partials)
1. **Page header**: `.page-header` component (eyebrow, h1, description, action cluster, optional tabs slot); add `templates/management/_page_header.html` partial; adopt on top ~20 screens.
2. **Buttons**: add subtle/ghost refinements, `.is-loading` busy state (spinner + aria-busy), consistent icon-only sizes.
3. **Tables**: sortable header pattern (`th a/button` + `aria-sort`), sticky header in `.ui-table-scroll`, row hover/selected states, checkbox column + bulk-action bar, `.ui-table-compact|comfortable` density variants, aligned numeric columns, actions-column menu via existing action-ui.js.
4. **Modal/drawer**: single native `<dialog>`-based component (`.ui-dialog`, sizes sm/md/lg + right-drawer variant) with focus trap/restore in a new `static/js/dialog.js`; migrate `project-task-dialog.js` custom dialog and `_work_board_dialog.html` onto it; keep `<details>` only for true disclosures.
5. **Toasts**: `_messages.html` extended to a stacked, auto-dismissing toast region (aria-live) reusable from HTMX responses (`HX-Trigger` header → toast in `app.js`).
6. **Loading states**: `.ui-skeleton` (shimmer blocks for tables/cards), `.ui-spinner`; wire `htmx:beforeRequest/afterSwap` to skeleton/pending classes in `app.js`.
7. **Empty state**: `templates/management/_empty_state.html` + `.empty-state` variants (no-data, no-results, error, permission) with icon, message, primary action.
8. **Badges/chips/avatars**: refresh badge with dot variant; add `.ui-chip` (filter chips) and `.ui-avatar` (initials, sizes) for assignees/users.
9. **Icons**: expand `static/img/icons.svg` to a curated, consistent stroke set (~80 symbols on 16/20 grid) covering chevrons, arrows, filter, search, sort, calendar, user, link, plus, check-circle etc.; add `.icon-sm/.icon-lg` sizing.
10. **Metric cards**: delta indicator (▲/▼ + tone) and optional sparkline slot; standard grid alignment.
11. Replace the most repeated raw-utility clusters in templates with the new composed classes (target: top 20 templates).

### Phase 2 — App shell & navigation (`templates/management/base.html`, `frontend/layouts.css`, `static/js/app.js`)
1. Sidebar: collapse-to-icon-rail toggle (persisted in localStorage), refined section headers, active-item trail (aria-current + accent bar), badge counts where data exists, smoother off-canvas transition on mobile.
2. Topbar: regroup into [context/scope] … [search, help, notifications, user]; add search trigger button (Cmd+K).
3. Command palette: `static/js/command-palette.js` — dialog listing navigation destinations (rendered server-side from `core/navigation.py` ROUTES into a JSON island) + recent pages (localStorage); keyboard-first, progressive enhancement, respects capability gating.
4. Notification center: bell opens a right drawer listing recent notifications with mark-as-read (reuse Phase 1 drawer + HTMX polling already used on job pages).
5. User menu: avatar dropdown containing profile, theme (light/dark/system), density (comfortable/compact), language, logout.
6. Restyle breadcrumbs and local-nav tabs (line tabs with optional count badges) to match the new header pattern.

### Phase 3 — Priority screen redesigns
1. **Executive dashboard** (`templates/management/dashboard.html`, `_dashboard_*.html`): new page header; KPI row with deltas; standardize chart legends/hover emphasis on CSS charts; risk matrix visual refresh (keep accessible table structure); consistent panel grid.
2. **List views** (start: `task_list.html`, `project_list.html`, `risk_list.html`, `compliance/program_list.html`, then roll out): page header + metric strip, filter chips for active filters, new table system (sorting where the view supports ordering, sticky header, density-aware), standardized empty states.
3. **Detail views** (start: `task_detail.html`, `project_detail.html`, risk/finding details): object header with status badge + workflow stepper, two-column layout (main content + summary/activity rail), unified timeline styling.
4. **Forms** (`form.html`, `_form_sections.html`, `_form_field.html`): sectioned long forms with sticky in-page section nav, refreshed sticky action bar with unsaved indicator, validation summary linking to fields (exists — restyle), guidance disclosure polish.
5. **Kanban** (`_task_board.html`, `project-workspace.css` → token-driven): card redesign (title, priority chip, assignee avatar, due date, tag row), column headers with count/WIP, collapsible columns, refined drag affordance (keep keyboard alternative intact).
6. **Gantt editor** (`_project_gantt.html`, `gantt-editor.js`, `--g-*` mapping): modernize toolbar (icon buttons + tooltips), align row list with new density tokens, refresh bar/milestone colors from new scales, refine grid lines and today marker toward MS Project look.
7. **Compliance/GRC** (`compliance/program_detail.html`, `grc/program.html`, dashboards): progress visualization refresh, risk treatment/disposition layouts aligned with new detail-view pattern.

### Phase 4 — Public portal alignment (`templates/base.html`, `templates/public/`)
1. Apply refined tokens/typography to portal header, nav, service cards, footer; keep the portal's simpler, editorial tone while sharing type/space/color scales.
2. Login (`registration/login.html`) and error pages (403/404/500) visual refresh.

### Phase 5 — Verification & hardening
1. Run `npm run build` and full `.venv/bin/python -m pytest tests -q`.
2. Run/extend Playwright suites: `frontend.browser.cjs`, `ui-refresh.browser.cjs`, `action-ui.browser.cjs` (axe), `navigation.spec.js`, `project-workspace.spec.js`, `gantt-editor.spec.js`, `work-boards.spec.js` at 390/768/1440px × light/dark; add visual snapshots for the 6 redesigned screen types.
3. Contrast audit of all new token pairs (light + dark) via the contrast-checker script; fix failures.
4. Keyboard-only pass on: sidebar rail, command palette, dialogs/drawer, toasts, sortable tables, kanban.
5. Update the current [frontend guide](../development/frontend.md) frontend section with the token scales and component conventions; fix hardcoded pt-BR strings found along the way.
6. Update any acceptance specs whose selectors change.

## 5. Constraints / non-goals

- No SPA/framework migration; no CDN assets; no change to URL structure, permission model, or HTMX architecture.
- Keep table-based accessible charts (no canvas chart library) — enhance CSS, don't replace semantics.
- No new backend endpoints except: notification list/mark-read JSON and (if needed) ordering support on specific list views.
- Portuguese-first copy maintained; all new strings via `{% trans %}`/`gettext`.

## 6. Suggested rollout order & checkpoints

Phase 0 → Phase 1 (foundation + components, no template churn yet) → Phase 2 (shell) → Phase 3 screens in order 2→1→3→4→5→6→7 → Phase 4 → Phase 5. Each phase ends green (build + pytest + targeted Playwright) before the next starts.
