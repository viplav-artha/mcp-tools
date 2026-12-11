# Tools

This server exposes three MCP tools over Streamable HTTP at `/mcp`. Each tool lives in its own file under `src/tools/` as a plain typed function, with a `register(mcp)` function that calls `mcp.tool()` on it. `src/server.py` creates the shared `mcp` instance and `src/tools/__init__.py`'s `register_all` calls each module's `register`; the tool files do not import the server. The framework (`fastmcp`) derives each tool's JSON schema from the function's type hints and its description from the docstring, so the code is the source of truth for the contract below. The server is a protocol adapter: it does not hold conversation state, call a model itself, or decide when a tool is used.

| Tool | File | External dependency |
| --- | --- | --- |
| `get_current_time` | `src/tools/get_current_time.py` | None |
| `custom_web_search` | `src/tools/web_search.py` | DuckDuckGo (default, no key); Tavily (optional, `TAVILY_API_KEY`) |
| `text_to_sql` | `src/tools/text_to_sql.py` | A separate text-to-SQL HTTP service (`TEXT_TO_SQL_API_URL`, `TEXT_TO_SQL_API_KEY`) |

With `CODE_MODE=true` (off by default) clients do not see these tools directly: they see `search`, `get_schema` and `execute`, and call the tools below from sandboxed Python. The tools themselves are unchanged. See [Server design](architecture/server-design.md#code-mode).

## Error behavior

A tool that raises an exception does not crash the server. The framework catches it and returns a tool error whose text is `Error calling tool '<name>': <exception message>`, which the client passes to the model. Tools here raise `ValueError` for bad input or a domain failure so the message is readable by the model. Other exceptions (network failures, upstream errors) propagate unwrapped and are reported the same way, with whatever message the underlying library produced. `mask_error_details` is not set, so exception messages are visible to the caller; this must be revisited before the server returns data from internal backends.

## `get_current_time`

Returns the current date and time in an IANA timezone.

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `timezone` | `str` | `"UTC"` | IANA name such as `America/New_York` or `Asia/Kolkata` |

Returns a string formatted `%Y-%m-%d %H:%M:%S %Z (%z)`. An unknown zone raises `ValueError` naming the bad value and suggesting valid examples. The implementation uses the standard library `zoneinfo`; no network call and no key.

## `custom_web_search`

Searches the web and returns up to five results as a numbered list of title, URL and snippet, separated by blank lines. Returns `No results found.` when the provider returns nothing.

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `query` | `str` | required | The search query |
| `provider` | `"duckduckgo"` or `"tavily"` | `"duckduckgo"` | Search backend |

`provider` is a `Literal`, so the schema carries an enum and the framework rejects any other value with a validation error before the function body runs.

The tool description tells the calling model to prefer `duckduckgo`, which is free, and to use `tavily`, which is paid, only when a query needs more accurate or recent results or when a DuckDuckGo search came back empty or insufficient. The cost guidance lives in the docstring because that text is what the model sees.

- `duckduckgo` runs the blocking `ddgs` client in a worker thread through `asyncio.to_thread`.
- `tavily` posts to Tavily's search endpoint with `httpx` using a 15-second timeout. It reads `TAVILY_API_KEY` from the environment and raises `ValueError("TAVILY_API_KEY not configured")` if it is unset. A non-2xx response raises the `httpx` status error unwrapped.

### Name

The tool was originally called `web_search`. It is `custom_web_search` because a NemoClaw/OpenClaw sandbox has its own built-in `web_search` concept, and the agent resolved requests for `web_search` to that built-in instead of this server's tool. The exposed name comes from the Python function name, so the rename was a function rename only; the file kept its original name. This collision was observed in that environment; it is not a limitation of MCP clients in general.

## `text_to_sql`

Answers a natural-language financial question by generating SQL, running it against the financial database, and returning a plain-English answer.

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `question` | `str` | required | The question, for example "what was Futwork's total revenue in March 2026?" |

The data currently covers a single company (Futwork). The service detects the company from the question text; the tool does not take a company parameter.

The tool calls `POST {TEXT_TO_SQL_API_URL}/query` with the JSON body `{"question": ...}` and the header `X-API-Key: {TEXT_TO_SQL_API_KEY}`, using a 60 second timeout (`REQUEST_TIMEOUT_SECONDS`). `TEXT_TO_SQL_API_URL` defaults to `http://localhost:8000`. On success it returns the service's final answer followed by the SQL that was run:

```
<final answer>

(SQL used: <generated SQL>)
```

### Errors

Every failure is a `ValueError`, which the client sees as `Error calling tool 'text_to_sql': <message>`. None of the messages contains the key, the URL or a response body, except the service's own user-facing text noted below.

| Condition | Message |
| --- | --- |
| `TEXT_TO_SQL_API_KEY` unset | `TEXT_TO_SQL_API_KEY not configured` (raised before any request) |
| Timeout | `The text-to-SQL service timed out. Try again.` |
| Connection failure | `The text-to-SQL service is unavailable. Try again later.` |
| HTTP 401 or 403 | `The text-to-SQL service rejected this server's credentials.` |
| HTTP 404 with a readable `detail` | The `detail` text, passed on unchanged. The service uses 404 for "could not determine which company the question refers to". A bare `Not Found` (wrong URL) is treated as the generic case below. |
| Any other non-200 status (including 422) | `The text-to-SQL service failed (HTTP <status>).` |
| 200 that is not JSON, not an object, or lacks `final_answer` or `generated_sql` | `The text-to-SQL service returned an unreadable response.` |
| 200 with `company_detection_error`, `validation_error` or `execution_error` set | That field's text, checked in that order |

Each call is a fresh run; the tool does no caching and no retries. The HTTP call is natively async, so it does not use a worker thread. A call took about 10 to 17 seconds against a local service on 2026-11-21.

Unlike `get_current_time`, this tool cannot work without the service running and the key configured. If the service's knowledge store is empty it does not fail; it can produce SQL without schema grounding, so an answer that looks wrong is worth checking against the returned SQL.

Verified on 2026-11-21 against a local instance of the service: a correct answer for a Futwork revenue question, the company-not-recognised message for an off-topic question, the credentials message for a wrong key, and the unavailable message for a closed port. Not verified: behavior under a service restart mid-request, the service's 5xx responses (covered only by fake responses in tests), and any deployed (non-local) instance.

## What is not covered

Automated tests in `tests/` cover all three tools without network access (fakes replace DuckDuckGo, Tavily and the text-to-SQL service), plus tool registration and the in-memory protocol path (see [Server design](architecture/server-design.md#testing)). They do not call the real DuckDuckGo, Tavily or text-to-SQL service, so end-to-end behavior against those was checked manually. Every request to `/mcp` must carry a valid bearer token (see [Authentication](architecture/server-design.md#authentication)); the tools themselves do not yet check scopes, so any valid token can call every tool.
