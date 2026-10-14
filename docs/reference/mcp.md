# MCP server

[Reference index](README.md) · [API usage](api.md)

GovTIC exposes its REST API to AI assistants (Claude, Cursor, VS Code and other [Model Context Protocol](https://modelcontextprotocol.io) clients) at `/mcp`. An assistant acts with the permissions of the person who created its key: whatever that person cannot see or do in GovTIC, the assistant cannot either.

## Enabling and connecting

1. A user administrator turns MCP access on in **Settings → API and MCP access**. It is off by default; while it is off, existing keys are refused.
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

Clients that only accept OAuth connectors (for example web-based connector directories) are not supported; use a client that can send a header.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_collections` | The `/api/v1/` collection index. |
| `describe_collection` | The OpenAPI operations, filters and fields of a collection. |
| `get` | Read a collection (with filters, search and `page`) or a record. |
| `write` | POST, PATCH or PUT a collection, record or record action. Listed only for keys with **Allow changes**. |

Each tool call runs as an in-process request to the REST API with the key, so module availability, capabilities, organizational scope, validation and auditing are exactly those of the API. Results over about 100 KB are truncated; narrow the query or page through it.

## Security model

- Keys are stored only as SHA-256 fingerprints and expire. People revoke their own keys; user administrators see every active key (never its secret) and can revoke any of them.
- Read-only keys cannot send POST, PATCH or PUT. No key can delete, and `settings/` and `integrations/` paths are never reachable through MCP, even for administrators, so an assistant cannot change access control or integration secrets.
- Changes are audited with source `MCP`, the person as actor and the key id in the event metadata. Rejected keys are logged as `ACCESS_TOKEN_REJECTED`.
- The endpoint is stateless Streamable HTTP with JSON responses (protocol versions 2025-03-26, 2025-06-18 and 2025-11-25). It rejects browser `Origin` headers for hosts outside `ALLOWED_HOSTS`. nginx applies the `/api/` rate limit to it.
- Record contents come from people and may contain text meant to steer an assistant. The server tells clients to treat them as data. Leave **Allow changes** off unless it is needed, and keep human review of what an assistant changes.
