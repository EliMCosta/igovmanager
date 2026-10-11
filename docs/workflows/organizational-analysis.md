# Organizational analysis scope

The **Analysis scope** selector narrows queries without granting or removing permissions on objects. The default is **All units in my scope**. An assignment in a given unit still allows hierarchical reading according to the resource policy; writing, approval and export keep their own rules. Configuration administration does not imply access to business data.

## Usage

- Select a unit, choose **Unit and subordinate units** or **This unit only** and press **Apply**. The root can also be selected. Search accepts code and name; **Include inactive units** allows historical queries.
- Copy the URL to reproduce a query. Each tab keeps its own scope. Opening a link does not change the preference used to start new queries.
- Lists that hold organizational records (compliance, guiding documents, indicators, governance bodies, publications, versions) show them in the same list as the units' records, marked **Organizational**. The **Coverage** filter narrows to **Units only** or **Organizational only**, with counts; a narrowed coverage is noted under the heading with **Show all**, and links to other pages start again from everything. Suppliers list the shared catalog, or only those with contracts in the scope. Percentages are still computed by the domain, without adding percentages across units.
- **Clear filters** keeps the scope. Changing the scope resets pagination and removes incompatible unit, project, contract, program and portfolio selections; search and ordering remain.
- Lists show 30 rows per page, with links to the first and last page. In the main lists, clicking a column header sorts (and reverses) the list; ordering follows the filters and resets pagination.
- Process improvement (BPM), PDCA, planning assurance, service management and architecture import forms use the same field layout as the other screens and confirm each save with a message; dates and times appear in the language's short format.
- Authorized details open even outside the scope, with a notice. Forms preserve the authorization of references and only suggest the chosen unit when it is an allowed target.
- **Mine** and **Following** show all authorized responsibilities. The **Unit in personal view** filter is independent. List, Kanban and counters use the same query as the active tab.
- Configuration and global processing pages explain that they have their own scope. Invalid scopes return an error with explicit recovery; they never silently widen the query.

## Development contract

`core/unit_scope.py` holds the immutable `UnitScope` context, the page classification and the partitioning policies. The order is **authorize → apply analysis to the collection → apply the coverage filter**. Use `authorized_queryset` for references, forms and authorization services; `scope_queryset` adds the analysis only where the request policy enables it.

| Parameter | Values and meaning |
| --- | --- |
| `scope_unit` | `all` or the UUID of a unit available to the user |
| `scope_mode` | `subtree` (default) or `own` |
| `scope_content` | `all` (default in partitioned collections), `local` (units only; default elsewhere) or `institutional` (organizational only) |
| `personal_unit`, `personal_mode` | Independent filter in the personal tabs |

Web collections without parameters redirect to an explicit URL, using the valid preference or `all`. Only the POST to the selection endpoint updates that preference. The API accepts the optional filter on collections; without parameters it keeps the previous authorized query and does not use the session to choose the scope. Details and operations receive no analytical restrictions.

Links are produced on the server with `scope_url` / `{% scope_link %}`; GET forms use `{% scope_fields %}`. HTMX fragments and redirects preserve the context. There is no link rewriting in the browser. JavaScript only improves search, simplifies the mode on leaf units and warns about modified forms. Without JavaScript, applying a scope on detail/form or configuration pages opens another tab, preserving unsaved data in the original tab.

Institutional classification is explicit: an empty `unit` field is not enough. Institutional compliance programs still require the existing global authorization. Multi-unit plans use intersection and `DISTINCT`. Relationships and derived records remain subject to the source authorization and domain restrictions.

Contract exports store `analysis_scope` (unit, mode, resolved units and coverage), filters and label in the parameters JSON. Processing reapplies the current read and export authorization; units created afterwards do not widen the requested set. Exclusions due to missing export permission are reported. Older requests with only `unit_id` are still accepted. The PDF and XLSX properties identify the scope; the request JSON keeps the metadata for all formats.

## Verification

- `tests/security/test_unit_scope.py`: the 22 existing cases, with the deliberately replaced expectations updated.
- `tests/security/test_analysis_scope.py`: independent URLs, modes, recovery, details, API, partitioning, personal responsibilities and revocation before export.
- `tests/acceptance/test_analysis_scope.py --run-browser`: Chromium, Firefox and WebKit; 390, 768 and 1440 px; English, Portuguese and Spanish; keyboard, 200% zoom, long names and selection without JavaScript.
- Local evidence: `artifacts/tests/analysis-scope/`, including screenshots, per-engine logs and axe results for the selector. These checks do not prove full accessibility conformance nor replace an evaluation with a real screen reader.

No data migration, new permission or org chart change is required.

### Evidence recorded on 2026-09-27

`pytest tests/security tests/integration -n8`: **4,357 passed**, including the 22 earlier scope cases; 57 warnings from the test suite. Run with the SQLite test settings. The earlier focused suite also passed (2,251 cases).

Browser: nine engine/width combinations, with three languages, keyboard, zoom, history, two tabs and form protection. The axe results on the selector reported no violations. Desktop, tablet, phone and zoomed screenshots were inspected; evaluation with a real screen reader remains pending.

Ruff, script syntax, template compilation, `manage.py check`, `makemigrations --check --dry-run` and `git diff --check` passed. There is no new migration and no changes staged in the index or committed for this delivery.
