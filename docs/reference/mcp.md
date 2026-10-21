# MCP server

[Reference index](README.md) · [API usage](api.md)

iGovManager exposes its REST API to AI assistants (Claude, Cursor, VS Code and other [Model Context Protocol](https://modelcontextprotocol.io) clients) at `/mcp`. An assistant acts with the permissions of the person who created its key: whatever that person cannot see or do in iGovManager, the assistant cannot either.

## Enabling and connecting

1. MCP access is on by default. A user administrator can turn it off in **Settings → API and MCP access**; while it is off, existing keys are refused.
2. Each person creates a key in **My MCP keys** (account menu). They give it a name, an expiry (7, 30 or 90 days) and, only if the assistant must create or update records, **Allow changes**. A person can hold at most five active keys. Superusers and service accounts cannot have MCP keys.
3. The key is shown once, together with ready-to-copy client settings:

```bash
claude mcp add --transport http govtic https://govtic.example/mcp \
  --header "Authorization: Bearer gtc_mcp_<key id>_<secret>"
```

```json
{"mcpServers": {"govtic": {"type": "http", "url": "https://govtic.example/mcp",
  "headers": {"Authorization": "Bearer gtc_mcp_<key id>_<secret>"}}}}
```

### Connecting with OAuth

Clients that sign in with OAuth (for example the Codex app, or connector directories) need only the server address, `https://govtic.example/mcp`, with authentication set to OAuth. The client discovers the rest and registers itself; leave the advanced OAuth settings at their defaults. iGovManager then opens in the browser: the person signs in, chooses the key name, expiry and **Allow changes**, and selects **Allow**. This creates an ordinary key in **My MCP keys**, with the same limits; revoke it there to disconnect the client. When the key expires, the client asks the person to sign in again.

The server is a minimal OAuth 2.1 authorization server: protected resource metadata (RFC 9728) at `/.well-known/oauth-protected-resource`, authorization server metadata (RFC 8414) at `/.well-known/oauth-authorization-server`, dynamic client registration (RFC 7591) at `/oauth/register`, the consent page at `/manage/my-access/mcp-keys/authorize/` and the token endpoint at `/oauth/token`. Only public clients with PKCE S256 and the authorization code grant are supported; there are no refresh tokens, and the access token is the MCP key. Redirect URIs must be https, http on `localhost` or `127.0.0.1`, or a reverse-domain app scheme, with a plain host and port (no user info). A request that is invalid before consent shows an error page rather than redirecting to the client. Client registrations and authorization codes are signed rather than stored; a code is valid for two minutes and once, and a replayed code revokes the key it issued.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_collections` | The `/api/v1/` collection index, without the `settings/` and `integrations/` collections MCP refuses. |
| `describe_collection` | The OpenAPI operations, filters and fields of a collection, or with `path` of one of its paths. It lists only what the key can call: reads, plus writes for keys with **Allow changes**, never deletes. A description over about 100 KB lists only the collection's paths and operation ids, to describe one by one. |
| `get` | Read a collection (with `page` and the filters its description lists) or a record. The API ignores query parameters a path does not declare; the result then names them, so an assistant does not take an unfiltered list for a filtered one. |
| `write` | POST, PATCH or PUT a collection, record or record action. Listed only for keys with **Allow changes**. |

Each tool call runs as an in-process request to the REST API with the key, so module availability, capabilities, organizational scope, validation and auditing are exactly those of the API: for example, an executable process's instance `variables` and incident `details` reach only its [operators](../workflows/executable-processes.md#who-sees-instance-data). Results over about 100 KB are truncated; narrow the query or page through it. A file download (an attachment, evidence, a report) comes back as an embedded resource, text or base64, up to about 75 KB; a larger file is named and is downloaded from iGovManager. Every page a person reads has an API at the same path (for example `operation/audit/` for the audit trail, with its filters), so an assistant reads what its person reads. The server's instructions name the key's person (name, username and user id), so a client can name them as a record's owner. With **Allow changes**, a client can draft processes from a description: it reads the choices of a new process and of its steps, creates each process and posts its steps ([Process steps](api.md#process-steps)); the model and its diagram are generated, and the owner reviews and publishes the draft on the process page.

### Adding compliance evidence by link

`write` accepts JSON link evidence at `management/compliance/evidence`, using the same permissions and validation as the form:

```json
{
  "method": "POST",
  "path": "management/compliance/evidence",
  "data": {
    "assessment": "<assessment UUID>",
    "title": "Access matrix sample",
    "description": "Pilot sample and its limitations.",
    "url": "https://evidence.example/access-matrix",
    "valid_until": "2026-11-20"
  }
}
```

Set exactly one parent: `assessment` or `finding_action`. For assessment evidence, the assigned executor needs an active campaign and an assessment in draft, in progress or returned. Assessment evidence may also identify its `test_execution`, `erl_code`, `supersedes` and `shared_with_descendants`. Use a `valid_until` date appropriate to the evidence; submission of a compliant or partial assessment requires current evidence. Evidence creation is audited as MCP with the person and key id. File uploads continue to use the HTTPS API with `multipart/form-data`; MCP JSON does not carry uploaded files.

## Security model

- Keys are stored only as SHA-256 fingerprints and expire. People revoke their own keys; user administrators see every active key (never its secret) and can revoke any of them.
- Read-only keys cannot send POST, PATCH or PUT. No key can delete, and `settings/` and `integrations/` paths are never reachable through MCP, even for administrators, so an assistant cannot change access control or integration secrets.
- Changes are audited with source `MCP`, the person as actor and the key id in the event metadata. Rejected keys are logged as `ACCESS_TOKEN_REJECTED`.
- The endpoint is stateless Streamable HTTP with JSON responses (protocol versions 2025-03-26, 2025-06-18 and 2025-11-25). It rejects browser `Origin` headers for hosts outside `ALLOWED_HOSTS`. nginx applies the `/api/` rate limit to it.
- Record contents come from people and may contain text meant to steer an assistant. The server tells clients to treat them as data. Leave **Allow changes** off unless it is needed, and keep human review of what an assistant changes.
