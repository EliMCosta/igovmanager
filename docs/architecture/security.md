# Security model

[Architecture](README.md) · [Configuration](../reference/configuration.md) · [Integration contracts](../reference/integrations.md)

## Trust boundaries

Clients enter through a controlled HTTPS ingress and iGovManager Nginx. Only public snapshots may be cached; authenticated pages, API responses, health checks, and private files must not be exposed through public caching. Web and worker use a restricted PostgreSQL runtime role; deployment/restore uses the owner role separately. LDAP, GLPI, SMTP, release executors, telemetry collection, and backup storage are distinct external trust boundaries.

The upstream WAF and centralized reverse proxy must strip untrusted client forwarding headers, overwrite `X-Forwarded-Proto`, pass a verified client-address chain in `X-Forwarded-For`, preserve exact raw request bytes on HMAC-signed webhook/callback routes, avoid injecting scripts (blocked by `Content-Security-Policy`) or bot challenges on API/MCP/OAuth/HTMX/health paths, and be the only source allowed by network and host firewalls to reach the published HTTP port. iGovManager Nginx restores the client address from `X-Forwarded-For` only for peers in `GOVTIC_SUBNET` or `UPSTREAM_PROXY_CIDR`; Django reads the resulting `X-Real-IP` only from `AUTH_TRUSTED_PROXY_CIDRS`. Neither authenticates `X-Forwarded-Proto`, so restricting the port is essential. See [reverse proxy, WAF, and firewalls](../operations/deployment.md#5-reverse-proxy-and-client-addresses).

## Identity, sessions, and authorization

- LDAP identities bind a stable provider ID and immutable directory subject. Group mappings grant named global/unit roles; invalid mappings and incompatible assignments fail synchronization.
- Administrators with `settings.users.manage` create permission can provision local password-authenticated accounts (`UserIdentitySource.LOCAL`) alongside passwordless reference records (`UserIdentitySource.REFERENCE`). Local passwords use Argon2 and Django's 14-character `AUTH_PASSWORD_VALIDATORS`, require a personal password change on first sign-in (`PasswordChangeEnforcementMiddleware`), and support self-service password updates at `/account/password/change/`. Existing LDAP collision checks prevent directory identities from binding or overwriting local usernames.
- Emergency local superusers require individually enrolled TOTP. Bootstrap authorizes enrollment; enrollment/reset and consumed codes are controlled by [MFA services](../../core/mfa.py) and [authentication forms](../../core/forms.py). This is not a requirement imposed on every LDAP or ordinary role-based account.
- Browser and ordinary REST API authentication use Django sessions. Unsafe session API requests require CSRF validation. Other systems use bearer tokens of administrator-owned service accounts, and people connect AI assistants with personal MCP keys; both are verified by `core.middleware.AccessTokenMiddleware` before the audit context is set, stored only as SHA-256 fingerprints, expire, and can be read-only. See [API usage](../reference/api.md#service-accounts-and-tokens) and [MCP server](../reference/mcp.md).
- Capabilities, unit scope, module availability, and workflow participation jointly authorize actions. Read scope must not expand write scope: read inherits down the unit tree, every other action stays on the assigned unit or a global assignment. The menu, local tabs, list pages, and overview cards share one read rule per destination (`READ_RULES` in [navigation](../../core/navigation.py)); a list page the user cannot read answers 403 rather than an empty list. In the JSON API, collections guarded by a capability (contracts and their financial entries, suppliers and their evaluations, appropriations, forecasts) also answer 403, while collections that only filter by read scope (such as planning value lots) answer with an empty list. The active unit selector filters context; it does not grant authority. Global administration of settings does not automatically grant business workflow capabilities.
- Submitter/reviewer segregation is enforced by domain services. Publication requires distinct editor/publisher actors; planning and assurance impose their own membership and decision preconditions.

Sources: [permissions](../../core/permissions.py), [unit scope](../../core/unit_scope.py), [module access](../../core/module_access.py), [authentication](../../core/auth.py), [middleware](../../core/middleware.py). Coverage includes [API permissions](../../tests/security/test_permissions_api.py) and [security suites](../../tests/security).

## Data protection and integrity

Recoverable integration/MFA credentials use versioned Fernet envelopes and an independent ordered key ring. The first key encrypts new values; older keys remain necessary for existing records and retained backups until deliberately retired. `DJANGO_SECRET_KEY` is separate from the credential keys. See [key rotation](../reference/commands.md#credential-key-rotation).

Private evidence, reports, and artifacts are stored outside public static storage and served through authorization-aware application endpoints. Preserve file validation, scope checks, size limits, and artifact hash checks when adding upload/download paths. Neither a UUID nor a hidden navigation item authorizes access.

Audit events form a SHA-256 chain. PostgreSQL triggers/permissions protect audit and other immutable records; approved revisions and public snapshots retain their own domain protections. `verify_audit` detects chain inconsistencies, and backup manifests retain audit checkpoints. SQLite does not reproduce these database guarantees. A hash chain is not protection against an unrestricted database administrator rewriting the entire database; restricted runtime credentials and independently retained recovery evidence remain important.

Telemetry removes free-form payloads and sensitive fields; correlate request/trace/job identifiers rather than expanding production logs to include secrets or institutional documents. Backups contain database, private files, and recovery configuration, so access and key custody must match their sensitivity.

## External input and failure handling

GLPI, transactional e-mail REST APIs, and release destinations use URL/DNS validation with IP pinning, TLS verification, readable custom CA files where configured, and explicit private-network exceptions. Admin-configured SMTP and REST API e-mail credentials are stored with `EncryptedTextField`, redacted in audit events, and require re-entry when the destination host or endpoint changes. Incoming signed callbacks validate exact request bytes and freshness; their protocols differ. Queue handlers must tolerate retries, and authorization belongs in services as well as HTTP views.

Production startup checks configuration, database privileges, pending migrations, storage access, and telemetry requirements. Failed restore/upgrade leaves maintenance active instead of reopening partially replaced state. See [recovery](../operations/backup-recovery.md) and [production checks](../../core/management/commands/production_check.py).

## Browser sessions

Browser sessions expire after 30 minutes without user activity and at most eight hours after login,
including Django administration and REST requests authenticated by session cookies. Login initializes
both clocks; preference writes cannot extend the absolute limit. Existing sessions without these clocks
require a new login when this policy is first deployed. Browser cookies are nonpersistent, but server
expiration remains authoritative because browsers can restore cookies after closing.

Background GET requests (including HTMX polling, API reads and session checks) do not renew inactivity.
Navigation, CSRF-validated mutations and explicit browser interactions while editing renew only the idle
clock. The interface warns two minutes before expiration. Expiration retains form values and selected
files in the open tab, prevents submission, and offers login in another tab; the original account must
return before editing resumes. No form contents are copied into browser storage. Bearer tokens retain
their separate expiry and revocation policy.

## Responding to suspected compromise

Restrict ingress and preserve audit, restricted logs, image identity, and recovery manifests. Record affected identities, integrations, data, and timeframe; use the organization's incident channel without putting secrets in repository issues. Rotate affected credentials using the corresponding runbook, invalidate compromised sessions, and validate integrity and recovery before reopening service. Dependency scans and static analysis are described in [testing](../development/testing.md); their results do not prove the absence of vulnerabilities.

Organizational analysis is URL-bound and separate from authorization. Object access, references,
individual downloads and actions never depend on the selected analysis unit. Institutional content
is partitioned only after authorization; NULL does not itself grant institutional visibility.
See [organizational analysis](../workflows/organizational-analysis.md) for the request and export contracts.
