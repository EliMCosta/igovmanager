# Integration contracts

[Reference index](README.md) · [Configuration](configuration.md) · [Platform workflows](../workflows/publication-jobs-integrations.md)

## LDAP identity and roles

Configure URI, bind credentials, user/group search bases and filters, a stable `LDAP_PROVIDER_ID`, and immutable `LDAP_SUBJECT_ATTRIBUTE` (`entryUUID` for OpenLDAP or `objectGUID` for Active Directory). Production requires verified LDAPS or StartTLS; StartTLS protects both service and user-password binds. See [authentication implementation](../../core/auth.py).

`LDAP_GROUP_ROLE_MAP` maps normalized full group DNs to roles. A string grants a global role; an object adds an existing unit; lists grant multiple mappings:

```json
{
  "cn=govtic-viewers,ou=groups,dc=example,dc=gov": "VIEWER",
  "cn=govtic-architects,ou=groups,dc=example,dc=gov": {
    "role": "SERVICE_ARCHITECT", "unit": "TIC"
  }
}
```

Use either inline JSON or `LDAP_GROUP_ROLE_MAP_FILE`, never both. File paths must exist inside the process/container; a host path is not automatically mounted. Unknown roles, duplicate normalized DNs, nonexistent units, and incompatible assignments fail synchronization. Provision referenced units before login. Validate with [disposable personas](../development/acceptance.md); emergency recovery uses [bootstrap_admin](commands.md#emergency-administrator).

## GLPI outbound synchronization

Connections store the GLPI endpoint/version and encrypted credentials in application records. Provision allowed HTTPS origins with `GLPI_ALLOWED_ORIGINS`; private destinations also need explicit private-origin authorization. These lists permit destinations, not user access. `GLPI_CA_BUNDLE` supplies a readable custom CA; the production mount is provided by `compose.glpi-ca.yml`.

GLPI 10/11 adapters, mappings, subscription configuration, and reconciliation live in [clients](../../integrations/glpi.py), [synchronization](../../integrations/sync.py), and [models](../../integrations/models.py). Per-connection credentials and synchronization policy are managed through authorized integration settings. Limits bound response size, pages, items, and elapsed time. Compare local/remote baselines before resolving conflicts; successful dispatch does not guarantee a completed synchronization. Keep the worker active and inspect attempts/dead jobs.

## GLPI incoming webhooks

POST exact JSON bytes to either:

- `/api/v1/integrations/glpi/<connection_id>/webhook`
- `/api/v1/integrations/glpi/<connection_id>/webhooks/<subscription_id>`

These routes have no trailing slash and do not provide a GET challenge. They authenticate with the enabled subscription secret, or the connection webhook secret for the connection route.

| Header | Contract |
| --- | --- |
| `X-GLPI-Timestamp` | Unix seconds; absolute clock difference must be at most 300 seconds. |
| `X-GLPI-Signature` | Hex HMAC-SHA256 of **exact body bytes followed by timestamp bytes**; optional `sha256=` prefix. |
| `X-GLPI-Delivery` | Optional identifier limited to 255 characters; not the authoritative deduplication key. |

```python
import hashlib
import hmac

def glpi_signature(secret, body, timestamp):
    return "sha256=" + hmac.new(
        secret.encode(), body + timestamp.encode(), hashlib.sha256
    ).hexdigest()
```

The payload must be a JSON object. Its signed `itemtype` must be supported, or an enabled subscription supplies the configured type; conflicts are rejected. Unsigned item-type overrides in query parameters/headers are rejected. Deduplication uses the connection, subscription context, and hash of signed content, so retrying with a new timestamp changes the deduplication identity.

HTTP 202 returns `{"accepted": true, "duplicate": false}` (or `true` for duplicates). A new delivery and its durable job are created transactionally. Invalid shape/routing returns 400, invalid/expired signature 401, and unavailable connection/subscription 404. Keep clocks synchronized and verify processing after acceptance. Source: [webhook view](../../integrations/views.py), [webhook coverage](../../tests/integration/test_webhook_glpi.py).

## Release executors and callbacks

Release automation uses separately provisioned executor records/secrets and the `RELEASE_ALLOWED_ORIGINS`, `RELEASE_ALLOWED_PRIVATE_ORIGINS`, and `RELEASE_CALLBACK_BASE_URL` settings. These settings are not forwarded by the stock production Compose environment: an installation using this feature needs its own reviewed environment overlay. Do not assume that merely adding host variables configures a container.

Dispatch sends a signed payload to the executor. Callbacks use `/integrations/releases/<execution_id>/callback/`; artifact GET uses `/integrations/releases/<execution_id>/artifacts/<version_id>/`. These routes have trailing slashes and are outside the ordinary session API.

| Header | Contract |
| --- | --- |
| `X-GovTIC-Timestamp` | Unix seconds, 300-second tolerance. |
| `X-GovTIC-Signature` | `sha256=` plus HMAC-SHA256 of **timestamp + `.` + exact body**. Artifact GET uses the URL path as body. |

```python
def release_signature(secret, body, timestamp):
    return "sha256=" + hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
```

Use the callback schema in [release transport](../../integrations/release_transport.py), including execution/state and item preconditions. Callback digest and state validation govern replay handling; do not transfer GLPI assumptions to this protocol. Artifact access requires an active execution, membership in its payload, a valid signature, authorized source, and verified artifact integrity. See [release coverage](../../tests/integration/test_releases_deployment.py).

## Process connectors

Executable processes call external systems only through process connectors (**Processes → Process instances → Connectors**; global process management). A connector holds the HTTPS base URL and the secret; models name it by code. A process may use only the connectors of its own unit, not those of a unit above or below it, checked in the modeler, at approval and at each call (other references follow its [unit line](../workflows/executable-processes.md#modeling-an-executable-to-be)); separate connectors per unit give the receiver separate secrets, so it can tell the units apart. The unit and the base URL of a connector cannot change once it exists (the edit page shows them read-only): to change a destination, create a new connector and disable the old one. Changing the secret is its own audit event, "Connector secret changed" (the audit trail masks secrets and never holds one). Its origin must be in `BPMS_ALLOWED_ORIGINS`, or in `BPMS_ALLOWED_PRIVATE_ORIGINS` to reach private or loopback addresses; the page refuses another address in plain words ("Calls to this address are not allowed; ask the platform administrator to allow it."). The create page fills the secret in with a generated one (43 characters), shown once to copy into the other system; the edit page never shows it. The origin is checked when a connector is created and again before each call, so a connector whose origin was withdrawn can still be disabled or have its secret rotated.

A service task with the `http` action, or a send task or message throw with a connector, sends one request per attempt: JSON body of its parameters, each a [value](../workflows/executable-processes.md#values-and-expressions) (a lone `{name}` keeps its kind, so a number or a record is sent as a JSON number or object; a send adds `message` and `correlation_key`; GET and DELETE send no body), no redirects followed, 10 seconds in total and at most 64 KB read back (`Accept-Encoding: identity`; a larger declared `Content-Length` is refused). Test instances call nothing. The attempt is marked on its token before it is sent: a job run again after a worker crash or an expired lease sends nothing and reports that the call may have been received, so only an incident retry sends again.

| Header | Contract |
| --- | --- |
| `Idempotency-Key` | `<instance>:<token>:<attempt>`; a retried incident is a new attempt. Signed. |
| `X-GovTIC-Process` | The id (UUID) of the calling process, not its code. Signed. |
| `X-GovTIC-Timestamp` | Unix seconds. |
| `X-GovTIC-Signature` | `sha256=` plus hex HMAC-SHA256, keyed by the connector secret, of **method + `\n` + request target + `\n` + timestamp + `\n` + Idempotency-Key + `\n` + process id + `\n` + exact body**. |

The signed target is the request target exactly as sent: the percent-encoded path with its query, such as `/v1/cases/na%C3%AFve?kind=new` (`/` without a path); GET and DELETE sign an empty body. A receiver recomputes the HMAC over what it received, with the `Idempotency-Key` and `X-GovTIC-Process` values as received, compares it in constant time, rejects a timestamp more than **300 seconds** from its clock, and rejects an `Idempotency-Key` it already processed (a replay inside that window carries the same key; a retry is a new attempt with a new key):

```python
def process_connector_signature(secret, method, target, timestamp, key, process, body):
    message = f"{method}\n{target}\n{timestamp}\n{key}\n{process}\n".encode() + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
```

A 2xx answer fills the task's result variable (JSON, else text). Any other status is the error `HTTP_<status>` (`HTTP_ERROR` without an answer): an error boundary with that code, or a catch-all, takes it; otherwise the instance shows an HTTP incident whose message gives the status; the first 500 characters of the answer are in the incident's details, which only the process's [operators](../workflows/executable-processes.md#who-sees-instance-data) see.

## Object storage

Optional. With `MEDIA_S3_BUCKET` set, private media is stored in an S3-compatible bucket (RustFS, MinIO, AWS S3) using path-style addressing and verified TLS (`MEDIA_S3_CA_BUNDLE` for a private CA). Web and worker read and write objects with a key scoped to that bucket; objects are never public or presigned, and downloads are authorized and streamed by Django. Existing names are never overwritten. The bucket must be private with versioning enabled; see [configuration](configuration.md) and [backup/recovery](../operations/backup-recovery.md). The acceptance stack uses a disposable RustFS container.

S3 downloads buffer up to 8 MiB before spilling to a temporary file on disk. Size container temporary storage for concurrent large downloads and imports. Guiding-document API responses expose `download_url` through the authorized application endpoint; `file` is upload-only.

## Mail, telemetry, and backup services

SMTP delivery uses configured TLS, credentials, and bounded timeout; the local console backend is not production delivery. OTLP requires verified HTTPS and privacy-filtered signals; configure collection and alerts using [observability](../operations/observability.md). Enterprise backup software protects local recovery sets with its own credentials; see [backup/recovery](../operations/backup-recovery.md). Use acceptance Mailpit only for disposable fixtures.
