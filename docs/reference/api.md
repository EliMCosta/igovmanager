# API usage

[Reference index](README.md) · [Integration protocols](integrations.md)

## Discovery and versioning

The ordinary REST API is rooted at `/api/v1/`. After authentication, its collection index provides registered resource links; `/api/v1/schema/` provides OpenAPI and `/api/v1/docs/` provides Swagger. Follow discovery and schema rather than constructing URLs from translated navigation labels. Collections mirror the management pages: a resource with its own pages lives at the same path under `/api/v1/` as under `/manage/` (for example `/manage/management/risks/policies/` and `/api/v1/management/risks/policies/`), and a record edited inside another page's module lives within that module (for example contract obligations at `/api/v1/portfolio/contracts/obligations/`). Global tasks use `/api/v1/tasks/`.

Routes are mounted from [API registration](../../config/api_urls.py), [governance resources](../../governance/api_urls.py), [work resources](../../work/api_urls.py), [compliance resources](../../compliance/api_urls.py), and [integrations](../../integrations/urls.py). Collections use trailing slashes; signed GLPI callbacks are separate routes. Fixed URLs remain English in all locales.

Generate a schema without production configuration:

```bash
DJANGO_SETTINGS_MODULE=tests.settings.sqlite ./.venv/bin/python manage.py spectacular \
  --validate --file /tmp/govtic-openapi.yaml
```

Keep generated schema files outside versioned documentation. Treat changes to paths, fields, actions, and error semantics as API changes even when the `/v1/` prefix remains unchanged. Coordinate consumers through the [release procedure](../operations/releases.md).

## Compliance evidence

`POST /api/v1/management/compliance/evidence/` accepts `application/json` and form data for evidence by URL, and `multipart/form-data` for uploaded files. Supply `title`, `url` (or a multipart `file`) and exactly one parent: `assessment` or `finding_action`. Assessment evidence also accepts `description`, `test_execution`, `erl_code`, `shared_with_descendants`, `supersedes` and `valid_until`. The endpoint applies the same scope, executor, workflow and file validation for every supported content type. Invalid JSON file values return HTTP 400; files must be uploaded with multipart. See the [MCP link-evidence example](mcp.md#adding-compliance-evidence-by-link).

## Authentication and CSRF

REST accepts two credentials: a browser session (below) for people, and a bearer token of a **service account** for other systems. There is no password, Basic or JWT login for the API.

### Service accounts and tokens

An administrator who manages users (global `settings.users.manage`) creates a service account in **Settings → API and MCP access**. The account:

- is a named, non-interactive user (`svc-<identifier>`, unusable password, hidden from people pickers); it cannot sign in through any login form;
- belongs to the administrator who created it. Ownership cannot be transferred, and only the owner issues its tokens. Any user administrator can revoke a token or deactivate the account. If deactivation is refused (open tasks, an occupied position, open projects), the account's tokens are revoked anyway;
- can do only what its role assignments allow. Assign roles from the account page (**Manage roles**), granting the least the integration needs.

A token is shown once, when issued, and expires after 30, 90, 180 or 365 days. Tokens are read-only unless **Allow changes** was ticked when issuing them. iGovManager stores only a SHA-256 fingerprint of the secret, plus its public key id, last use time and address.

```bash
curl -H "Authorization: Bearer gtc_sa_<key id>_<secret>" https://govtic.example/api/v1/
```

Bearer requests need no CSRF token and ignore any session cookie. Responses:

| Status | Meaning |
| --- | --- |
| 401 with `WWW-Authenticate: Bearer` | Unknown, malformed, expired or revoked token; inactive or deactivated account; or the owner is inactive or no longer administers users. |
| 403 | A valid token that cannot make this request: a write with a read-only token, or the account's roles/modules refuse it. |

Rotate a token by issuing a new one, switching the integration over, then revoking the old one. Changes made with a token are audited with source `API`, the service account as actor and the token's key id in the event metadata. Every rejected token is logged as the security event `ACCESS_TOKEN_REJECTED`.

### Browser sessions

Sign in through `/account/login/`; emergency local superusers must first complete individual MFA enrollment and thereafter submit their TOTP code. An authenticated session awaiting required MFA is not sufficient. Superusers cannot use tokens.

For browser code on the same origin, use the session cookie and obtain a current CSRF token from `/account/csrf/`. Session cookies are HTTP-only. Refresh the CSRF token after login because authentication rotates it. Send `X-CSRFToken` for POST, PUT, PATCH, and DELETE, with same-origin credentials and the expected Origin/Referer under HTTPS. Do not disable CSRF or place session cookies in shared scripts.

These examples run in the browser console after login, against records the current user may access:

```javascript
const response = await fetch('/api/v1/tasks/?page=1', {
  credentials: 'same-origin',
  headers: {Accept: 'application/json', 'Accept-Language': 'en'},
});
if (!response.ok) throw new Error(`Request failed: ${response.status}`);
const page = await response.json();
console.log(page.count, page.results);
```

For a permitted update, copy a writable field/action from the generated schema and use a disposable record:

```javascript
async function updateRecord(resourceUrl, changes) {
  const csrfResponse = await fetch('/account/csrf/', {credentials: 'same-origin'});
  if (!csrfResponse.ok) throw new Error(`CSRF request failed: ${csrfResponse.status}`);
  const {token} = await csrfResponse.json();
  return fetch(resourceUrl, {
    method: 'PATCH',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-CSRFToken': token},
    body: JSON.stringify(changes),
  });
}
```

Domain transitions may require dedicated actions rather than PATCH. Inspect the response status and body; an HTTP response from `fetch` is not automatically a success. Use separate signed [integration contracts](integrations.md) for machine callbacks instead of inventing a session-authentication bypass.

## Scope, pagination, and payloads

Authenticated users see only records allowed by capabilities, organizational scope, module availability, and domain participation. A list may be empty without granting detail/write authority. Cross-record references are validated against the caller's scope. An administrator of settings is not necessarily a business-domain approver.

Standard list endpoints use page-number pagination with a configured page size of 50:

```json
{"count": 0, "next": null, "previous": null, "results": []}
```

List rows can be lighter than the detail of the same record. Since 2026-09-24 the project list (`/api/v1/portfolio/projects/`) leaves out `tasks`, `outcomes` and `release_summary`; read them from the project detail.

Follow `next` until null; individual custom actions can return different response types. Filtering, sorting, writable fields, enums, action bodies, file uploads, and optimistic state preconditions are endpoint-specific and defined by the schema and service. Do not assume a universal `page_size`, search, or ordering override. Download filenames come from response headers.

### Positions, roles and visibility

An assignment (the owner of a control, finding, action, audit request, risk or process; a control's default reviewer; a test's default executor) takes a person (`owner`: user id) or, in `owner_holder`, `"position:<uuid>"` (whoever occupies the position, the vacancy passing to the deputy, the unit head and the units above) or `"role:<access role code>:<unit uuid>"` (everyone holding the role in that exact unit; any of them may act). It reads back as `owner` (the person who answers now, `null` for a role) and `owner_holder` (`{"value", "label"}` or `null`). Writing a person clears a position or role. A process owner takes a person or a position only. Assessments inherit the position or role of their control's defaults.

Campaigns, risks and processes take `visibility`: `UNIT` (default: who reads records of its unit), `TEAM` (its team: `team_users`, `team_holders` as above, and its responsibles), `UNITS` (who reads records of the `visible_units`) or `MODULE` (everyone who reads the module in some unit). Who manages records in its unit always sees it. A campaign's assessments, findings and evidence follow it. Change a campaign's visibility with `POST /api/v1/compliance/campaigns/<id>/visibility/` (program managers); risks and processes take these fields on their own `PATCH`.

## Errors and retries

The common DRF exception handler wraps most API errors:

```json
{"error": {"status": 400, "detail": {"field": ["Validation message"]}, "request_id": "request identifier"}}
```

`detail` may be an object or list. Validation normally returns 400; authentication/CSRF/capability failures generally return 403 with session authentication; inaccessible or missing records can return 404; protected deletion returns 409. Module-disabled exceptions return a direct `{"detail": "..."}` response. An unknown `/api/` path, and a 403 or 500 raised outside an API view, use the same wrapper with a text `detail`. Middleware responses, explicit custom responses, health endpoints, and signed callbacks do not necessarily use the wrapper. Localized messages are for display, not reliable machine error codes.

Retry safe reads after transient transport failures with a bounded delay. Do not blindly replay mutations or invent an `Idempotency-Key` header: no universal REST idempotency contract exists. Check the action's state/idempotency rules or reconcile its outcome first. A queued request is accepted work, not completed processing; use the returned resource/status and relevant workflow.

Sources: [REST settings](../../config/settings.py), [exception handler](../../core/api.py), [CSRF endpoint](../../core/views.py), [API hierarchy coverage](../../tests/integration/test_api_hierarchy.py), [schema coverage](../../tests/integration/test_api_schema.py).

### Optional analysis scope

Organizational collections accept `scope_unit=all|<uuid>` and `scope_mode=subtree|own`.
Resources with separate institutional content also accept `scope_content=local|institutional`.
Authorization is applied before the filter. Without these parameters the previous authorized
behavior is kept, regardless of the web preference. Details and mutations remain
independent of the scope. Invalid parameters return HTTP 400.
Veja o [contrato de análise organizacional](../workflows/organizational-analysis.md).

## Pages without records of their own

Every management page a person reads has an API at the same path, answering exactly whom the page answers, with its filters and data (MCP reads them the same way):

- Operation: `operation/audit/` (the audit trail, with `q`, `source`, `date_from`, `date_to`, `object`, `type`; each event's field changes and metadata), `operation/queue/` (jobs; `retry/`), `operation/exports/` (`download/`), `operation/pages/`, `notifications/` (`read/`, `read-all/`) and `search/`.
- Work and processes: `tasks/flows/`, `tasks/assignees/` (the people a person may assign, to resolve user ids), `portfolio/processes/monitoring/` with `<key>/` and `<key>/executions/`, `portfolio/processes/executions/<id>/`, `portfolio/processes/connectors/` and `portfolio/processes/reference/`.
- Compliance and finance: `management/compliance/tracking/`, `.../decisions/`, `.../effective-controls/`, `management/finance/accrual/`, `.../cash/`, `.../carried-over/` and `governance/controls/search/`.
- Architecture and topology: `governance/architecture/graph/`, `governance/architecture/matrices/` and `management/topology/matrix/`.

Page downloads are at the page's path too: `management/planning/artifacts/<id>/download/`, `management/planning/revisions/<id>/spreadsheets/<kind>.xlsx/`, `operation/publications/<id>/plan-preview.pdf/`, `portfolio/processes/reference/<key>/diagram/`, `portfolio/processes/<id>/reference/diagram/`, `management/finance/appropriations/export.xlsx/`, `management/finance/projection.xlsx/` and `management/topology/matrix/export.csv/`, each through its page's own download and checks.

Overview dashboards summarize records these and the other collections already return, and have no API of their own.

## Recurring work and action execution

See [Flexible execution](../workflows/flexible-execution.md) for endpoints, authorization, calendar semantics, job metrics, failure recovery and migration safeguards.

## Executable processes

`PATCH /api/v1/portfolio/processes/<id>/` sets `flow_type` (what the process runs for) as the page does; marking or unmarking `default_for_flow_type`, or changing `flow_type` of a default process, needs **Record flows** update, else 400 with the reason.

Operators of an executable process act through the API as on its pages: they start an instance (`POST /api/v1/portfolio/processes/<id>/instances/`), send a message (`.../messages/`; its `correlation_key` becomes the reference of an instance it starts, which operators and its tasks' titles show, so don't use personal data), cancel an instance (`POST /api/v1/portfolio/processes/instances/<id>/cancel/`), correct one of its variables before a retry (`.../correct/`, with `name`, `value` and `reason`), and retry or resolve an incident (`POST /api/v1/portfolio/processes/incidents/<id>/retry/` and `.../resolve/`). Whoever reads the process lists its instances and incidents, but only its operators get an instance's `variables` (on its own `GET`; `null` for the others, with sensitive keys masked) and an incident's `details` (`{}` for the others). Refusals: 403 for a caller who is not an operator; 400 for invalid input (a reserved variable name, a field the start form lacks or an empty required one, a reserved `Idempotency-Key`) or an action the instance does not allow now (a retry or a correction without a retryable incident); 409 for a process that cannot start or several waiting instances; 404 when no instance waits for a message; 422 for an `Idempotency-Key` reused with another message. See [Executable processes](../workflows/executable-processes.md) for who may call them and what they return.

## Process steps

`GET /api/v1/portfolio/processes/<id>/steps/` shows a process as a list of steps, as its page's steps editor does: those of its draft, else of the version in force, with `draft` (`id`, `version`, `semver`, `url` of the editor; `null` when there is none), `in_force`, `steps`, `responsibilities`, `margin`, `problems` (why the model is not a list of steps, for one drawn in the modeler) and `publish_blockers` (what keeps the owner from publishing the draft without review). Whoever reads the process may call it. `POST` replaces the draft's steps, opening a simplified edit when there is none, and answers with the same body: the BPMN model, its diagram and the steps' codes are generated. Each step takes `name`, `performer` (`starter`, `owner`, `binding:<responsibility key>`, `user:<id>`, `position:<id>`, `role:<id>` or `capability:<code>`), and optionally `code` (from `GET`, to keep a step), `unit`, `duration`, `due_days`, `predecessors` (step numbers counted from 1 in the list, or codes; omitted: the step before; `[]`: starts with the process; several steps after one run in parallel), `template`, `decision`, `separate_from`, `evidence_required` and `description`; `responsibilities` (`name`, optional `key` and `default` pool), `margin` and `version` (the draft's, to refuse overwriting a newer edit) are optional. The choices are checked as the editor offers them in the caller's scope. Publishing stays on the process page. Refusals: 403 for a caller who may not edit the process's steps; 400 with the errors of each refused step or responsibility (the list in order), for a category or process group, a model drawn in the modeler, an improvement past design or an outdated `version`; nothing is saved then. Errors of a step's fields and its unknown predecessors come in the same answer; a dependency cycle is named once they are fixed. `GET .../steps/?choices=true` adds, for whoever may edit the steps, `choices`: the `performers` (`{value, label, group}`), `capability_pools` (codes, for `capability:<code>`), `units` and `templates` (with the `decision_fields` each offers) the editor offers them; a responsibility's `default` takes a `role:<id>` performer or a capability pool. `GET /api/v1/portfolio/processes/choices/` gives, to whoever creates processes, the `units`, `categories` and `parents` the process form offers them (`{id, label}`). This lets an [MCP client](mcp.md) draft processes: create them with `POST /api/v1/portfolio/processes/`, then post their steps.

## Governance lifecycle actions

Standalone BPMS starts also accept `responsibilities` and optional `target_date`. On `portfolio/processes/instances/<id>/`, `suspend/` and `resume/` take `reason`, and `responsibility/` takes `key` and `value`. Detail `responsibilities` and `target_date` are redacted for callers who cannot read instance data, like `variables`; `business_key` and `subject` remain operator-only.

Governance lifecycle parity includes `POST management/changes/<id>/complete/` with `outcome` (`IMPLEMENTED` or `FAILED`) and `reason`, `POST portfolio/contracts/<id>/request-renewal-planning/`, and the BPM improvement lifecycle collections `portfolio/process-cycles/` (`POST`, `PATCH`, `refer/`, `adopt/`, `verify/`, `register-version/`, `redesign/`, `defer/`, `resume/`, `cancel/`), `portfolio/process-models/` (`POST`, `PATCH`, `submit/`, `approve/`, `return/`) and `portfolio/process-referrals/` (`fulfil/`, `decline/`, `waive/`). These call the domain services, preserving planning gates, separation of duties, duplicate-request protection, notifications and audit attribution. MCP's `write` tool uses these same paths.

## Processes in projects

The project's Processes tab has its API under the project: `GET /api/v1/portfolio/projects/<id>/processes/` lists the project's instances, running first, to whoever reads the project detail: process name and code, `reference`, `version` and `in_force_version`, `state`, `delivery`, `responsibilities`, `current_elements`, `open_tasks`, the kinds of the open `incidents`, and `variables` only for the process operators and the project manager (`null` for the others). `POST` on it starts a process (`process`, `reference`, `delivery`, `responsibilities` as `{key: "user:<id>" | "role:<id>" | "capability:<code>"}`, `variables`, `start_key`) and answers 201 with the instance, or 200 with the first instance when the `start_key` was already used. `POST .../processes/<instance>/cancel/` (`reason`) and `.../processes/<instance>/responsibilities/` (`key`, `value`) cancel an instance and change who performs; the project manager and the process operators may call them. Refusals: 404 for a project the caller can't see, or an instance id that is malformed, unknown or of another project; 403 for a caller who can't read the project detail, for a start by anyone but the project manager (its manager holding **Manage projects** execute in the project unit, not its creator), and for a cancel or a change of who performs by anyone but the project manager or a process operator; 400 for invalid input (with the field) and for a start the project or process does not allow now, such as a version not available for projects or a paused project (with the reason). See [Executable processes](../workflows/executable-processes.md#processes-in-projects).

## Finding retests and risk triage

To open a targeted reassessment, pass the finding UUID in `finding` when creating a compliance campaign. Select controls of the finding from the program's active baseline. Each created assessment carries a `finding_retest`. The executor updates its `corrected_at`, `tested_at` (ISO 8601 timestamps), `result` (`PASS` or `FAIL`), `notes` and `evidence` (UUID). Register the evidence in that assessment using the existing evidence endpoint. An independent approval freezes the retest and its evidence together with the assessment.

For a deficient assessment whose risk is still unidentified, send `risk_triage_reason` and `risk_triage_due_date` through the assessment update API before submission. The approval opens the GRC support task. Use the existing finding risk endpoint to link risks and complete triage.

In `POST /api/v1/management/risks/{id}/add-mitigation/`, send `finding_action` (UUID) to use an open corrective action from a finding linked to the risk. The response includes `id` of the link and `finding_action`. Standalone mitigation accepts `title`, `description`, `assignee` and `due_date` and returns `task`.
