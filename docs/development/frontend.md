# Frontend and localization

[Index](README.md) · [Documentation](../README.md)

## Web assets

`npm run build` compiles `frontend/app.css` with Tailwind CSS v4 into `static/css/govtic.css` and copies locked HTMX, Cytoscape, Frappe Gantt, Floating UI, and IBM Plex Sans assets into `static/vendor/`. Use `npm run watch:css` while developing or `npm run build:css` for CSS alone. Use complete utility class names in templates, Python, and JavaScript; concatenated names cannot be reliably extracted. The Dockerfile builds assets in its Node stage and copies them into the final image. Do not use CDNs: CSP allows scripts only from the application origin.

### Design system

`frontend/tokens.css` defines color scales `--gov-{neutral,primary,success,warning,danger,info,violet}-{50…900}`, semantic aliases such as `--gov-ink`, `--gov-muted`, `--gov-bg`, `--gov-surface`, `--gov-border`, `--gov-hover`, and `--gov-selected`, and their `[data-theme=dark]` overrides. It also defines spacing `--gov-space-1…12`, typography `--gov-text-xs…3xl`/`--gov-font-*`/`--gov-leading-*`, elevation `--gov-elevation-1…4`, layers `--gov-z-*`, and motion `--gov-dur-*`/`--gov-ease-*`. Use tokens instead of raw values. `[data-density=compact]` controls control heights and table padding. Users choose light/dark/system theme and density in Preferences through `static/js/theme.js` and `window.govticTheme`.

`frontend/components.css` provides `.page-header`, sticky `.ui-table`, sortable headers, selected rows, numeric/action cells, bulk action bars, native `dialog.ui-dialog` and drawer variants, toasts, skeletons, chips, avatars, and metric deltas. `static/js/dialog.js` handles `[data-dialog-open]`/`[data-dialog-close]`; toast entry points are `window.govticToast` and the HTMX `HX-Trigger` event `govticToast`. Empty states use `templates/management/_empty_state.html`. Icons come from the 24-unit stroke sprite `static/img/icons.svg`.

Follow `task_list.html` and `project_list.html` for page headers, active filter chips, sticky tables, numeric cells, and empty states. Detail pages use `.detail-layout` with a summary rail at widths of at least 1200px. Use the current components above; the [historical proposal](../archive/ui-ux-redesign-plan.md) is retained only for context.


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

## Extending an interface

Start from an existing page in the same domain and reuse its form, authorization, navigation, and component conventions. Django renders the primary page; HTMX can replace scoped fragments. Keep current filters, unit context, and return destinations in related actions. Do not rely on hidden controls to protect a backend operation.

Add browser dependencies through the locked npm manifest and [asset build](../../frontend/build.mjs), then reference local output from templates. Keep source CSS in `frontend/`; generated `static/css/govtic.css` is build output. Preserve CSP by avoiding remote scripts and unsupported inline behavior. Use complete utility classes so Tailwind can discover them.

Use labeled inputs, native buttons/links, visible keyboard focus, meaningful headings, and accessible error feedback. Dialogs must preserve focus behavior. Verify loading, empty, error, and permission states as well as populated screens. Check light/dark themes, compact density, narrow layouts, and supported translations where affected. Run [browser coverage](testing.md) for changed interactions after rebuilding assets; a successful CSS build does not establish correct interaction behavior.

## Quick navigation

The command palette (Ctrl/Cmd+K or `/`) lists the menu destinations the user may open and, from three typed characters, records returned by `/manage/search/?q=` (`governance/services/global_search.py`): up to five tasks, projects, contracts, risks, services and compliance findings each, using the list pages' own visibility and only for lists the user may read with their module enabled. Visited detail pages join the recent list. To add a record type, add a provider with its list route and read-rule key.
