import json
import os

from fastmcp.server.auth import AuthProvider
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.auth.providers.keycloak import KeycloakAuthProvider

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


def _require_url(name: str) -> str:
    """Return the value of an http(s) URL variable, or raise naming the variable."""
    value = os.getenv(name, "").strip()
    if not value:
        raise AuthConfigError(f"{name} must be set when AUTH_MODE=keycloak")
    if not value.startswith(("http://", "https://")):
        raise AuthConfigError(f"{name} must start with http:// or https://")
    return value.rstrip("/")


def _required_scopes() -> list[str] | None:
    """Scopes a Keycloak token must carry, from KEYCLOAK_REQUIRED_SCOPES.

    Unset: None, which keeps fastmcp's default of ["openid"]. Set: a
    comma-separated list, and a blank value means no scope is required (the
    token still has to be validly signed, unexpired and from this realm).
    `openid` is an OpenID Connect marker, not a permission. A client registered
    through Keycloak's dynamic registration may get tokens without it.
    """
    raw = os.getenv("KEYCLOAK_REQUIRED_SCOPES")
    if raw is None:
        return None
    return [scope.strip() for scope in raw.split(",") if scope.strip()]


def _build_keycloak() -> AuthProvider:
    """Verify tokens issued by a Keycloak realm.

    Keycloak signs each token with its private key. This server only needs the
    realm's public keys, which fastmcp downloads from the realm's JWKS address,
    so no secret is stored here. A token is accepted only if its signature,
    issuer, expiry and scopes (and audience, when set) are all correct.
    """
    return KeycloakAuthProvider(
        # e.g. http://localhost:9090/realms/mcp-learning (also the expected issuer)
        realm_url=_require_url("KEYCLOAK_REALM_URL"),
        # Public URL of THIS server, advertised to clients so they can find the login.
        base_url=_require_url("MCP_BASE_URL"),
        # Optional: only accept tokens issued for this server (the "aud" claim).
        audience=os.getenv("KEYCLOAK_AUDIENCE", "").strip() or None,
        required_scopes=_required_scopes(),
    )


def _build_static() -> AuthProvider:
    raw = os.getenv("AUTH_STATIC_TOKENS", "").strip()
    if not raw:
        raise AuthConfigError(
            "Authentication is required but AUTH_STATIC_TOKENS is not set. "
            "Set it, or set AUTH_REQUIRED=false for local development."
        )
    return StaticTokenVerifier(tokens=_parse_static_tokens(raw))


def build_auth() -> AuthProvider | None:
    """Return the verifier the server should use, or None when auth is off.

    AUTH_MODE picks how a token is checked:
      static   (default) a fixed table of tokens in AUTH_STATIC_TOKENS.
               Development and learning only: plain text, no expiry.
      keycloak signed tokens issued by a Keycloak realm.
    Fail closed in both modes: required auth with missing settings raises.
    """
    if not _auth_required():
        return None

    mode = os.getenv("AUTH_MODE", "static").strip().lower()
    if mode == "static":
        return _build_static()
    if mode == "keycloak":
        return _build_keycloak()
    raise AuthConfigError("AUTH_MODE must be static or keycloak")
