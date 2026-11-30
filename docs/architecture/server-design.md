# Server design

This repository owns one thing: an MCP server that exposes tools to clients over Streamable HTTP. It is a protocol adapter. Each tool's actual work is either trivial and local (`get_current_time`), a call to a public search service (`custom_web_search`), or delegated over HTTP to a separate text-to-SQL service that this repository does not own (`text_to_sql`). Model choice, conversation state and tool-selection logic belong to the connecting client, not to this server.

See [Tools](../tools.md) for the per-tool contract.

## Architecture diagrams

### System overview

All lines and nodes are implemented. Authentication is step 1 only; see [Authentication](#authentication).

```mermaid
flowchart TD
    subgraph clients["MCP clients (connect over HTTP or HTTPS)"]
        cc["Claude Code"]
        owui["Open WebUI (browser, direct calls)"]
        cd["Claude Desktop via mcp-remote bridge"]
        nc["NemoClaw sandbox (HTTPS only)"]
    end

    subgraph server["Server process: python -m src.server"]
        direction TB
        main["src/server.py main(): reads env, builds app, runs uvicorn"]
        app["Starlette app from mcp.http_app at /mcp"]
        guard["Host and Origin guard + CORSMiddleware"]
        auth["Bearer token check (src/auth.py build_auth)"]
        fm["FastMCP instance 'tools': routing and schema validation"]
        reg["src/tools/__init__.py register_all(mcp)"]
        t1["get_current_time"]
        t2["custom_web_search"]
        t3["text_to_sql"]
        main --> app --> guard --> auth --> fm
        main -->|"register_all"| reg
        reg -->|"register(mcp)"| fm
        fm --> t1
        fm --> t2
        fm --> t3
    end

    subgraph cfg["Configuration: .env / environment"]
        env["HOST, PORT, CORS_ALLOWED_ORIGINS, MCP_ALLOWED_HOSTS, TLS_CERT_FILE, TLS_KEY_FILE, TAVILY_API_KEY, TEXT_TO_SQL_API_URL, TEXT_TO_SQL_API_KEY, AUTH_REQUIRED, AUTH_STATIC_TOKENS"]
    end

    subgraph ext["External systems"]
        zi["zoneinfo (standard library)"]
        ddg["DuckDuckGo via ddgs"]
        tav["Tavily search API via httpx (optional key)"]
        t2s["Text-to-SQL service: POST /query over httpx, X-API-Key header"]
    end

    clients -->|"MCP over Streamable HTTP"| app
    env -.->|"read at startup"| main
    t1 --> zi
    t2 -->|"provider=duckduckgo (default)"| ddg
    t2 -->|"provider=tavily"| tav
    t3 -->|"HTTP, 60 s timeout"| t2s


```

### Request sequence

One `tools/call` request, in order. The Host and Origin guard and `CORSMiddleware` are shown as one step because their relative order was not verified. The token check comes after the guard (observed 2026-11-21: a foreign `Host` without a token returns `421`, not `401`); the observed results are in [Verification](#verification).

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant U as uvicorn (HTTP or HTTPS)
    participant G as Host/Origin guard + CORS
    participant A as Bearer token check
    participant F as FastMCP
    participant T as Tool function
    participant X as External service

    C->>U: POST /mcp (JSON-RPC tools/call)
    U->>G: ASGI request
    alt Host not localhost or MCP_ALLOWED_HOSTS
        G-->>C: 421 Misdirected Request
    else Origin not in CORS_ALLOWED_ORIGINS
        G-->>C: 403 Forbidden
    else allowed
        G->>A: forward request
        alt token missing, malformed or unknown
            A-->>C: 401 Unauthorized
        else token valid
        A->>F: forward request
        F->>F: find tool, validate arguments against schema
        alt arguments invalid
            F-->>C: tool error (validation message)
        else arguments valid
            F->>T: await tool(**arguments)
            opt tool needs an external service
                T->>X: DuckDuckGo, Tavily or the text-to-SQL service
                Note over T,X: the blocking DuckDuckGo call runs in a worker thread via asyncio.to_thread, while Tavily and the text-to-SQL service use async httpx
                X-->>T: result or error
            end
            alt tool returns
                T-->>F: result
                F-->>C: tool result (CORS headers for allowed origins)
            else tool raises
                T-->>F: exception
                F-->>C: tool error "Error calling tool name: message"
            end
        end
        end
    end
```

### Startup and registration

```mermaid
flowchart LR
    s1["python -m src.server"] --> s2["load_dotenv()"]
    s2 --> s3["mcp = FastMCP(name='tools')"]
    s3 --> s4["register_all(mcp)"]
    s4 --> s5["each module: register(mcp) calls mcp.tool()(fn)"]
    s5 --> s6["main(): mcp.http_app(...)"]
    s6 --> s7["uvicorn.run(app, ssl_certfile, ssl_keyfile)"]
```

## Components

| File | Owns |
| --- | --- |
| `src/auth.py` | `build_auth()`: reads `AUTH_REQUIRED` and `AUTH_STATIC_TOKENS`, validates them, and returns the token verifier (or `None` when auth is explicitly off). Raises `AuthConfigError` on a missing or invalid configuration |
| `src/code_mode.py` | `build_code_mode()`: reads `CODE_MODE`, `CODE_MODE_MAX_TOOL_CALLS` and `CODE_MODE_TIMEOUT_SECONDS` and returns `fastmcp`'s experimental `CodeMode` transform, or `None` when off. Raises `CodeModeConfigError` on an invalid value or a missing sandbox library |
| `src/server.py` | The single entry point: the shared `FastMCP(name="tools", auth=build_auth())` instance, the HTTP app, CORS, the Host/Origin guard, optional TLS, and `main()`, which runs uvicorn |
| `src/tools/__init__.py` | `register_all(mcp)`, the one explicit list of tool modules |
| `src/tools/get_current_time.py` | The `get_current_time` function and its `register(mcp)` |
| `src/tools/web_search.py` | The `custom_web_search` function, its two provider helpers and its `register(mcp)` |
| `src/tools/text_to_sql.py` | The `text_to_sql` function, its `register(mcp)`, and the only integration point with the text-to-SQL service |

Import direction is one-way: `src/server.py` imports `register_all` from `src/tools`, which imports the tool modules; `register_all(mcp)` calls each module's `register(mcp)`. Tool modules import nothing from `src/server.py`; they receive the instance as an argument, so there is no circular import and no registration by import side effect. Tool functions stay plain module-level functions (registered with `mcp.tool()(fn)` inside `register`), so tests can import and call them directly without a server.

This replaced two earlier layouts. Until 2026-11-20 each tool file imported `mcp` from a root `server.py` and decorated itself with `@mcp.tool()`, and `main.py` imported every tool module only to trigger that registration. Later the same day the root `server.py` and `main.py` were merged into `src/server.py`, because the circular-import reason for keeping them apart no longer applied. The server runs with `python -m src.server`, or the `mcp-tools` console script declared in `pyproject.toml`.

Adding a tool means creating a file under `src/tools/` with a typed function and a `register(mcp)` that calls `mcp.tool()(fn)`, then adding the module to the import and `_MODULES` in `src/tools/__init__.py`. A module that is not listed there is not registered.

## Request path

1. A client sends MCP over HTTP to `/mcp`.
2. uvicorn serves the Starlette app returned by `mcp.http_app(path="/mcp", ...)`.
3. The Host and Origin guard (`host_origin_protection=True`) checks the `Host` header against localhost plus `MCP_ALLOWED_HOSTS`, and any `Origin` header against `CORS_ALLOWED_ORIGINS`. Failures return `421` (Host) or `403` (Origin).
4. `CORSMiddleware` adds response headers for origins in `CORS_ALLOWED_ORIGINS`.
4a. Authentication: the `Authorization: Bearer <token>` header is checked by the configured verifier. A missing, malformed or unknown token returns `401` with a `WWW-Authenticate` header, and no tool runs. Observed order, checked on 2026-11-21: the Host and Origin guard runs before this check (a foreign `Host` without a token returns `421`, not `401`; a foreign `Origin` returns `403`). The relative order of the CORS middleware and the token check was not verified.
5. The framework routes the call to the registered tool function and validates arguments against the generated schema.
6. The tool runs. The blocking DuckDuckGo search is moved to a worker thread with `asyncio.to_thread`; the Tavily and text-to-SQL calls are natively async through `httpx`.
7. The return value, or an exception turned into a tool error, goes back to the client.

## Framework

Status: **Implemented 2026-11-20.** The server runs on the `fastmcp` library (`FastMCP`, pinned `>=4.0.5,<5.0.0`, the same range `artha-mcp` uses; 4.2.3 was installed when this was written). Until that date it used the official `mcp` SDK's `MCPServer`. The change was made because the server is intended to serve individual users with per-user Keycloak authentication, per-tool permission tiers and 100+ tools, which `fastmcp` supports directly and `artha-mcp` already uses in production. `mcp` remains installed only as a transitive dependency of `fastmcp`; this repository no longer imports it.

The three tools were ported without changing their names, parameters or schemas. Authentication was added on 2026-11-21; see [Authentication](#authentication).

## HTTP app and request guard

`main()` in `src/server.py` builds the app with `mcp.http_app(path="/mcp", middleware=[...], host_origin_protection=True, allowed_hosts=..., allowed_origins=...)` and runs it with `uvicorn.run(...)`. Two requirements need more than the default launcher:

- **CORS.** A browser-based client such as Open WebUI calls the server directly from the page, so the browser enforces CORS and the server must send `Access-Control-Allow-Origin` for allowed origins. `CORSMiddleware` is passed as `middleware`.
- **TLS.** `uvicorn.run` takes `ssl_certfile` and `ssl_keyfile`, set from `TLS_CERT_FILE` and `TLS_KEY_FILE`.

`host_origin_protection=True` is set explicitly. With the library default (`None`) a request with `Host: evil.test` was accepted with `200` when this was tested on 2026-11-20; with `True` it returns `421`. Localhost hosts are accepted without configuration; any other address a client uses to reach the server, such as a VM IP or a public domain, must be listed in `MCP_ALLOWED_HOSTS`.

This replaces the earlier approach (commit `1214240`, 2026-09-11) of disabling DNS-rebinding protection entirely so that requests from a VM's address were accepted.

## Runtime configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Bind interface |
| `PORT` | `8100` | Listen port |
| `CORS_ALLOWED_ORIGINS` | `http://localhost:8080` | Comma-separated browser origins: sent as CORS headers and accepted by the Origin guard |
| `MCP_ALLOWED_HOSTS` | unset | Comma-separated extra `Host` header values the guard accepts; unset means localhost only |
| `TLS_CERT_FILE`, `TLS_KEY_FILE` | unset | When both are set the server serves HTTPS; when unset it serves plain HTTP |
| `TAVILY_API_KEY` | unset | Required only for `custom_web_search(provider="tavily")` |
| `TEXT_TO_SQL_API_URL` | `http://localhost:8000` | Base URL of the text-to-SQL service; the tool posts to `<URL>/query` |
| `TEXT_TO_SQL_API_KEY` | unset | Sent as the `X-API-Key` header. Required: the tool raises `TEXT_TO_SQL_API_KEY not configured` without it |
| `AUTH_REQUIRED` | `true` | `true`/`1`/`yes`/`on` or `false`/`0`/`no`/`off` (case-insensitive). Anything else stops startup. When true, the server will not start without `AUTH_STATIC_TOKENS` |
| `CODE_MODE` | `false` | `true`/`1`/`yes`/`on` or `false`/`0`/`no`/`off`. Anything else stops startup. When true, clients see `search`, `get_schema` and `execute` instead of the individual tools. Needs `pydantic-monty` (`pip install "fastmcp[code-mode]"`) or startup fails |
| `CODE_MODE_MAX_TOOL_CALLS` | `20` | Positive whole number: most `call_tool()` calls one `execute` may make |
| `CODE_MODE_TIMEOUT_SECONDS` | `60` | Positive number: wall-clock limit for one `execute` |
| `AUTH_STATIC_TOKENS` | unset | JSON object `{"<token>": {"client_id": "<name>", "scopes": ["<scope>"]}}`. Tokens of at least 16 characters. Required unless `AUTH_REQUIRED=false` |

`.env` is loaded with `python-dotenv` and is git-ignored. Only `.env.example`, which holds placeholders, is tracked. Secrets are named here by variable only. The `text_to_sql` variables are in the table above and in the section below.

## `text_to_sql` service integration

Status: **Implemented 2026-11-21.** `src/tools/text_to_sql.py` calls a separate text-to-SQL service over HTTP. It no longer imports the pipeline in-process.

Contract, as observed against a local instance of the service and read from its route code:

- Request: `POST {TEXT_TO_SQL_API_URL}/query`, JSON body `{"question": "<text>"}`, header `X-API-Key: {TEXT_TO_SQL_API_KEY}`.
- Success: HTTP 200 with a JSON object containing `final_answer`, `generated_sql`, `sql_result`, `company`, and the error fields `company_detection_error`, `validation_error`, `execution_error` (null when absent). Validation and execution errors arrive inside a 200 body.
- Company not recognised: HTTP 404 with `{"detail": "<message>"}`. The tool passes that message on. A bare `Not Found` is treated as a wrong URL.
- Bad credentials: 401 or 403. Malformed request: 422.

Behavior built into the tool:

- A fresh `httpx.AsyncClient` per call, 60 second timeout (`REQUEST_TIMEOUT_SECONDS`), no retries. A shared client with a common error-mapping layer is still planned.
- Error messages are fixed strings that never include the key, the URL or a response body; the only service text passed through is the user-facing `detail` or error field (full table in [Tools](../tools.md#errors)).
- The missing-key check happens before any request.

Effects on this repository:

- `src/tools/text_to_sql.py` is the only file that changed in `src/`. The tool's name, `question: str` parameter and description are unchanged, so existing client configurations keep working.
- Importing `src.server` no longer imports the pipeline, `torch` or `langsmith` (checked with `sys.modules`).
- `pyproject.toml` never listed the pipeline. The `rag-text-to-sql` git submodule and the `-e ./rag-text-to-sql` line in `requirements.txt` were removed on 2026-11-21 (the submodule had no local changes and no unpushed commits; the running service uses a separate clone). `requirements.txt` still lists the pipeline's heavy packages (`torch`, `langgraph`, `sqlalchemy`, `psycopg` and others), which nothing in this repository imports; it was not regenerated, and `pyproject.toml` is the accurate list of direct dependencies.
- The tool's `X-API-Key` credential is a shared service key, not a per-user identity. The service does not receive who the caller is. Per-user authentication on this server is still planned (below).

Verified 2026-11-21 against a local service: a correct revenue answer through the real tool, the company-not-recognised message, the credentials message for a wrong key, and the unavailable message for a closed port. Concurrency was checked directly against the service with 1, 4 and 8 simultaneous requests: all returned 200 and the correct figure, with total times of 16.6, 10.9 and 13.9 seconds (a small sample taken while another client was also using the service). Not verified: a deployed instance, the service's behavior at higher concurrency or under Bedrock rate limits, and 5xx responses from the real service.

## Code Mode

Status: **Implemented 2026-11-24, experimental, off by default.** It uses `fastmcp` 4.2.3's `fastmcp.experimental.transforms.code_mode.CodeMode`, which can change between versions. It follows the idea in Cloudflare's "Code Mode": the client sees a few meta-tools and reaches the real tools by writing code.

With `CODE_MODE=true`, `src/server.py` attaches the transform after `register_all`. Clients then see three tools instead of the registered ones:

- `search`: finds tools by keyword, over the tools the caller is allowed to see.
- `get_schema`: returns the parameters of named tools.
- `execute`: takes Python that calls `await call_tool(name, params)`. It runs in a `pydantic-monty` sandbox (a separate minimal interpreter, reporting `3.14.0 (Monty)`), and the result is returned as response text.

The registered tools are unchanged. Hidden tools stay callable by name: a direct `tools/call` of `get_current_time` still worked with the transform on, so hiding a tool is not access control. Per-tool `auth=require_scopes(...)` is applied to calls made from `execute`: with a stand-in sandbox, a caller without the scope could neither see nor call the protected tool (`Unknown tool`) and a caller with it could. No real tool has a scope yet.

Verified 2026-11-24, with `pydantic-monty` 1.6.0:

- Over real HTTP with static-token auth: the client lists `execute`, `get_schema` and `search`; a wrong token is rejected; two chained `get_current_time` calls return together through `execute`.
- In the sandbox: `os.environ`, `os.getenv`, `socket`, `urllib`, `httpx`, `subprocess`, `__import__`, `open()` and imports of this repository's code are refused or missing. A call limit, a 100 MB memory limit and the wall-clock limit all fired (an infinite loop stopped at 6 s).
- Startup fails with `CodeModeConfigError` for a typo in `CODE_MODE`, a non-positive limit, and (with the library hidden) a missing sandbox library. All 86 existing tests pass with the switch off.

Not verified: any real escape attempt beyond the ones above, behaviour with Open WebUI or other clients, per-tool scopes with the real sandbox (none exist yet), and how models cope with having to write code. `pydantic-monty` is not yet declared in `pyproject.toml`, and there are no tests of `src/code_mode.py` yet.

Trade-offs: a simple question takes more steps (search, optionally get_schema, then execute) than one direct call, and clients that show or approve tools by name will see only `execute`. It pays off with many tools or chained calls, not with three tools.

## Known gaps

- **Authentication is step 1 only.** `/mcp` requires a bearer token from a fixed table (see [Authentication](#authentication)). The tokens sit in plain text in the environment, never expire and cannot be revoked without a restart, so this is for development and learning. No tool checks scopes yet, so any valid token can call every tool.
- **Host and Origin allowlists must be kept accurate.** The guard is on, but `MCP_ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` have to list every address and browser origin clients really use.
- **`CORS_ALLOWED_ORIGINS` must stay an explicit list.** `*` was used briefly during testing and was replaced by the allowlist; it should not return once the server is reachable beyond the local machine.
- **TLS is optional and manually provisioned.** The repository serves HTTPS only when a certificate and key are supplied. The self-signed pair used for sandbox testing is git-ignored (`*.pem`) and tied to one environment's address.
- **Partial automated test coverage.** `tests/` covers all three tools and server-level registration. There are no tests for the Host/Origin guard.
- **No licence** has been chosen.

## Testing

Tests use `pytest` with `pytest-asyncio` (`asyncio_mode = "auto"` and `pythonpath = ["."]` in `pyproject.toml`); both are in the `dev` optional dependencies.

```sh
pip install -e ".[dev]"
python -m pytest -v
```

`tests/test_get_current_time.py` has 8 test cases: the UTC default, the output format, a fixed-offset zone (`Asia/Kolkata`), that the returned time is within 5 seconds of the real UTC clock, and rejection of an unknown zone and of three malformed names (`""`, `"../etc/passwd"`, `" UTC"`) with `ValueError`. They call the tool function directly, with no server and no network. All 8 passed on 2026-11-20. To confirm they can fail, the function was temporarily changed twice (default zone altered; unknown zone no longer raising) and the expected tests failed; the file was then restored.

`tests/test_web_search.py` has 11 test cases for `custom_web_search`, with no network access. DuckDuckGo is replaced by a fake `DDGS` class and Tavily by an `httpx.MockTransport`. Cases: result formatting for both providers, the empty-result message, that the default provider is DuckDuckGo and asks for 5 results, the Tavily request (method, URL, bearer header, JSON body), the missing-key `ValueError` raised before any request, and an HTTP 500 propagating as `httpx.HTTPStatusError` (current behavior, to be revisited with the shared API client). Two cases go through the in-memory `fastmcp` `Client`: an invalid `provider` is rejected with a validation error and nothing is searched, and the schema lists the `duckduckgo` and `tavily` choices with `duckduckgo` as default and `query` required. The protocol-level cases exist because calling the function directly skips validation: `custom_web_search("q", provider="bing")` silently uses DuckDuckGo.

An autouse fixture makes any real DuckDuckGo or `httpx` call fail and replaces `TAVILY_API_KEY` with a dummy value. This matters because `load_dotenv()` runs at import, so a developer's real key is otherwise present during tests. All 19 tests in `tests/` passed on 2026-11-20. The tool was temporarily broken four ways (default provider, missing-key check removed, result count changed, header format changed) and a careless test without a fake was added; each was caught and the files were restored.

`tests/test_text_to_sql.py` has 22 test cases (counting parametrized values) for `text_to_sql`, with no network access: the service is replaced by an `httpx.MockTransport`. Cases: the success format, the request (method, URL, `X-API-Key` header, JSON body), a trailing slash on the base URL, the default URL, each of the three error fields raised as `ValueError` and their precedence, the missing-key error raised before any request, timeout and connection failure messages, 401/403/500/422 messages that must not contain the key, URL or response body, the 404 `detail` pass-through and the generic 404, three malformed 200 responses, and the error text reaching a client through `fastmcp.Client`. An autouse fixture makes any real `httpx` call fail and replaces the key and URL with dummies. The tool was temporarily broken four ways (header dropped, response body leaked into a message, error order swapped, timeout not caught); each was caught and the file was restored.

`tests/test_server.py` has 6 test cases that check the server as a whole, using the in-memory `fastmcp` client and no network: `src.server` imports cleanly and is named `tools`; the registered tool names equal the set of public functions defined in every module file under `src/tools/` (discovered with `pkgutil` and `inspect`, so a new tool needs no test edit; this catches a defined-but-unregistered function, an unlisted module, and a registered name with no function; it relies on helpers starting with an underscore and the tool name equalling the function name); every module in `src/tools/` is listed in `_MODULES`; every listed module has a callable `register`; no two tools share a name; and every tool has a non-empty description and an object schema. The name check builds a fresh `FastMCP(name="strict", on_duplicate="error")` and runs `register_all` on it. `src/server.py` itself uses the library default, which on a repeated tool name only logs a warning (`Component already exists`) and carries on; whether to set `on_duplicate="error"` there is undecided. All 25 tests passed on 2026-11-20. The server was temporarily broken four ways (a module removed from `_MODULES`, an unlisted module file added, a module listed twice, a tool without a docstring) and the test for tool discovery was additionally checked against a defined-but-unregistered function; the matching tests failed each time and the files were restored.

`tests/test_auth.py` has 39 test cases (counting parametrized values). `build_auth()` is tested directly: nothing configured refuses to build (fail closed), a blank token list refuses, each explicit "off" value returns `None`, unrecognised `AUTH_REQUIRED` values raise, a valid table produces a `StaticTokenVerifier` holding exactly those tokens, nine kinds of malformed token configuration are rejected, error messages never contain a token, and the minimum token length is checked at the boundary. Real HTTP requests go through the actual web app with an in-process ASGI transport (the app's lifespan is run, as under uvicorn): no token, an unknown token and wrong authorization schemes return `401`; both configured tokens return `200`; a rejected response names no tools; auth explicitly off needs no token. Two cases reload the real `src.server` module to prove it passes the verifier to `FastMCP` and refuses to build when unconfigured; they work whether the file runs alone or inside the suite. One case records that the in-memory client bypasses auth. `tests/conftest.py` sets `AUTH_REQUIRED=false` for the session so the other files can import `src.server`. All 86 tests in `tests/` passed on 2026-11-21.

The tests do not cover the HTTP Host/Origin guard, and do not exercise the real DuckDuckGo or Tavily services or confirm Tavily's response shape against its documentation. Lowercase zone names (`asia/kolkata`) and zones with daylight saving are deliberately not asserted: the first depends on the host file system's case sensitivity, the second on the date. Test runs print 13 `DeprecationWarning`s that come from the `langsmith` pytest plugin installed in the virtual environment (it registers itself automatically; running `python -m pytest -p no:langsmith_plugin` gives a run with no warnings, and none are raised by this repository's code). Earlier versions of this document attributed them to importing the pipeline; that was wrong.

## Verification

Observed manually, not by an automated suite:

- The server starts with `python main.py` (before 2026-11-20; now `python -m src.server`) and answers on `/mcp`.
- Claude Code and Open WebUI connected and called the tools.
- A browser-origin preflight from an allowed origin received `access-control-allow-origin`; a disallowed origin did not and received a 400.

Verified on 2026-11-20 after moving to `fastmcp` and merging the entry point into `src/server.py` (started with `python -m src.server`), using a server on a spare port with `MCP_ALLOWED_HOSTS=vm.example.test` and a self-signed certificate:

- Every module in `src/tools/` is listed in `_MODULES` (checked by comparing the directory with the list).
- An in-memory `fastmcp` client listed the three tools, called `get_current_time`, and received a tool error for an unknown timezone and for an invalid `provider`.
- Over HTTPS, an `initialize` request returned `200` for the localhost `Host`, `200` for the allowlisted `Host`, and `421` for `Host: evil.test`.
- A request with `Origin: http://localhost:8080` returned `200` with `access-control-allow-origin: http://localhost:8080`; `Origin: http://example.com` returned `403`.

Not re-verified after the move: Claude Code, Open WebUI, Claude Desktop (`mcp-remote`) and the NemoClaw sandbox, which were tested on the earlier SDK-based server, and the `text_to_sql` and `custom_web_search` tools against their live backends.

Not verified: behavior under concurrent load, resource limits, long-running connections, or any deployment outside local and VM testing.

## Authentication

Status: **Step 1 of 3 implemented 2026-11-21.** The server requires a bearer token on `/mcp`. Steps 2 (signed JWTs, expiry, issuer and audience checks) and 3 (per-tool scopes) are planned and not built. The purpose of this server is learning how MCP authentication works, so the steps use `fastmcp` built-ins with no external identity service.

Step 1, as built:

- `src/auth.py` `build_auth()` returns `fastmcp`'s `StaticTokenVerifier` over the tokens in `AUTH_STATIC_TOKENS`. `src/server.py` passes it as `FastMCP(name="tools", auth=build_auth())`.
- **Fail closed.** `AUTH_REQUIRED` defaults to true. With auth required and no tokens configured, building the server raises `AuthConfigError`, so the process exits before it listens. An unrecognised `AUTH_REQUIRED` value (for example `flase`) is an error, never "off". Turning auth off requires an explicit `AUTH_REQUIRED=false`.
- Tokens must be at least 16 characters, each with a non-empty `client_id` and a list of string `scopes`. Error messages name the entry's position and never include a token.
- Responses, observed on 2026-11-21 against a live server over HTTPS: no token `401`; unknown token `401` with `error="invalid_token"`; token without the `Bearer` scheme `401`; a configured token `200`. A rejected response names no tools.
- Authentication is enforced by the HTTP layer only. The in-memory `fastmcp.Client(mcp)` used by tests skips it, so a test of authentication must send real HTTP requests (`tests/test_auth.py` does, through an in-process ASGI transport).
- `tests/conftest.py` sets `AUTH_REQUIRED=false` for the test session so the other test files can import `src.server`. `tests/test_auth.py` builds its own servers with auth on.

Not done, and relevant security facts:

- The static tokens are plain text in the environment, have no expiry, and are shared secrets, not per-user logins. `fastmcp` documents `StaticTokenVerifier` as not for production.
- The `scopes` values are stored but no tool checks them yet (step 3).
- Identity is available to a tool through the verified token, but no tool reads it yet.
- Tokens travel in a header. With TLS off they cross the network in clear text, so serve HTTPS (`TLS_CERT_FILE`, `TLS_KEY_FILE`) wherever this is reachable beyond localhost.
- No rate limiting, audit log or token revocation.

Verified 2026-11-21: 39 test cases in `tests/test_auth.py`, including the real `src.server` module rejecting an unconfigured start. The code was temporarily broken six ways (default flipped to open, a typo treated as off, `auth=` not passed in `src/server.py`, the length check removed, a token leaked into an error message, a verifier that accepts any token); each was caught and the files were restored. A live server over HTTPS (the `.env` certificate and key) returned the responses above, refused to start with nothing configured, and kept returning `421` for a foreign `Host` with a valid token. No token appeared in the server log. Not verified: Claude Code, Open WebUI, `mcp-remote` or NemoClaw sending the `Authorization` header, which each client must be configured to do.

Keycloak, as used by the separate `artha-mcp` server, was considered and is not planned here. No decision to adopt it is recorded.
