import json
import os

from fastmcp.server.auth import AuthProvider
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

MIN_TOKEN_LENGTH = 16

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


class AuthConfigError(RuntimeError):
    """The auth environment variables are missing or invalid.

    Raised at startup so a misconfigured server never runs, and never open.
    Messages name the variable but never include a token.
    """


def _auth_required() -> bool:
    # Fail closed: unset means "required". An unrecognised value is an error,
    # not "off", so a typo can never switch authentication off by accident.
    raw = os.getenv("AUTH_REQUIRED", "true").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise AuthConfigError("AUTH_REQUIRED must be true or false")


def _parse_static_tokens(raw: str) -> dict[str, dict]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise AuthConfigError("AUTH_STATIC_TOKENS is not valid JSON") from None

    if not isinstance(parsed, dict) or not parsed:
        raise AuthConfigError(
            "AUTH_STATIC_TOKENS must be a non-empty JSON object: "
            '{"<token>": {"client_id": "<name>", "scopes": ["<scope>"]}}'
        )

    tokens: dict[str, dict] = {}
    for position, (token, claims) in enumerate(parsed.items(), start=1):
        where = f"AUTH_STATIC_TOKENS entry {position}"
        if len(token) < MIN_TOKEN_LENGTH:
            raise AuthConfigError(f"{where}: token is shorter than {MIN_TOKEN_LENGTH} characters")
        if not isinstance(claims, dict):
            raise AuthConfigError(f"{where}: value must be an object")
        client_id = claims.get("client_id")
        if not isinstance(client_id, str) or not client_id.strip():
            raise AuthConfigError(f"{where}: client_id must be a non-empty string")
        scopes = claims.get("scopes", [])
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise AuthConfigError(f"{where}: scopes must be a list of strings")
        tokens[token] = {"client_id": client_id, "scopes": scopes}
    return tokens


def build_auth() -> AuthProvider | None:
    """Return the verifier the server should use, or None when auth is off.

    Step 1 of the auth work: a fixed table of tokens, each tied to a user name
    and a list of scopes. For development and learning only, because the tokens
    sit in plain text in the environment.
    """
    if not _auth_required():
        return None

    raw = os.getenv("AUTH_STATIC_TOKENS", "").strip()
    if not raw:
        raise AuthConfigError(
            "Authentication is required but AUTH_STATIC_TOKENS is not set. "
            "Set it, or set AUTH_REQUIRED=false for local development."
        )
    return StaticTokenVerifier(tokens=_parse_static_tokens(raw))
