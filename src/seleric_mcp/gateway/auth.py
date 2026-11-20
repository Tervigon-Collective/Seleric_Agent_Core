"""HTTP auth for the streamable-http transport.

Accepts either:
  1. The shared MCP_SERVICE_TOKEN (Cursor, Seleric Agent, scripts), or
  2. A short-lived OAuth access JWT minted by gateway.oauth (ChatGPT, etc.).

stdio trusts the local process and skips this entirely. OAuth discovery and
authorize/token/register paths are left unauthenticated so ChatGPT can run the
OAuth 2.1 flow.

Scopes are per request: the service token gets ``settings.caller_scopes``; an
OAuth JWT gets the same minus every ``:write`` scope (owner decision: only
Seleric_Agent, on the service token, may write). They ride on the ASGI
``scope["state"]`` because the MCP transport hands tools the Starlette request,
not the middleware's context.
"""

from __future__ import annotations

import hmac
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .oauth import public_base, verify_access_token

_STATE_KEY = "seleric_scopes"
_CALLER_KEY = "seleric_caller"
# Ads v2 (D-239): ads scopes come only from a per-agent key (ads_api_keys) or an
# admin-mapped OAuth client; the shared service token keeps ads:read only.
ADS_WRITE_SCOPES = frozenset({"ads:write", "ads:admin"})
_ROLE_SCOPES = {
    "viewer": frozenset({"ads:read"}),
    "operator": frozenset({"ads:read", "ads:write"}),
    "admin": frozenset({"ads:read", "ads:write", "ads:admin"}),
}

# Paths that must stay open for OAuth discovery + the authorization-code flow.
_PUBLIC_PREFIXES = (
    "/.well-known/",
    "/oauth/",
    "/ads/admin",  # own sign-in (personal admin key cookie), see ads/admin_page.py
)


class BearerTokenMiddleware:
    def __init__(self, app: ASGIApp, token: str, settings: Any | None = None,
                 key_lookup: Any = None, oauth_role: Any = None):
        self.app = app
        self.token = token or ""
        self.settings = settings
        self.key_lookup = key_lookup  # secret -> ads_api_keys row | None
        self.oauth_role = oauth_role  # oauth client -> role | None

    def _www_authenticate(self) -> str:
        base = public_base(self.settings) if self.settings is not None else ""
        if base:
            meta = f'{base}/.well-known/oauth-protected-resource'
            return f'Bearer resource_metadata="{meta}", scope="mcp"'
        return 'Bearer scope="mcp"'

    def _scopes_for(self, supplied: str) -> frozenset[str] | None:
        """Granted scopes for a bearer, or None when it is not authorized."""
        found = self._caller_for(supplied)
        return None if found is None else found[0]

    def _caller_for(self, supplied: str) -> tuple[frozenset[str], dict] | None:
        """(scopes, caller) for a bearer, or None when it is not authorized."""
        granted = frozenset(getattr(self.settings, "caller_scopes", frozenset())) - ADS_WRITE_SCOPES
        if self.key_lookup is not None:
            row = self.key_lookup(supplied)
            if row is not None:
                key_scopes = frozenset(x for x in row["scopes"].split(",") if x)
                # A per-agent key carries its own ads scopes, plus the server's read scopes.
                scopes = frozenset(s for s in granted if ":write" not in s) | key_scopes
                return scopes, {"id": row["name"], "kind": "api_key", "role": row["role"],
                                "email": row.get("email")}
        if self.token and hmac.compare_digest(supplied, self.token):
            return granted, {"id": "service", "kind": "service", "role": "viewer", "email": None}
        if self.settings is not None and getattr(self.settings, "mcp_oauth_enabled", False):
            claims = verify_access_token(self.settings, supplied)
            if claims is not None:
                client = str(claims.get("sub") or "mcp-oauth")
                role = (self.oauth_role(client) if self.oauth_role else None) or "viewer"
                base = frozenset(s for s in granted if ":write" not in s)
                return base | _ROLE_SCOPES.get(role, frozenset()), {
                    "id": f"oauth:{client}", "kind": "oauth", "role": role, "email": None}
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        auth = request.headers.get("authorization", "")
        supplied = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        # Also accept raw token without scheme for legacy callers that only send the secret.
        if not supplied and auth and not auth.lower().startswith("bearer "):
            supplied = auth.strip()
        found = self._caller_for(supplied) if supplied else None
        if found is None:
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": self._www_authenticate()},
            )
            await response(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state[_STATE_KEY], state[_CALLER_KEY] = found
        await self.app(scope, receive, send)


def request_scopes(settings: Any) -> frozenset[str]:
    """Scopes for the current tool call. No MCP request context or no HTTP
    request (stdio, in-process tests) -> the configured scopes. An HTTP request
    that bypassed the middleware -> read-only (fail closed)."""
    from mcp.server.lowlevel.server import request_ctx

    configured = frozenset(settings.caller_scopes)
    try:
        request = request_ctx.get().request
    except LookupError:
        return configured
    if request is None:
        return configured
    state = getattr(request, "scope", {}).get("state") or {}
    scopes = state.get(_STATE_KEY)
    if scopes is None:
        return frozenset(s for s in configured if ":write" not in s)
    return frozenset(scopes)


def request_caller(settings: Any) -> dict:
    """Caller for the current tool call: {id, kind, role, email, scopes}. No HTTP
    request (stdio, in-process) -> 'local' with the configured role
    (ADS_LOCAL_ROLE, default viewer). A request that bypassed the middleware ->
    anonymous viewer (fail closed)."""
    from mcp.server.lowlevel.server import request_ctx

    scopes = request_scopes(settings)
    try:
        request = request_ctx.get().request
    except LookupError:
        request = None
    if request is None:
        role = getattr(settings, "ads_local_role", "viewer")
        return {"id": "local", "kind": "local", "role": role, "email": None,
                "scopes": (scopes - ADS_WRITE_SCOPES) | _ROLE_SCOPES.get(role, frozenset())}
    caller = (getattr(request, "scope", {}).get("state") or {}).get(_CALLER_KEY)
    if caller is None:
        return {"id": "anonymous", "kind": "none", "role": "viewer", "email": None,
                "scopes": frozenset(s for s in scopes if ":write" not in s and s != "ads:admin")}
    return {**caller, "scopes": scopes}
