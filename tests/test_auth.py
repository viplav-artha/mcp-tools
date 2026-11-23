import json

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

from src.auth import MIN_TOKEN_LENGTH, AuthConfigError, build_auth
from src.tools import register_all

ALICE = "alice-token-0123456789"
BOB = "bob-token-9876543210zz"
TOKENS = {
    ALICE: {"client_id": "alice", "scopes": ["search", "sql"]},
    BOB: {"client_id": "bob", "scopes": ["search"]},
}


@pytest.fixture(autouse=True)
def clean_auth_environment(monkeypatch):
    """Start every test with both auth variables unset.

    tests/conftest.py sets AUTH_REQUIRED=false for the session, so each test
    here chooses its own values explicitly.
    """
    monkeypatch.delenv("AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("AUTH_STATIC_TOKENS", raising=False)
    # These tests are about the static-token mode. Set it explicitly rather than
    # deleting it: a developer's .env may say AUTH_MODE=keycloak, and
    # load_dotenv() (run when src.server is imported or reloaded) refills any
    # variable that is missing, but never overrides one that is already set.
    monkeypatch.setenv("AUTH_MODE", "static")


def _configure(monkeypatch, *, required="true", tokens=TOKENS):
    monkeypatch.setenv("AUTH_REQUIRED", required)
    if tokens is not None:
        monkeypatch.setenv("AUTH_STATIC_TOKENS", json.dumps(tokens))


# ---------------------------------------------------------------------------
# build_auth(): reading and validating the environment
# ---------------------------------------------------------------------------


# Test 1: FAIL CLOSED. Nothing configured means the server refuses to build,
# it does not quietly run open.
def test_nothing_configured_refuses_to_start():
    with pytest.raises(AuthConfigError, match="AUTH_STATIC_TOKENS is not set"):
        build_auth()


# Test 2: auth required but the token list is blank is the same refusal.
def test_blank_token_list_refuses_to_start(monkeypatch):
    monkeypatch.setenv("AUTH_STATIC_TOKENS", "   ")

    with pytest.raises(AuthConfigError, match="not set"):
        build_auth()


# Test 3: auth can be switched off, but only explicitly.
@pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", "off", " False "])
def test_explicitly_disabled_returns_none(monkeypatch, value):
    monkeypatch.setenv("AUTH_REQUIRED", value)

    assert build_auth() is None


# Test 4: a typo must not switch auth off. Anything unrecognised is an error.
@pytest.mark.parametrize("value", ["flase", "", "maybe", "2"])
def test_unrecognised_auth_required_value_is_an_error(monkeypatch, value):
    monkeypatch.setenv("AUTH_REQUIRED", value)

    with pytest.raises(AuthConfigError, match="AUTH_REQUIRED must be true or false"):
        build_auth()


# Test 5: a valid configuration produces a verifier holding exactly our tokens.
@pytest.mark.parametrize("required", ["true", "1", "yes", "on"])
def test_valid_configuration_builds_a_verifier(monkeypatch, required):
    _configure(monkeypatch, required=required)

    verifier = build_auth()

    assert isinstance(verifier, StaticTokenVerifier)
    assert verifier.tokens == TOKENS


# Test 6: malformed token configuration is rejected at startup.
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("not json", "not valid JSON"),
        ('["a", "b"]', "non-empty JSON object"),
        ("{}", "non-empty JSON object"),
        (json.dumps({"short": {"client_id": "x"}}), "shorter than"),
        (json.dumps({ALICE: "just a string"}), "value must be an object"),
        (json.dumps({ALICE: {"scopes": []}}), "client_id must be a non-empty string"),
        (json.dumps({ALICE: {"client_id": "  "}}), "client_id must be a non-empty string"),
        (json.dumps({ALICE: {"client_id": "a", "scopes": "search"}}), "scopes must be a list"),
        (json.dumps({ALICE: {"client_id": "a", "scopes": [1, 2]}}), "scopes must be a list"),
    ],
)
def test_malformed_tokens_are_rejected(monkeypatch, raw, expected):
    monkeypatch.setenv("AUTH_STATIC_TOKENS", raw)

    with pytest.raises(AuthConfigError, match=expected):
        build_auth()


# Test 7: an error message never contains a token, even when the bad entry is
# the one holding the secret.
def test_error_messages_do_not_leak_tokens(monkeypatch):
    monkeypatch.setenv(
        "AUTH_STATIC_TOKENS", json.dumps({ALICE: {"client_id": "a", "scopes": "oops"}})
    )

    with pytest.raises(AuthConfigError) as excinfo:
        build_auth()

    assert ALICE not in str(excinfo.value)


# Test 8: the minimum token length is enforced exactly at the boundary.
def test_token_length_boundary(monkeypatch):
    ok = "x" * MIN_TOKEN_LENGTH
    too_short = "x" * (MIN_TOKEN_LENGTH - 1)

    monkeypatch.setenv("AUTH_STATIC_TOKENS", json.dumps({ok: {"client_id": "a"}}))
    assert build_auth() is not None

    monkeypatch.setenv("AUTH_STATIC_TOKENS", json.dumps({too_short: {"client_id": "a"}}))
    with pytest.raises(AuthConfigError, match="shorter than"):
        build_auth()


# ---------------------------------------------------------------------------
# Real HTTP requests. Authentication is enforced by the HTTP layer, so these go
# through the actual web app (in-process, no network port is opened).
# ---------------------------------------------------------------------------

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _build_server(monkeypatch, **configure):
    _configure(monkeypatch, **configure)
    server = FastMCP(name="auth-test", auth=build_auth())
    register_all(server)
    return server


async def _post(server, authorization=None):
    app = server.http_app(path="/mcp")
    headers = dict(MCP_HEADERS)
    if authorization is not None:
        headers["Authorization"] = authorization
    # The app's lifespan must be running, as it is under uvicorn.
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            return await client.post("/mcp", json=INITIALIZE, headers=headers)


# Test 9: no Authorization header: rejected, and told to authenticate.
async def test_request_without_token_is_rejected(monkeypatch):
    response = await _post(_build_server(monkeypatch))

    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


# Test 10: a token we never issued is rejected.
async def test_unknown_token_is_rejected(monkeypatch):
    response = await _post(_build_server(monkeypatch), "Bearer not-a-real-token-123456")

    assert response.status_code == 401
    assert "invalid_token" in response.headers["www-authenticate"]


# Test 11: the right token with the wrong scheme word is rejected.
@pytest.mark.parametrize("prefix", ["", "Basic ", "Token "])
async def test_wrong_authorization_scheme_is_rejected(monkeypatch, prefix):
    response = await _post(_build_server(monkeypatch), f"{prefix}{ALICE}")

    assert response.status_code == 401


# Test 12: a valid token is accepted. Both configured users work.
@pytest.mark.parametrize("token", [ALICE, BOB])
async def test_valid_token_is_accepted(monkeypatch, token):
    response = await _post(_build_server(monkeypatch), f"Bearer {token}")

    assert response.status_code == 200
    assert "protocolVersion" in response.text


# Test 13: a rejected request reveals nothing about the server's tools.
async def test_rejected_request_leaks_no_tool_information(monkeypatch):
    response = await _post(_build_server(monkeypatch))

    for name in ("get_current_time", "custom_web_search", "text_to_sql"):
        assert name not in response.text


# Test 14: with auth explicitly off (local development), no token is needed.
async def test_auth_off_allows_requests_without_a_token(monkeypatch):
    server = _build_server(monkeypatch, required="false", tokens=None)

    response = await _post(server)

    assert response.status_code == 200


# Test 15: the in-memory test client skips the HTTP layer, so it is NOT
# protected. This is why the other test files can use it freely, and why
# authentication can only be tested through real HTTP requests like above.
async def test_in_memory_client_bypasses_auth(monkeypatch):
    server = _build_server(monkeypatch)

    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}

    assert "get_current_time" in names


def _load_real_server():
    """Import src.server, or reload it if it is already imported.

    It builds the server at import time, so a fresh build with different
    environment variables needs a reload. Works the same whether this file runs
    alone (module not imported yet) or inside the full suite (already imported).
    """
    import importlib
    import sys

    if "src.server" in sys.modules:
        return importlib.reload(sys.modules["src.server"])
    return importlib.import_module("src.server")


# Test 16: the REAL server module wires the verifier in. The tests above build
# their own servers, so without this one a deleted `auth=build_auth()` in
# src/server.py would go unnoticed. The module is rebuilt with auth on, then
# rebuilt again with auth off so the rest of the session sees it as before.
def test_real_server_module_uses_the_verifier(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("AUTH_REQUIRED", "true")
        patch.setenv("AUTH_STATIC_TOKENS", json.dumps(TOKENS))
        try:
            assert isinstance(_load_real_server().mcp.auth, StaticTokenVerifier)
        finally:
            patch.setenv("AUTH_REQUIRED", "false")
            restored = _load_real_server()

    assert restored.mcp.auth is None


# Test 17: the real server module refuses to be built with auth required and
# nothing configured. This is the fail-closed rule at the real entry point.
def test_real_server_module_fails_closed(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("AUTH_REQUIRED", "true")
        patch.delenv("AUTH_STATIC_TOKENS", raising=False)
        try:
            with pytest.raises(AuthConfigError):
                _load_real_server()
        finally:
            patch.setenv("AUTH_REQUIRED", "false")
            _load_real_server()
