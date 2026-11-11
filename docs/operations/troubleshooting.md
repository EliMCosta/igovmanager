# Troubleshooting

[Operations index](README.md) · [Configuration](../reference/configuration.md) · [Administrative commands](../reference/commands.md)

## Establish the affected environment

Record the image/revision, Compose project, selected overlays, timestamps, and request/job identifiers. Use the same protected environment file and container-owning account as deployment. Do not print resolved production environment or full Compose configuration into shared logs: those can contain credentials.

For corporate-proxy production, basic inspection is:

```bash
podman compose --env-file /etc/govtic/production.env -f compose.yml ps
podman compose --env-file /etc/govtic/production.env -f compose.yml logs --tail=100 web worker proxy
```

With Docker, use `docker compose` with the same arguments. Add the TLS/integration overlays actually deployed. Acceptance uses `-f compose.acceptance.yml`. Do not mix its fixtures or project with production.

## Startup and authentication

| Symptom | Check | Resolution |
| --- | --- | --- |
| Missing signing/encryption key | Was `.env` explicitly loaded? Are inline/file key options both set? | Follow [local setup](../development/setup.md); configure one valid ring. Do not replace keys while retaining encrypted data. |
| Cannot connect to PostgreSQL | Host/port, container readiness, selected credentials | Local Python needs a published loopback port; stock production PostgreSQL has none. Change both mapping and `POSTGRES_PORT` if occupied. |
| Initialized DB rejects new password | Environment changed but existing volume retained | Change the database role password through authorized administration, or deliberately reset only disposable data. |
| Local HTTP redirects to HTTPS / secure cookies fail | `DJANGO_DEBUG`, redirect setting, proxy path | Use the local debug environment. For production, repair forwarding trust and HTTPS instead of disabling security. |
| `DisallowedHost` or CSRF rejection | Public host/origin, `Origin`/`Referer` preservation, and forwarded scheme; rotated CSRF token | Match host and complete HTTPS origin, ensure the WAF/centralized proxy preserves `Host`, `Origin`, `Referer`, and overwrites `X-Forwarded-Proto: https`, refresh CSRF after login, and submit same-origin cookies. |
| All users hit `429` or login throttling together | `client` field in `logs proxy` shows the WAF or centralized proxy IP instead of individual client IPs | Restore the real client IP at the centralized proxy (`X-Forwarded-For $remote_addr`) or configure `UPSTREAM_PROXY_CIDR` / `nginx/real_ip.conf.template` for every trusted WAF/proxy hop; see [reverse proxy](deployment.md#5-reverse-proxy-and-client-addresses). |
| BPMN save, rich text, or upload fails with `403`/`413`/`504` and no `request_id` in `logs web` | Upstream WAF or centralized proxy blocked or timed out the request before it reached iGovManager | Allow `257m` request bodies and `90s` read timeouts upstream, disable WAF script injection (blocked by CSP), and tune OWASP CRS / ModSecurity XML and expression rules on `/manage/portfolio/processes/` and `/api/v1/portfolio/processes/`; see [WAF rules](deployment.md#web-application-firewall-waf). |
| API, MCP/OAuth, or HTMX receives HTML error or bot-challenge pages | WAF interstitial/CAPTCHA or proxy error interception (`proxy_intercept_errors`) | Pass upstream `204`/`401`/`403`/`404` responses and `WWW-Authenticate` / `HX-Redirect` headers untouched, and exclude `/account/`, `/api/`, `/mcp`, `/oauth/`, `/.well-known/`, `/integrations/`, and `HX-Request` traffic from bot challenges. |
| LDAP login rejected | TLS, stable subject/provider, normalized DN mapping, existing units, segregation | Correct the directory/configuration mismatch and retry a permitted test identity. Do not disable certificate verification. |
| Emergency account requires enrollment/reset | Individual authorization, expiry, attempt count, existing credential | Use [bootstrap recovery](../reference/commands.md#emergency-administrator); old shared TOTP settings cannot enroll a user. |
| MFA code rejected | Clock synchronization and whether code was already consumed | Wait for a new code and correct clock drift; do not remove MFA enforcement. |
| Authorized-looking user sees empty lists or 403 | Read/write capabilities, unit scope, module availability, formal membership | Inspect actual assignments and workflow requirements. Read reaches subordinate units, but acting there needs an assignment in that unit. A selector choice or hidden menu does not grant access. |

## Jobs, files, and integrations

| Symptom | Check | Resolution |
| --- | --- | --- |
| Report/import never completes | Worker heartbeat, due time, attempts, job state | Restore worker/database connectivity; inspect failure source and retry through authorized controls. Avoid repeated enqueueing. |
| Job becomes `DEAD` | Exhausted attempts, deterministic input/handler error | Correct the cause before an authorized retry. Handlers must tolerate replay. |
| `bpms.signal` job fails or becomes `DEAD` | Processes module disabled (the job error says so) | Process instance steps fail on purpose while the processes module is disabled, so no signal is lost. Enable the module again, then retry the job from the queue. |
| A process instance shows an HTTP incident | The incident's status and answer (its details, for the process's [operators](../workflows/executable-processes.md#who-sees-instance-data)), the connector (enabled, origin in `BPMS_ALLOWED_ORIGINS` or `BPMS_ALLOWED_PRIVATE_ORIGINS`), DNS and the receiver | Fix the cause, then Retry: it sends a new attempt with a new `Idempotency-Key`. A `bpms.http` job never fails on a call error; it fails only while the processes module is disabled, before sending. See [process connectors](../reference/integrations.md#process-connectors). |
| A record event did not start its process | The start event's version is not in force, the process is suspended or retiring, the write raised no such event (only a creation, a state field taking the value or a task getting a new assignee raises one, and never the engine's own writes nor a change of a process task), the day of a date event came more than six days before the daily `bpms.date_starts` job ran or the record is in an ended state, the record is outside the process unit and the units below it, the task is of another template than the trigger's, its condition did not hold on the record as saved when the start ran (one that cannot be evaluated notifies the process owner), or the trigger observer failed (logged as `Audit observer ... failed`) | Choose the record under **Start for this record** in the process page's **Execution** section (with **Test run** to try it), which offers the records the event reaches, of its template: one that, as saved, lacks the person or the state its event names, is in an ended state for a date event or fails the condition is refused with the reason, else the instance starts (a date event's day is not checked). The result of the start's `bpms.signal` job also names the refusal. The audit row is kept, but missed triggers are not replayed from the audit log: fix the cause, then start the missed records by hand; the next matching record event starts the process. |
| A process instance still waits for a record event | The engine itself changed the record (`updateRecord`), the wait is for another record (its correlation), the event no longer held on the record as saved when its job ran or its condition did not hold (the job's result says `waiting`), or the observer failed | The next matching event of the record wakes the wait; an instance that should not wait any more is cancelled on its page. |
| Worker health fails | Process identity, heartbeat path, idle age, active lease | Verify the worker and its configured heartbeat file; active work is allowed up to the lease, idle heartbeats for 120 seconds. |
| Private download fails | Record scope, stored file, checksums, mounted private-media volume or, with `MEDIA_S3_BUCKET`, bucket reachability (`manage.py production_check`), credentials, CA bundle, and the object's version history | Recover the matching database/file set or bucket object version; do not expose the media directory or bucket publicly. |
| Missing CSS/JS or static manifest | Asset build, translation compile, collectstatic, selected image | Rebuild/collect in the correct deployment sequence; see [frontend](../development/frontend.md). |
| GLPI/release endpoint rejected | Exact allowed origin, private destination permission, DNS/CA | Configure the intended destination and certificate trust; preserve URL validation. |
| Signed webhook returns 400/401 | Exact bytes (WAF/proxy must not reformat or re-encode JSON), timestamp (NTP sync within 300s), secret, signature order, signed routing | Compare with the correct [integration protocol](../reference/integrations.md) and disable WAF body rewriting on `/api/v1/integrations/glpi/` and `/integrations/releases/`. GLPI and release HMAC inputs differ. |
| Webhook returns 202 but no visible result | Delivery record, deduplication, queued job, reconciliation | Acceptance is asynchronous; inspect processing outcome and conflicts. |

## Production and recovery

Readiness checks a database query only. Verify migrations, runtime permissions, audit, worker, assets, authentication, and relevant integrations independently. `production_check --offline` deliberately omits live database/storage verification and does not certify a release.

For telemetry gaps, verify process configuration, collector HTTPS/headers/CA, resource labels, and actual backend metric names. Bounded exporters can drop data during outages. If `govtic_probe_available` or `govtic_tls_remaining_seconds` stays at `0` while users can reach the site, check egress firewall/split-DNS reachability from the iGovManager host to `GOVTIC_PUBLIC_URL:443` (`deploy.monitor` connects directly without HTTP proxy variables), WAF blocks on `/account/ready/`, and whether an internal PKI root CA is installed in the host OS trust store. Confirm the external probe and alert delivery; a host-local monitor cannot detect its own host disappearing.

A failed restore/upgrade may deliberately leave proxy/web/worker stopped. Inspect the protected `BACKUP_DIR/PROJECT-operations.json`, selected image, set manifest, and operation logs. Resume only through a verified [recovery procedure](backup-recovery.md), preserving configuration/keys. Do not manually open traffic on a partially restored combination.

When disk space is low, inspect database/WAL growth, private media (local volume only; bucket capacity is managed on the object store), `BACKUP_DIR/sets` and `BACKUP_DIR/rollback`, retained images, and leftover `.partial-*` directories from interrupted captures. Do not delete rollback images or sets, the only recovery copy, or unrelated container volumes to clear space. The [backup guide](backup-recovery.md) explains local set retention and recovery custody.

## Test infrastructure

- Default pytest omits PostgreSQL/browser/external cases unless explicitly enabled. A green portable suite does not cover those boundaries.
- PostgreSQL tests require `tests.settings.postgres`, all connection variables, and a `POSTGRES_TEST_DB` starting with `test_govtic_`.
- Use a fresh disposable database (`--create-db`) for migration/serialized-fixture problems; do not share a reusable database between concurrent test runs.
- Browser connection failures before application startup are infrastructure failures. Verify the selected base URL and web/worker before diagnosing UI behavior.
- Run expensive load/stress/soak scenarios only on their disposable stack. Compare identical workload and resource settings; smoke results are not a capacity qualification.

See [testing](../development/testing.md) and [acceptance fixtures](../development/acceptance.md) for commands and artifacts.
