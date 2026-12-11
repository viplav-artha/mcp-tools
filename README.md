# mcp-tools

An MCP (Model Context Protocol) server built with the [`fastmcp`](https://pypi.org/project/fastmcp/)
library (`FastMCP`; it was built on the official `mcp` SDK's `MCPServer` until 2026-11-20 — see
[docs/architecture/server-design.md](docs/architecture/server-design.md)), exposing tools over
Streamable HTTP. Converts the hand-rolled tools from the companion
learning repo [tools](https://github.com/viplav-artha/tools) (a custom tool registry + agent loop
built against AWS Bedrock's Converse API) into real MCP tools, to understand how MCP standardizes
tool-calling across clients.

## Status

Runnable end-to-end: the server starts, exposes three tools (`get_current_time`,
`custom_web_search`, `text_to_sql`), and has been verified live against both Claude Code and Open
WebUI as clients. Still a learning project, not production-intent — see
[Known gaps](#known-gaps) below.

## Tools exposed

- **`get_current_time(timezone: str = "UTC")`** — current date/time in a given IANA timezone
  (stdlib `zoneinfo`, no external API, no key needed).
- **`custom_web_search(query: str, provider: "duckduckgo" | "tavily" = "duckduckgo")`** — web
  search. `duckduckgo` (default) is free and needs no key; `tavily` is paid and needs
  `TAVILY_API_KEY`. Named `custom_web_search` rather than `web_search` to avoid colliding with
  OpenClaw's own built-in `web_search` concept when connected as a NemoClaw-managed MCP server —
  see "Connecting this server to a NemoClaw sandbox" in `CLAUDE.md`.
- **`text_to_sql(question: str)`** — answers a natural-language financial question (currently
  scoped to Futwork's data) by calling a separate text-to-SQL service over HTTP
  (`POST /query`, `X-API-Key` header). The service generates and runs the SQL; this tool only
  forwards the question and returns the answer plus the SQL used. Needs `TEXT_TO_SQL_API_KEY`
  (and `TEXT_TO_SQL_API_URL` unless the service is on `http://localhost:8000`) — see "Setting up
  `text_to_sql`" below.

## Getting Started

### Prerequisites

- Python 3.10+ (any version the `mcp` package supports)
- (Optional) a [Tavily](https://tavily.com) API key, only if you want the paid `tavily` search
  provider — the default `duckduckgo` provider needs nothing

### 1. Clone and set up the environment

```bash
git clone https://github.com/viplav-artha/mcp-tools.git
cd mcp-tools
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`text_to_sql` calls a separate text-to-SQL service over HTTP, so nothing else needs to be cloned or
installed for it; see "Setting up `text_to_sql`" below.

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` — most variables have a working default, but **authentication does not**: set `AUTH_STATIC_TOKENS` (or `AUTH_REQUIRED=false` for local development) or the server will not start:

| Variable | Default | Needed for |
|---|---|---|
| `TAVILY_API_KEY` | _(none)_ | only `custom_web_search(provider="tavily")` |
| `TEXT_TO_SQL_API_KEY` | _(none)_ | `text_to_sql`; the call fails with "not configured" without it |
| `TEXT_TO_SQL_API_URL` | `http://localhost:8000` | where the text-to-SQL service listens |
| `AUTH_REQUIRED` | `true` | whether `/mcp` needs a bearer token. **The server refuses to start** with this true and no tokens set; use `false` only for local development |
| `CODE_MODE` | `false` | experimental: when `true`, clients see `search`, `get_schema` and `execute` instead of the individual tools (needs `pip install "fastmcp[code-mode]"`; the server refuses to start without it) |
| `CODE_MODE_MAX_TOOL_CALLS` | `20` | most tool calls one `execute` may make |
| `CODE_MODE_TIMEOUT_SECONDS` | `60` | wall-clock limit for one `execute` |
| `AUTH_STATIC_TOKENS` | _(none)_ | JSON object of tokens: `{"<token>": {"client_id": "<name>", "scopes": ["search"]}}`, tokens at least 16 characters. Required unless `AUTH_REQUIRED=false` |
| `CORS_ALLOWED_ORIGINS` | `http://localhost:8080` | letting a browser-based client (e.g. Open WebUI) call this server — see below |
| `MCP_ALLOWED_HOSTS` | _(none)_ | extra `Host` values accepted besides localhost, e.g. a VM IP or public domain — required when clients reach the server by any other address |
| `HOST` | `0.0.0.0` | which interface the server binds to |
| `PORT` | `8100` | which port the server listens on |

### 3. Start the server

```bash
python -m src.server
```

This starts a Streamable HTTP MCP server at `http://<HOST>:<PORT>/mcp` (default
`http://0.0.0.0:8100/mcp`). You'll see Uvicorn's startup log; leave this running in its own
terminal.

### Setting up `text_to_sql` (optional — the other two tools work without this)

`text_to_sql` calls a separate text-to-SQL service, which owns the model, database and knowledge
store. Start that service (the `rag-text-to-sql` project), then set in `.env`:

```bash
TEXT_TO_SQL_API_URL=http://localhost:8000   # omit if this is where it listens
TEXT_TO_SQL_API_KEY=<the key that service expects in X-API-Key>
```

The timeout is 60 seconds (`REQUEST_TIMEOUT_SECONDS` in `src/tools/text_to_sql.py`). Without the
key the tool returns an error saying so, without making a request.

## Authentication

Every request to `/mcp` must carry `Authorization: Bearer <token>`, where the token is one of the keys in `AUTH_STATIC_TOKENS`. Without a valid token the server answers `401` and runs nothing. Generate a token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

and put it in `.env`:

```bash
AUTH_STATIC_TOKENS={"<the token>":{"client_id":"your-name","scopes":["search"]}}
```

Check it (HTTPS when `TLS_CERT_FILE` is set; `-k` skips verification of the self-signed certificate):

```bash
curl -sk -o /dev/null -w "%{http_code}\n" -X POST https://127.0.0.1:8100/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "Authorization: Bearer <the token>" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'
```

`200` means the token was accepted, `401` means it was not. MCP clients (Claude Code, Open WebUI, `mcp-remote`) must be configured to send the header; how to do that for each client has not been verified yet.

## Connecting a client

This server uses the **Streamable HTTP** transport — a client connects to it over the network,
rather than spawning it as a subprocess. Two clients have been verified working:

### Claude Code (CLI)

```bash
claude mcp add --transport http tools http://127.0.0.1:8100/mcp
claude mcp list   # should show "tools ... ✔ Connected"
```

That's it — Claude Code speaks Streamable HTTP directly to `localhost`, no extra setup needed.

### Open WebUI

Open WebUI natively supports MCP over Streamable HTTP, but connecting it requires going through
its **Admin Panel**, not the regular per-user Settings page (the per-user page only supports
OpenAPI-style tool servers):

1. Click your profile icon → **Admin Panel** → **Settings** → **Integrations**.
2. Under **External Tool Servers**, click **+ Add Connection**.
3. Set **Type** to `MCP (Streamable HTTP)` (it defaults to `OpenAPI` — click the type value to
   flip it).
4. **URL**: `http://127.0.0.1:8100/mcp`, **Auth**: `None`.
5. Save.
6. Because Open WebUI's frontend calls this URL directly from the browser, it's subject to CORS —
   this server only allows the origin(s) listed in `CORS_ALLOWED_ORIGINS` (defaults to Open
   WebUI's local dev origin, `http://localhost:8080`). If you run Open WebUI on a different
   host/port, or deploy it somewhere, update `CORS_ALLOWED_ORIGINS` in `.env` to match — **never
   set it to `*`** once this server is reachable from outside your own machine.
7. In a chat, the tool server isn't attached by default — click the **Integrations** icon next to
   the message box, open **Tools**, and toggle `tools` on for that conversation before asking
   anything that needs it.

### Claude Desktop

Claude Desktop does **not** connect to a local Streamable HTTP server directly — its two built-in
mechanisms (Custom Connectors, which are brokered through Anthropic's cloud and can't reach
`localhost`; and `claude_desktop_config.json`, which only spawns stdio subprocesses) don't fit. A
working bridge is the [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) npx tool, added to
`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "tools": {
      "command": "npx",
      "args": ["mcp-remote", "http://127.0.0.1:8100/mcp"]
    }
  }
}
```

Requires Node.js/`npx`. Fully quit and reopen Claude Desktop after editing the config (closing the
window alone doesn't reload it).

## Documentation

- [Tools](docs/tools.md) — the contract of each tool.
- [Server design](docs/architecture/server-design.md) — components, request path, framework, known gaps.
- [Running locally](docs/running-locally.md) — commands to start the MCP server, LiteLLM and Open WebUI in three terminals, and the Open WebUI settings that must match.

## Known gaps

- Tests so far cover `get_current_time` and `custom_web_search` (`tests/`); the server-level checks (imports, tool registration) are in `tests/test_server.py`; `text_to_sql` and the HTTP Host/Origin guard are untested. Run with `python -m pytest` after `pip install -e ".[dev]"`.
- Authentication is step 1 of 3: a fixed table of bearer tokens in `.env` (plain text, no expiry, no revocation). No tool checks scopes yet, so any valid token can call every tool. Step 2 (signed JWTs) and step 3 (scopes per tool) are not built. See `docs/architecture/server-design.md`.
- No license chosen yet.
- `text_to_sql` depends on a separate service being up and on a shared `X-API-Key`; there is no
  retry, no per-user identity passed to the service, and no tested behavior against a deployed
  instance. Its model, database and knowledge store (including the empty-store failure mode) are
  that service's concern.
- `requirements.txt` still lists packages that only the removed in-process pipeline needed
  (`torch`, `langgraph`, `sqlalchemy`, `psycopg`, ...). `pyproject.toml` does not, and is the accurate
  list of what the server needs.

## License

TODO — no license chosen yet.
