# Frontend and localization

[Index](README.md) · [Documentation](../README.md)

## Web assets

`npm run build` compiles `frontend/app.css` with Tailwind CSS v4 into `static/css/igovmanager.css` and copies locked HTMX, Cytoscape, Frappe Gantt, Floating UI, Inter and IBM Plex Mono (medium only) assets into `static/vendor/`. Use `npm run watch:css` while developing or `npm run build:css` for CSS alone. Use complete utility class names in templates, Python, and JavaScript; concatenated names cannot be reliably extracted. The Dockerfile builds assets in its Node stage and copies them into the final image. Do not use CDNs: CSP allows scripts only from the application origin.

### Design system

Inter is the shared interface face, with locally hosted variable normal and italic fonts. Keep the current type scale, regular body text, medium navigation/actions, semibold headings and tabular figures in numeric cells. Record codes retain IBM Plex Mono at medium weight.

`frontend/tokens.css` defines color scales `--gov-{neutral,primary,success,warning,danger,info,violet}-{50…900}`, semantic aliases such as `--gov-ink`, `--gov-muted`, `--gov-bg`, `--gov-surface`, `--gov-border`, `--gov-hover`, and `--gov-selected`, and their `[data-theme=dark]` overrides. It also defines spacing `--gov-space-1…12`, typography `--gov-text-xs…3xl`/`--gov-font-*`/`--gov-leading-*`, elevation `--gov-elevation-1…4`, layers `--gov-z-*`, and motion `--gov-dur-*`/`--gov-ease-*`. Use tokens instead of raw values. `[data-density=compact]` controls control heights and table padding. Users choose light/dark/system theme and density in Preferences through `static/js/theme.js` and `window.govticTheme`. Each device stores the choice in `localStorage`; in the management shell it is also saved on the person's profile (`POST /account/preferences/`), and the shell renders it as `data-theme-choice`/`data-density` on `<html>`, so a new device opens with it before first paint. Projects (list or Gantt) and Tasks (list or Kanban) remember the last view for the session.

`frontend/components.css` provides `.page-header`, sticky `.ui-table`, sortable headers, selected rows, numeric/action cells, bulk action bars, native `dialog.ui-dialog` and drawer variants, toasts, skeletons, chips, avatars, and metric deltas. `static/js/dialog.js` handles `[data-dialog-open]`/`[data-dialog-close]`; toast entry points are `window.govticToast` and the HTMX `HX-Trigger` event `govticToast`. Empty states use `templates/management/_empty_state.html`: pass `filtered=True` when the filters emptied the list (it says so and offers Clear filters, to `clear_url` or else the filter bar's clear link), and `action_url`/`action_label` for the create action, set only when the person may create. Icons come from the 24-unit stroke sprite `static/img/icons.svg`.

Follow `task_list.html` and `project_list.html` for page headers, active filter chips, sticky tables, numeric cells, and empty states. Detail pages use `.detail-layout` with a summary rail at widths of at least 1200px. Use the current components above; the [historical proposal](../archive/ui-ux-redesign-plan.md) is retained only for context.

The management workspace uses one reading surface. Narrative and collection panels inside a detail layout, and full-width sections on record pages, use spacing and section rules instead of nested card outlines. Form panels retain their field and sticky-action layout without an outer card. Metric groups in record summaries, Tasks and PPM use plain cells; meaningful card groups and table boundaries remain. Reserve elevation for transient surfaces such as menus, dialogs, drawers and drag previews. Keep the existing body/table type sizes and density preferences.

Render contextual navigation after the page heading: override the management base's `local_navigation` block with an empty block, then include `_local_navigation.html` immediately after the header. Primary navigation and content tabs use an underline, secondary module destinations use a neutral selected background, and list/Kanban/Gantt switches use a segmented control. The sidebar highlights the current destination; its containing branch does not need another filled background. Preserve each navigation region's label and current-item semantics.

The topbar's Help control opens one contextual dialog with the journey, its terms, and the authorized workflow references. Its ordinary link still opens the matching help-center section when scripts are unavailable. Do not repeat these generic guides below individual page headers. Keep an action, its owner, deadline, returned reason and actual blocking errors in the working area; make future stages, definitions, historical requests and other people's work available through labelled disclosures with a visible count or current stage. The shared dialog keeps keyboard focus inside, supports Escape and restores focus to its opener. Scrollable help content is keyboard reachable.

The Help Center uses a native disclosure for each topic. Filtering searches the complete topic text, including closed topics. Direct links open their topics, and each topic remains keyboard operable, with or without JavaScript. Process details and role permissions use the same native disclosure pattern for secondary navigation and detailed permissions; primary actions remain visible.

Workflow reference outlines keep each activity and task link. When the first task immediately repeats its parent activity's instruction verbatim, show that text once under the activity; keep distinct task instructions and the task's own detail page. This is a rendering-only decision on a copy, including for frozen reference snapshots.

In planning, the current revision remains in the record header; the revision picker opens on demand and retains the same form, filters and scope. Show the first open monitoring period and its responsible person directly, with remaining periods reachable by keyboard. In contracts, the prioritized monitoring item appears once, including its period and return reason; other actionable work stays visible and the count of work awaiting others opens its full list. These are presentation rules and do not change the domain's priorities or permissions.

The public portal repeats its catalog shortcuts only while the header menu is collapsed. The login uses a single column focused on credentials, retaining the contingency TOTP disclosure, errors, session-expiry notice and recovery guidance.

### Action icons and functional colors

Use `_action_icon.html` with `name` and a translated `label`. It renders a decorative SVG and a real text label; optional `action_context` adds the record or filename to the accessible name. Keep contextual `aria-label` values consistent with that complete name. The registered glyphs are shared with JavaScript through `_action_icon_templates.html`, in both application shells. New glyphs belong in the existing action registry; do not introduce an icon library or infer an action from its displayed text.

- Primary actions (create, save, submit, attach) and institutional decisions (approve, reject, publish, archive, pay) keep visible text alongside their icon. Navigation, filters and empty-state guidance retain their labels.
- Repeated edit, download and copy actions can use `ui-button-icon`. Add `data-action-touch-label` to show their label on narrow screens or coarse pointers. Give repeated controls a record-specific name. Close, pagination and fullscreen controls may stay icon-only.
- Use neutral secondary buttons for utilities, blue `ui-button-primary` for the principal action, soft green `ui-button-success` for approval/completion, soft amber `ui-button-warning` for attention, and `ui-button-destructive` for destructive choices. Reserve solid `ui-button-danger` for destructive confirmations. Never convey a state using color alone.
- An explicitly opted-in group with `data-action-overflow data-action-limit="3"` keeps three direct actions and moves the remainder into More actions. Rows use `data-action-row data-action-limit="2"`; their opener is an accessible ellipsis. Mark the next workflow step with `data-action-keep`. Required workflow steps, existing submenus and forms with editable fields stay directly available even if the normal limit is exceeded. Read-only groups produce no empty menu.
- Existing `data-action-menu` and `data-action-menu-scope` contracts still work. Secondary actions retain their native links, forms, CSRF fields and confirmation attributes. Destructive choices move to the end with a divider. A details-based form opens as a labeled panel outside the popup. Labels remain visible inside menus.

`GovActionUI.setIcon(control, name, label)` changes the glyph and accessible label while preserving presentation classes, disabled/busy/pressed state and event handlers. JavaScript-created actions must choose an icon explicitly. `updateLabel` synchronizes the label and tooltip. HTMX initialization and cleanup remain idempotent. Tooltips open on focus or hover and close with Escape; essential explanations must remain in visible content or a labeled menu on touch.

When a tooltip repeats the control's accessible name, it is visual only: exposing the same text as a description makes a screen reader repeat it. A tooltip with additional information remains an accessible description. For repeated records, include the record title or filename in the accessible name of each action, including destructive actions and actions inside menus; the visible label can remain concise.

Keep reasons for unavailable actions visible and associate them with the control; a disabled button cannot reliably reveal a tooltip. When JavaScript creates and later removes or replaces controls initialized by `GovActionUI`, call `GovActionUI.dispose` before removing them and initialize replacements. Actions that remain available without JavaScript must retain distinguishable visible labels.

Action targets are at least 40 CSS pixels, including compact density, and 44 on touch/narrow screens. Verify themes, translations, keyboard focus, 200% text, menu recovery and actual submissions after changing actions. The action-browser suite records a 108-case browser/language/width/theme/density matrix with measured text contrast, alongside representative page screenshots.

Keep the chrome quiet so the data leads:
- Links use the medium weight. Inside running text (`p`, `li`, `dd`, hints, alerts) a plain link is underlined, so it never relies on colour alone; chart legends are exempt.
- In a table, the row's first linked cell is its title, in ink. Links after it (references, counts, actions) keep the accent. Every link takes the accent and an underline on hover and focus.
- Table headers are sentence case and muted, without a background band.
- A plain `<details>` (`.panel`, `.feature-workflows`, or no component class) shows a chevron. Components with their own indicator style their summary themselves.
- A metric tone marks the card with a dot before the label and the value in the tone's colour, never a tinted card.
- In the management shell, the account menu's Preferences item opens the panel. The topbar has no second button.
- A record's code renders through `{{ value|record_code }}`, in IBM Plex Mono at one weight: in eyebrows, list cells, titles and related rows. Organization unit codes and page numbers stay in the text face. Where markup cannot go (`<title>`, `<option>`, attributes), use the plain value.
- The topology graphs (`static/js/topology.js`) take their colours and font from the tokens, `--topology-*` for the node kinds, and redraw when the theme changes. Labels sit on the canvas colour, so no edge crosses its text.

Record pages share one anatomy, with `risk_detail.html` as the reference:
- **Header:** the eyebrow carries the record's code; the H1 follows. The metadata line shows status badges, then the facts as plain text separated by dots. A link keeps its underline.
- **Next action:** a thin strip. Its label shares the first line with the compact stepper; the step, who is in charge and what still blocks it follow below. A planning gate on the same page lists only what the strip does not.
- **Layout:** the record's content sits in `.detail-layout`.
  - The summary rail (`.detail-layout-rail`, first in the DOM) holds the metric cards (`.record-metrics`) and the short facts.
  - The main column leads with the narrative (description, plan, notes), then the collections, history and comments.
  - From 1200px wide, the rail sits beside the main column and stays in view. A rail taller than the viewport sticks by its bottom edge.
  - Wide tables (five or more columns, monthly schedules, financial entries) stay full width after the layout.
- **Generic field lists:** a view that renders a record's fields in a loop passes its long texts apart, as `narrative`. They lead the main column; the short facts go to the rail.
- **Collections:** each shows its count and is a `<details class="panel">`, collapsed when it has more than five items. A list that is the page's own subject, such as a campaign's assessments, stays open. Rows with a few attributes are a compact table.
- **Repeated notices:** a notice that would repeat on every row becomes a short marker on the row and one note after the list.

Overviews (`dashboard.html` and the compliance dashboard) share one anatomy:
- **Headline figures:** one strip (`.dashboard-kpis`) of `_stat_card.html` cells, with the priorities below it as the main block.
- **Zeros:** a count at zero that would flag attention when raised (its KPI has `tone: "default"`, or a planning metric has `attention: False`) leaves the strip. It joins the strip's last cell instead, "Nothing pending:" (`_dashboard_clear.html`).
  - The view lists those counts in `kpis_clear` and `planning_clear`.
  - A figure keeps its cell when it has a tone of its own (indicators without a measurement), is a percentage, or counts an inventory.
  - Set `clear_detail` when the detail is a fact of its own, so the line keeps it.
- **Distributions:** a donut needs three categories with records (`chart.donut`); with fewer, the total and one stacked bar (`_dashboard_bar.html`) show the share.
  - Every key uses `_dashboard_legend.html`: each count beside its label, and categories without records muted and unlinked.
- **Risk matrix:** only cells with risks take their level's colour, and the levels key beside it gives the count per level.
- **Rows:** charts pair up from 1024px wide. A chart alone in its row takes the whole row.

Lists and work views:
- **User directory:** the desktop remains a table. On phones its records use `.operational-table` cards so position, origin, roles and status stay visible together; `.user-list-table` retains visible name/status sort links and screen-reader column headers. Sorting must keep the current query and scope while resetting pagination.
- **List filters use explicit Apply.** GET forms carry `data-filter-manual`: editing choices keeps a draft until the person submits. Active chips continue to describe the displayed results.
  - Put one `management/_filter_apply.html` immediately after the search field, outside the disclosure, so applying a search never requires opening Filters. Keep the optional Clear filters link inside `.filter-options-body`; an empty footer is hidden. Forms without a search field may keep their Apply action inside the disclosure.
  - Forms without a filter disclosure retain a visible submit action; Enter in the search field also submits. Preserve specialized action labels such as Explore when they describe what the form does.
  - Keep record creation, exports, view switches and applied-filter chips outside the filter panel. Preserve repeated query values, analysis context and the current view when applying or clearing.
  - Put applied-filter chips immediately after the Filters disclosure in the toolbar, before record creation and view actions. Chips wrap beside or below Filters on narrow screens and continue to show only the applied state.
  - A lone context selector, such as the fiscal year, can still use `data-auto-submit`.
- **Deadlines:** `{{ date|due_hint }}` beside the date says "5 days overdue", "Due today", "Due tomorrow" or "Due in 3 days". It says nothing more than a week ahead. Show it only for open records.
- **Kanban cards** (tasks, project and Scrum boards) are on neutral columns; the status colour stays in the heading dot.
  - A card holds an optional context line (the parent), the title, and one meta line: high or urgent priority, context, owner avatar, date and its hint.
  - Its actions stay in `details.project-card-actions`. The summary is the ⋯ button in the corner, named by an `sr-only` label, and the panel opens under the meta line. The project board's drag handle sits beside it.
  - On pointer devices both appear on hover or focus.
- **Phone cards:** below 768px (or 1100px of main column for `.operational-table--wide`), a row is a card.
  - The record title (the cell with `.record-link`) takes the first line, and the other cells follow on one wrapping meta line separated by dots.
  - Numeric and date cells (`.ui-cell-numeric`, `.text-end`) keep their `data-label` before the value. Mark another cell `.ui-cell-labelled` when its value needs the label too, as the risk levels and the contract end date do.
  - A value that ends a wrapped line hides its dot: `static/js/app.js` marks it `data-line-end` when the card's layout changes.
  - Sortable operational tables keep their header links visible above the cards. Those links retain the active filters and scope just as they do on desktop.
- **Notifications** use `management/_notification_item.html` in the drawer and on the list page.
  - The page groups them by day (`day_heading`). Within a day, times read relative (`ago`).
  - An unread notification carries a dot and a check that marks it read. "Mark all as read" sits at the top of both.
  - Read actions return to the `next` list page, or refresh the drawer over HTMX.


## English source language and translations

English is canonical for source strings, identifiers, maintained documentation, and fixed URL paths. Keep user-facing strings in gettext/`gettext_lazy`, template translation tags, or JavaScript gettext. Portuguese and Spanish remain translated interfaces; language preferences do not change routes.

Each language has one mapping file, `locale/<Django locale>/LC_MESSAGES/django.po`, shared by server and JavaScript messages. Adding this file registers the language automatically after the normal build and restart; no settings change or per-language migration is needed. Use Django locale directory names such as `fr` or `zh_Hant`. English remains the source and fallback. The language name is derived from Babel.

After editing source messages, update and compile the catalogs:

```bash
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py makemessages -l pt_BR -l es --no-location --no-obsolete --ignore=.venv --ignore=node_modules --ignore=static/vendor --ignore=fixtures --ignore=test-results --ignore=playwright-report
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py compilemessages
```

To rename a msgid that turns out to be a false friend or otherwise wrong (across both catalogs and the source literals that use it), write a tab-separated file of `old<TAB>new[<TAB>pt[<TAB>es[<TAB>glob]]]` rows — blank lines and `#` comments are ignored, and an optional trailing `glob` restricts the rename to matching repo-relative paths (for example, only task templates) — then run:

```bash
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py rename_messages rows.tsv
```

This rewrites the matching `gettext`/`{% translate %}` literals in `.py`, `static/js`, and templates, and copies the `old` catalog entry to `new` in both catalogs: pt_BR keeps its msgstr, es is marked fuzzy unless the row gives an `es` override, and `old` is left in place. It reports, without rewriting, hits in `tests/`, model/field labels (`verbose_name`, `help_text`; these need a migration), and `{% blocktranslate %}` bodies. Afterwards, run the `makemessages --no-obsolete` command above to drop the now-unused `old` entries, review the es fuzzies the rename introduced, then `compilemessages`. See [the glossary](../architecture/glossary.md) for the EN/pt_BR/es terminology table and a snippet to find rename candidates.

Review new and fuzzy messages rather than accepting guessed translations. Preserve historical migrations, original-value lookup tables, existing record slugs, stored enum codes, user content, and official names. Localized assertions and explicit language fixtures may contain Portuguese or Spanish. Route tests cover English URLs in all supported locales.

### UI copy

- **Sentence case** for labels, buttons, headings and titles ("New contract", "Edit role assignment"). Acronyms and proper names keep their form (SCF, GLPI, LDAP).
- **Name each place once.** The page eyebrow names the menu item; the H1 and `<title>` name the active tab or page in the menu label's words. Where the breadcrumb already names the menu, the eyebrow stays hidden. Only a page whose URL names a record, its detail or a page under it, shows the eyebrow (`management_navigation.record_page`), and there it carries the record's code.
- **One term per concept**, as the [glossary](../architecture/glossary.md#ui-terminology-en--pt_br--es) lists. Assessment is for controls and risks; Evaluation only for supplier and contract performance. Use Organizational in the interface; Institutional only inside a feature name (institutional calendar, institutional context).
- **No Portuguese terms or acronyms in English:** WBS, not EAP; SLA, not IMR; MCR, not RCM; audit request, not diligence. Each catalog keeps its own official terms.
- **Counts agree with their number:** use `{% blocktranslate count %}`, `ngettext` or `npgettext`, never a fixed plural noun after a number.
- **Selects start with "Select…"**, not Django's `---------`.
- **Panel intros stay short:** at most two sentences. Rules and background belong in the Help Center.
- **Name the action the user takes** with the verb its button shows; a hint quotes the button label exactly.

## Extending an interface

Start from an existing page in the same domain and reuse its form, authorization, navigation, and component conventions. Django renders the primary page; HTMX can replace scoped fragments. Keep current filters, unit context, and return destinations in related actions. Do not rely on hidden controls to protect a backend operation.

Add browser dependencies through the locked npm manifest and [asset build](../../frontend/build.mjs), then reference local output from templates. Keep source CSS in `frontend/`; generated `static/css/igovmanager.css` is build output. Preserve CSP by avoiding remote scripts and unsupported inline behavior. Use complete utility classes so Tailwind can discover them.

Use labeled inputs, native buttons/links, visible keyboard focus, meaningful headings, and accessible error feedback. Dialogs must preserve focus behavior. Verify loading, empty, error, and permission states as well as populated screens. Check light/dark themes, compact density, narrow layouts, and supported translations where affected. Run [browser coverage](testing.md) for changed interactions after rebuilding assets; a successful CSS build does not establish correct interaction behavior.

## Quick navigation

The command palette (Ctrl/Cmd+K or `/`) lists the menu destinations the user may open and, from three typed characters, records returned by `/manage/search/?q=` (`governance/services/global_search.py`): up to five tasks, projects, contracts, risks, services and compliance findings each, using the list pages' own visibility and only for lists the user may read with their module enabled. Visited detail pages join the recent list, with the icon of the page that lists them. To add a record type, add a provider with its list route and read-rule key; its results take the icon of that list's menu entry.

Before the destinations, the palette offers actions (`command_palette_actions` in `core/navigation.py`, the `command-palette-actions` island): creating a task or a risk when the user may, changing the analysis scope, and switching the theme. An action with a `url` opens it; one with an `action` runs in the page (`static/js/command-palette.js`). From 1200px wide, the topbar shows the palette's opener as a search field with its shortcut.
