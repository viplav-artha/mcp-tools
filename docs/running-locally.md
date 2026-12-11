# Running the stack locally

Three processes make up the local stack. Run each in its own terminal so its log stays visible. Last checked: 2026-11-21 (the commands below were run; see [Verification](#verification) for what was and was not tested).

| Process | Port | URL | What it is |
| --- | --- | --- | --- |
| MCP server | 8100 | `https://localhost:8100/mcp` (https only when `.env` sets `TLS_CERT_FILE` and `TLS_KEY_FILE`) | This repo, `python -m src.server`, runs in `.venv` |
| LiteLLM | 4000 | `http://localhost:4000` | OpenAI-compatible proxy in front of Bedrock models, configured by `litellm_config.yaml` |
| Open WebUI | 8080 | `http://localhost:8080` | Chat UI used as the MCP client, runs in `openwebui-venv` |

`text_to_sql` also needs the separate text-to-SQL service (default `http://localhost:8000`) to be running. It is not part of this repo and is not started by anything here.

## Prerequisites

- `.venv` exists with the project installed: `pip install -e ".[dev]"`.
- `openwebui-venv` exists (Python 3.11 or 3.12; Open WebUI does not support 3.14, which `.venv` uses).
- LiteLLM is installed at `~/.venvs/litellm-venv`.
- `.env` is filled in from `.env.example`. The MCP server refuses to start unless `AUTH_STATIC_TOKENS` is set, or `AUTH_REQUIRED=false` for local development.
- `.env` also holds `LITELLM_MASTER_KEY` and `LITELLM_DATABASE_URL` (a Postgres database separate from any other `DATABASE_URL`) for LiteLLM's Admin UI.
- `litellm_config.yaml` (git-ignored, holds the AWS profile) lists the models. Models used so far: `nova-pro` and `kimi-k2-5` (Bedrock model `moonshotai.kimi-k2.5`).
- `cert.pem` and `key.pem` exist in the repo root if the MCP server runs over https (both git-ignored).

## Start order

MCP server first, then LiteLLM, then Open WebUI. Open WebUI takes one to two minutes to start; wait for its ready log before opening the browser.

### Terminal 1: MCP server

```bash
cd /Users/viplavsingh/Desktop/project/mcp
source .venv/bin/activate
python -m src.server
```

Ready when the log shows `Uvicorn running on https://0.0.0.0:8100`. The server reads `.env` only at startup, so restart it after editing `.env`.

### Terminal 2: LiteLLM

```bash
cd /Users/viplavsingh/Desktop/project/mcp
export LITELLM_MASTER_KEY="$(grep -E '^LITELLM_MASTER_KEY=' .env | cut -d= -f2- | tr -d '"')"
export DATABASE_URL="$(grep -E '^LITELLM_DATABASE_URL=' .env | cut -d= -f2- | tr -d '"')"
~/.venvs/litellm-venv/bin/litellm --config litellm_config.yaml --port 4000
```

- The first two lines read `LITELLM_MASTER_KEY` and `LITELLM_DATABASE_URL` from `.env` into the shell. LiteLLM itself reads the variable `DATABASE_URL`, so the second line copies the value under that name. This is deliberate: `.env` already has a `DATABASE_URL` for another purpose, and an exported value takes precedence over the file.
- With a master key set, the Admin UI at `http://localhost:4000/ui` accepts username `admin` and the master key as the password. The UI needs the Postgres database; start one if needed: `docker run -d --name litellm-pg -e POSTGRES_PASSWORD=pass -e POSTGRES_DB=litellm -p 5432:5432 postgres:16` (the URL then uses user `postgres`).
- API calls to LiteLLM now require `Authorization: Bearer <master key>`. Put the key in the API key field of the LiteLLM connection in Open WebUI (Admin Panel, Settings, Connections).
- For full request and response logging, add `--detailed_debug`. That output is very verbose; use it only while diagnosing.

### Terminal 3: Open WebUI

```bash
cd /Users/viplavsingh/Desktop/project/mcp
export ENABLE_OAUTH_SIGNUP=true
export OAUTH_CLIENT_ID=open-webui
export OAUTH_CLIENT_SECRET='<client secret from Keycloak: Clients, open-webui, Credentials>'
export OPENID_PROVIDER_URL=http://localhost:9090/realms/mcp-learning/.well-known/openid-configuration
export OAUTH_PROVIDER_NAME=Keycloak
export OAUTH_SCOPES="openid email profile"
export OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true
cat "$(openwebui-venv/bin/python -c 'import certifi; print(certifi.where())')" cert.pem > .run/ca-bundle.pem
export SSL_CERT_FILE="$PWD/.run/ca-bundle.pem" REQUESTS_CA_BUNDLE="$PWD/.run/ca-bundle.pem" CURL_CA_BUNDLE="$PWD/.run/ca-bundle.pem"
openwebui-venv/bin/open-webui serve
```

- The `cat` line builds a trust bundle from the public CAs plus the repo's self-signed certificate. `.run/` is git-ignored. Create the folder first if it is missing: `mkdir -p .run`.
- The `export` line is required in every new shell. Without it Open WebUI cannot call the https MCP server (certificate error) and may also fail to reach external model APIs.
- Skip the `cat` and `export` lines only if the MCP server runs over plain http and no external model connection is used.

## Stop

Press Ctrl+C in each terminal. To stop a server running elsewhere, find it by port:

```bash
lsof -iTCP:8100 -sTCP:LISTEN -P -n    # MCP server; use 4000 for LiteLLM, 8080 for Open WebUI
kill <PID>
```

## Check that the ports are up

```bash
lsof -iTCP -sTCP:LISTEN -P -n | grep -E ":(8100|8080|4000)"
```

## Open WebUI settings that must match

These live in Open WebUI's database, not in this repo, and persist across restarts.

| Setting | Where | Value |
| --- | --- | --- |
| MCP connection | Admin Panel, Settings, Integrations, External Tool Servers | Type **MCP (Streamable HTTP)**, URL `https://127.0.0.1:8100/mcp` with no leading space, ID `localmcp` |
| Connection auth | Same dialog | **Bearer** with a token from `AUTH_STATIC_TOKENS` when auth is on; **None** only when `AUTH_REQUIRED=false` |
| Model connection | Admin Panel, Settings, Connections | An OpenAI-compatible connection pointing at LiteLLM, expected `http://localhost:4000/v1` (the stored URL was not re-checked) |
| Model | Chat model picker | `kimi-k2-5` |
| Function calling | Chat Controls, Advanced Params (per chat), or Admin Panel, Settings, Models (permanent) | **Native** |
| Tool toggle | Chat message box, tools icon | `local-mcp` switched on for each new chat |

Notes:

- The MCP connection ID becomes the tool-name prefix, so ID `localmcp` exposes `localmcp_get_current_time`. Pick a short, meaningful ID when creating the connection; it cannot be edited afterwards. IDs must also be unique across all connections.
- The Type toggle defaults to OpenAPI. If the Open WebUI log shows requests for `/mcp/openapi.json` (404), the connection was saved as OpenAPI instead of MCP.
- Only the Admin Panel's Integrations page can add MCP servers; the personal settings page cannot.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `ModuleNotFoundError` when starting the MCP server | A module imports a file that does not exist | Read the traceback; the import names the missing module |
| MCP server exits at startup, auth error | `AUTH_STATIC_TOKENS` unset and `AUTH_REQUIRED` not `false` | Set the tokens in `.env`, or `AUTH_REQUIRED=false` for local development |
| MCP requests return `401` | No or wrong bearer token | Send `Authorization: Bearer <token>`; in Open WebUI set the connection's Auth to Bearer |
| Open WebUI cannot connect, nothing in its log | URL has a leading space, or the connection type is OpenAPI | Re-enter the URL after clearing the field; confirm the type is MCP |
| Certificate error from Open WebUI | The CA bundle `export` was not applied in that shell | Re-run the `cat` and `export` lines, then restart Open WebUI |
| `text_to_sql` returns "TEXT_TO_SQL_API_KEY not configured" | Key missing from `.env`, or `.env` edited without a restart | Add the key, restart the MCP server |
| `text_to_sql` returns "service is unavailable" | The text-to-SQL service on port 8000 is not running | Start that service |
| Model shows only a "Thought" and no answer or tool call (`nova-pro`) | Nova returns reasoning text before the tool call, so LiteLLM numbers the tool call index 1; Open WebUI did not execute it (cause not fully proven) | Use `kimi-k2-5`, which worked |
| Open WebUI chat fails with `401` from LiteLLM after setting a master key | The LiteLLM connection has no API key | Enter `LITELLM_MASTER_KEY` as the API key of that connection |
| LiteLLM Admin UI login fails or the UI is empty | No master key or no reachable Postgres at `LITELLM_DATABASE_URL` | Check both values in `.env`, start Postgres, restart LiteLLM |
| Model list missing a new model in Open WebUI | Open WebUI fetched the model list before the LiteLLM change | Restart LiteLLM, then reload the Open WebUI page |

## Verification

Verified on 2026-11-20 and 2026-11-21:

- All three processes start with the commands above and listen on 8100, 4000 and 8080.
- Open WebUI called `get_current_time` through `kimi-k2-5` with Native function calling (auth was off at that point) and showed the result; the MCP server logged the tool call.
- `text_to_sql` returned a real answer through the MCP server once `TEXT_TO_SQL_API_KEY` was set and the service was up.
- With auth on, the MCP server returns `401` to requests without a token.

Not verified:

- Open WebUI connecting to the MCP server with a Bearer token (a known gap in `CLAUDE.md`).
- `nova-pro` tool calls through Open WebUI (failed; see Troubleshooting).
- Starting the stack from a clean machine.
