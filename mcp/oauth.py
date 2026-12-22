"""OAuth 2.1 endpoints for the Kindred MCP server.

Implements the MCP Authorization spec
(https://modelcontextprotocol.io/specification/draft/basic/authorization):

  - GET  /.well-known/oauth-protected-resource     (RFC 9728)
  - GET  /.well-known/oauth-authorization-server   (RFC 8414)
  - POST /oauth/register                            (RFC 7591)
  - GET  /oauth/authorize  → 302 to web app /mcp-auth relay page
  - POST /oauth/code-from-session ← web app posts Supabase token after OAuth
  - POST /oauth/token      → issues HS256 JWT (and refresh token)

Routes are registered as ``@mcp.custom_route()`` on the FastMCP instance via
``register_routes(mcp_obj)`` — invoked from ``main.py`` after the FastMCP
instance is constructed (avoids circular imports).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote_plus, urlencode, urlsplit

import httpx
import jwt
from mcp.server.fastmcp import FastMCP
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from oauth_state import (
    Entry,
    auth_codes,
    cleanup_and_get,
    cleanup_and_pop,
    cleanup_and_store,
    hash_credential,
    oauth_sessions,
    refresh_tokens,
    registered_clients,
)
from services.oauth_store import (
    StoreUnavailableError,
    delete_refresh_token,
    revoke_refresh_token_family,
    save_refresh_token,
    save_registered_client,
)
from settings import settings

logger = logging.getLogger(__name__)

AUTH_CODE_TTL_SECONDS = 60 * 10  # 10 minutes
SESSION_TTL_SECONDS = 60 * 10  # 10 minutes
JWT_EXPIRY_SECONDS = 60 * 60 * 24 * 7  # 7 days
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
MAX_CLIENT_NAME_LENGTH = 100
# Longest chain of key-derived tokens the previous version could issue (#185).
LEGACY_CHAIN_LENGTH = 750

WEB_APP_ORIGIN = "https://kindred.interstellarai.net"

_CORS_HEADERS = {
    "Access-Control-Allow-Origin": WEB_APP_ORIGIN,
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


def _cors_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers=_CORS_HEADERS,
    )


async def store_full_response(_request: Request, exc: Exception) -> Response:
    """Exception handler for ``StoreFullError``.

    Carries the CORS headers because the web app calls code-from-session
    cross-origin and could not read the error without them.
    """
    logger.error("MCP OAuth: %s", exc)
    return JSONResponse(
        {
            "error": "temporarily_unavailable",
            "error_description": "Server is at capacity, connect again later",
        },
        status_code=503,
        headers={**_CORS_HEADERS, "Retry-After": "60"},
    )


def _base_url() -> str:
    """Public base URL of the MCP server (no trailing slash). Raises 501 if unset."""
    if not settings.mcp_base_url:
        raise HTTPException(status_code=501, detail="MCP_BASE_URL not configured")
    return settings.mcp_base_url.rstrip("/")


def _create_jwt(user_id: str, email: str | None) -> str:
    """Mint an HS256 JWT signed with ``settings.secret_key``."""
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + JWT_EXPIRY_SECONDS,
    }
    if email:
        payload["email"] = email
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


_CONFIDENTIAL_AUTH_METHODS = frozenset({"client_secret_post", "client_secret_basic"})


def _invalid_client(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": 'Basic realm="oauth"'},
    )


def _client_credentials(request: Request, form: Any) -> tuple[str, str]:
    """Extract (client_id, client_secret) from HTTP Basic auth or the form body.

    RFC 6749 §2.3.1: Basic credentials are form-urlencoded before base64.
    Empty strings mean "not supplied".
    """
    header = request.headers.get("authorization", "")
    if header[:6].lower() == "basic ":
        try:
            decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
        except Exception as exc:
            raise _invalid_client("Malformed Basic authorization header") from exc
        basic_id, sep, basic_secret = decoded.partition(":")
        if not sep:
            raise _invalid_client("Malformed Basic authorization header")
        return unquote_plus(basic_id), unquote_plus(basic_secret)
    return str(form.get("client_id", "") or ""), str(form.get("client_secret", "") or "")


def _authenticate_client(request: Request, form: Any, bound_client_id: str) -> None:
    """Authenticate the client redeeming an authorization code or refresh token.

    ``bound_client_id`` is the client the code or token was issued to
    (OAuth 2.1 §4.1.3, §4.3.1).

    - That client must still be registered.
    - Confidential clients (client_secret_post / client_secret_basic) must
      present their client_id and client_secret.
    - Public clients (token_endpoint_auth_method="none") cannot authenticate;
      the grant is protected by PKCE or refresh-token rotation. If they send a
      client_id it must match the bound client.
    """
    presented_id, presented_secret = _client_credentials(request, form)
    client = registered_clients.get(bound_client_id)
    if not client:
        raise _invalid_client("Unknown client")
    if presented_id and not secrets.compare_digest(presented_id, bound_client_id):
        raise HTTPException(status_code=400, detail="Grant was not issued to this client")

    method = client.get("token_endpoint_auth_method", "client_secret_post")
    if method not in _CONFIDENTIAL_AUTH_METHODS:
        if not presented_id:
            logger.info(
                "MCP OAuth: token request for public client %s without client_id",
                bound_client_id,
            )
        return

    expected_hash = str(client.get("client_secret") or "")
    if not presented_id or not presented_secret or not expected_hash:
        raise _invalid_client("Client authentication required")
    if not secrets.compare_digest(hash_credential(presented_secret), expected_hash):
        raise _invalid_client("Client authentication failed")


def _authenticate_and_consume(
    request: Request, form: Any, store: dict[str, Entry], key: str, not_found: str
) -> Entry:
    """Authenticate the client bound to ``store[key]``, then consume the entry.

    Authenticating before the pop means a failed attempt does not burn a valid
    authorization code or refresh token.
    """
    pending = cleanup_and_get(store, key)
    if not pending:
        raise HTTPException(status_code=400, detail=not_found)
    _authenticate_client(request, form, str(pending.get("client_id", "")))
    entry = cleanup_and_pop(store, key)
    if not entry:
        raise HTTPException(status_code=400, detail=not_found)
    return entry


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_valid_redirect_uri(uri: object) -> bool:
    """https:// with a host, or http:// to a loopback host. No fragments.

    Blocks javascript:/data:/vbscript:/file: and every other scheme, so the
    web-app relay can never be made to navigate to script (SEC-004), and
    blocks non-loopback http:// so a token can't be handed to a plaintext
    endpoint (SEC-003).
    """
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or any(c in uri for c in "\r\n\t "):
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    return parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK_HOSTS


def _clean_client_name(name: object) -> str:
    """A client-supplied name as one bounded line of printable text.

    The name reaches the logs and the consent screen, so line breaks, control
    characters and bidi overrides become spaces. A non-string counts as unnamed.
    """
    if not isinstance(name, str):
        return ""
    printable = "".join(c if c.isprintable() else " " for c in name)
    return " ".join(printable.split())[:MAX_CLIENT_NAME_LENGTH]


def _pkce_s256(verifier: str) -> str:
    """Compute ``BASE64URL(SHA256(verifier))`` with no padding (RFC 7636 §4.6)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _login_root(token: str) -> str:
    """The first refresh token of the login ``token`` belongs to.

    Later tokens are ``<first token>.<random>``. A token issued by the version
    before this format, ``<count>.<digest>``, counts as a first token. The
    pattern must match ``upsert_oauth_refresh_token`` in migration 015.
    """
    match = re.match(r"(?:[0-9]{1,4}\.)?[^.]+", token)
    return match[0] if match else token


def _legacy_successor(token: str) -> str:
    """The token the previous version replaced ``token`` with (#185).

    Only needed to trace tokens it rotated. Delete, with its caller's loop, once
    this version has been deployed for ``REFRESH_TOKEN_TTL_SECONDS``.
    """
    match = re.match(r"([0-9]{1,4})\.", token)
    count = int(match[1]) if match else 0
    digest = hmac.digest(
        settings.secret_key.encode(), b"refresh-token-successor:" + token.encode(), "sha256"
    )
    return f"{count + 1}.{base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')}"


def _live_key_of_login(token: str) -> str | None:
    """Key of the live refresh token of the login that ``token`` belongs to."""
    live = {entry.get("family_id"): key for key, entry in refresh_tokens.items()}
    family_id = hash_credential(_login_root(token))
    for _ in range(LEGACY_CHAIN_LENGTH):
        if family_id in live:
            return live[family_id]
        token = _legacy_successor(token)
        family_id = hash_credential(token)
    return live.get(family_id)


def _revoke_if_reused(request: Request, form: Any, token: str) -> None:
    """Revoke the live refresh token of the login ``token`` belongs to, if any.

    ``token`` is not live, so it was already rotated and may be stolen, and which
    holder is the thief is unknown (OAuth 2.1 §4.3.1, RFC 9700 §4.14.2). The
    client authenticates first, as for any other use of the grant.
    """
    key = _live_key_of_login(token)
    entry = cleanup_and_get(refresh_tokens, key) if key else None
    if not key or not entry:
        return
    _authenticate_client(request, form, str(entry.get("client_id", "")))
    cleanup_and_pop(refresh_tokens, key)
    logger.warning(
        "MCP OAuth: rotated refresh token reused for client %s, user %s; grant revoked",
        entry["client_id"],
        entry["user_id"],
    )
    try:
        revoke_refresh_token_family(entry["family_id"])
    except StoreUnavailableError:
        logger.error(
            "MCP OAuth: revoked refresh token %s for client %s is still persisted; "
            "it returns on restart",
            key[:8],
            entry["client_id"],
        )


def _issue_token_response(
    user_id: str, email: str | None, client_id: str, scope: str, refresh_token: str
) -> JSONResponse:
    """RFC 6749 token response with a fresh access_token + rotated refresh_token."""
    if not settings.secret_key:
        raise HTTPException(status_code=501, detail="SECRET_KEY not configured")

    now = datetime.now(UTC)
    access_token = _create_jwt(user_id, email)
    entry = {
        "user_id": user_id,
        "email": email,
        "client_id": client_id,
        "scope": scope,
        "expires_at": now + timedelta(seconds=REFRESH_TOKEN_TTL_SECONDS),
        "access_token_issued_at": now,
        "family_id": hash_credential(_login_root(refresh_token)),
    }
    cleanup_and_store(refresh_tokens, hash_credential(refresh_token), entry)
    save_refresh_token(refresh_token, entry)
    return JSONResponse(
        {
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": JWT_EXPIRY_SECONDS,
            "refresh_token": refresh_token,
            "scope": scope,
        }
    )


async def _verify_supabase_token(access_token: str) -> dict[str, Any] | None:
    """Verify a Supabase access token via /auth/v1/user.

    Returns the user payload dict on success, or ``None`` if the network call
    fails or Supabase rejects the token. Extracted from the route handler so
    tests can stub it without monkey-patching ``httpx`` globally.

    Uses the Supabase REST API rather than local JWT decode so verification
    works regardless of the project's signing algorithm (HS256 vs RS256).
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.get(
                f"{settings.supabase_url.rstrip('/')}/auth/v1/user",
                headers={
                    "apikey": settings.supabase_anon_key,
                    "Authorization": f"Bearer {access_token}",
                },
            )
        if resp.status_code != 200:
            logger.warning("MCP OAuth: Supabase /auth/v1/user returned %s", resp.status_code)
            return None
        payload = resp.json()
    except httpx.HTTPError as exc:
        logger.warning("MCP OAuth: Supabase user lookup failed: %s", exc)
        return None
    except ValueError as exc:
        logger.warning("MCP OAuth: Supabase /auth/v1/user returned non-JSON body: %s", exc)
        return None
    if not isinstance(payload, dict):
        logger.warning(
            "MCP OAuth: Supabase /auth/v1/user returned non-dict payload (type=%s)",
            type(payload).__name__,
        )
        return None
    return payload


def register_routes(mcp_obj: FastMCP) -> None:
    """Register all OAuth + discovery routes on the given FastMCP instance.

    Called from ``main.py`` after ``mcp = FastMCP(...)`` is constructed. Using
    a function (rather than module-level decorators) avoids the ``main → oauth
    → main`` circular import that would otherwise occur.
    """

    # -----------------------------------------------------------------------
    # RFC 9728: Protected Resource Metadata
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])  # type: ignore[untyped-decorator]
    async def protected_resource_metadata(_request: Request) -> Response:
        base = _base_url()
        return JSONResponse(
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "scopes_supported": ["mcp"],
                "bearer_methods_supported": ["header"],
            }
        )

    # -----------------------------------------------------------------------
    # RFC 8414: Authorization Server Metadata
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])  # type: ignore[untyped-decorator]
    async def authorization_server_metadata(_request: Request) -> Response:
        base = _base_url()
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "scopes_supported": ["mcp"],
            }
        )

    # -----------------------------------------------------------------------
    # RFC 7591: Dynamic Client Registration
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/register", methods=["POST"])  # type: ignore[untyped-decorator]
    async def oauth_register(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        redirect_uris = body.get("redirect_uris")
        if (
            not isinstance(redirect_uris, list)
            or not redirect_uris
            or len(redirect_uris) > 10
            or not all(_is_valid_redirect_uri(u) for u in redirect_uris)
        ):
            return JSONResponse(
                {
                    "error": "invalid_redirect_uri",
                    "error_description": (
                        "redirect_uris must be a non-empty list of https:// or "
                        "loopback http:// URIs"
                    ),
                },
                status_code=400,
            )

        client_id = uuid.uuid4().hex
        client_secret = secrets.token_urlsafe(32)
        client = {
            "client_id": client_id,
            "client_secret": hash_credential(client_secret),
            "redirect_uris": redirect_uris,
            "client_name": _clean_client_name(body.get("client_name")),
            "grant_types": body.get("grant_types", ["authorization_code"]),
            "response_types": body.get("response_types", ["code"]),
            "token_endpoint_auth_method": body.get(
                "token_endpoint_auth_method", "client_secret_post"
            ),
            "scope": body.get("scope", "mcp"),
        }
        cleanup_and_store(registered_clients, client_id, client)
        save_registered_client(client_id, client)
        logger.info(
            "MCP OAuth: registered client %s (%s)",
            client_id,
            client["client_name"],
        )
        return JSONResponse(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uris": client["redirect_uris"],
                "client_name": client["client_name"],
                "grant_types": client["grant_types"],
                "response_types": client["response_types"],
                "token_endpoint_auth_method": client["token_endpoint_auth_method"],
                "scope": client["scope"],
            },
            status_code=201,
        )

    # -----------------------------------------------------------------------
    # Authorization endpoint — redirects to web-app OAuth relay
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/authorize", methods=["GET"])  # type: ignore[untyped-decorator]
    async def oauth_authorize(request: Request) -> Response:
        if not settings.secret_key:
            raise HTTPException(status_code=501, detail="SECRET_KEY not configured")

        qp = request.query_params
        client_id = qp.get("client_id", "")
        redirect_uri = qp.get("redirect_uri", "")
        client_state = qp.get("state", "")
        code_challenge = qp.get("code_challenge", "")
        code_challenge_method = qp.get("code_challenge_method", "S256")
        scope = qp.get("scope", "mcp")
        response_type = qp.get("response_type", "code")

        if response_type != "code":
            raise HTTPException(status_code=400, detail="Only response_type=code is supported")
        if code_challenge_method != "S256":
            raise HTTPException(
                status_code=400,
                detail="Only code_challenge_method=S256 is supported",
            )
        if not redirect_uri:
            raise HTTPException(status_code=400, detail="redirect_uri is required")
        if not code_challenge:
            raise HTTPException(
                status_code=400, detail="code_challenge is required (PKCE required)"
            )
        registered = registered_clients.get(client_id)
        if not registered:
            raise HTTPException(
                status_code=400,
                detail="Unknown client_id — register first via POST /oauth/register",
            )
        if redirect_uri not in registered.get(
            "redirect_uris", []
        ) or not _is_valid_redirect_uri(redirect_uri):
            raise HTTPException(
                status_code=400, detail="redirect_uri not registered for this client"
            )

        flow_key = secrets.token_urlsafe(32)
        cleanup_and_store(
            oauth_sessions,
            flow_key,
            {
                "client_state": client_state,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "client_id": client_id,
                "scope": scope,
                "expires_at": datetime.now(UTC) + timedelta(seconds=SESSION_TTL_SECONDS),
            },
        )
        logger.info("MCP OAuth: authorize → web-app relay for client %s", client_id)
        return RedirectResponse(
            url=f"{WEB_APP_ORIGIN}/mcp-auth?flow={flow_key}",
            status_code=302,
        )

    # -----------------------------------------------------------------------
    # Flow info — lets the web-app relay show a consent screen before
    # completing the flow (SEC-003). Must not consume the session: the
    # subsequent code-from-session call still needs it.
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/flow-info", methods=["POST", "OPTIONS"])  # type: ignore[untyped-decorator]
    async def oauth_flow_info(request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(headers=_CORS_HEADERS)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        session = cleanup_and_get(oauth_sessions, str(body.get("flow_id", "")))
        if not session:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "Invalid or expired flow_id"},
                status_code=400,
                headers=_CORS_HEADERS,
            )
        client = registered_clients.get(session["client_id"]) or {}
        return JSONResponse(
            {
                "client_name": client.get("client_name") or "Unnamed client",
                "redirect_host": urlsplit(session["redirect_uri"]).netloc,
            },
            headers=_CORS_HEADERS,
        )

    # -----------------------------------------------------------------------
    # Code-from-session — called by the web-app relay after Supabase OAuth
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/code-from-session", methods=["POST", "OPTIONS"])  # type: ignore[untyped-decorator]
    async def oauth_code_from_session(request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(headers=_CORS_HEADERS)

        try:
            body = await request.json()
        except Exception:
            return _cors_error("invalid_request", "JSON body required")

        flow_id = str(body.get("flow_id", ""))
        access_token = str(body.get("access_token", ""))

        if not flow_id or not access_token:
            return _cors_error("invalid_request", "flow_id and access_token required")

        session = cleanup_and_pop(oauth_sessions, flow_id)
        if not session:
            return _cors_error("invalid_request", "Invalid or expired flow_id")

        user_data = await _verify_supabase_token(access_token)
        if user_data is None:
            return _cors_error("server_error", "Token verification failed")
        user_id = user_data.get("id")
        email = user_data.get("email")
        if not user_id:
            return _cors_error("server_error", "No user ID in token")

        kindred_auth_code = secrets.token_urlsafe(32)
        cleanup_and_store(
            auth_codes,
            kindred_auth_code,
            {
                "user_id": str(user_id),
                "email": email,
                "code_challenge": session["code_challenge"],
                "code_challenge_method": session["code_challenge_method"],
                "redirect_uri": session["redirect_uri"],
                "scope": session.get("scope", "mcp"),
                "client_id": session["client_id"],
                "expires_at": datetime.now(UTC) + timedelta(seconds=AUTH_CODE_TTL_SECONDS),
            },
        )

        target = session["redirect_uri"]
        if not _is_valid_redirect_uri(target):
            # Belt-and-braces: a client already persisted with a bad
            # redirect_uri before this validation existed must not reach the
            # browser-side navigation sink in McpAuth.tsx (SEC-004).
            return JSONResponse(
                {"error": "invalid_request", "error_description": "redirect_uri is not valid"},
                status_code=400,
                headers=_CORS_HEADERS,
            )
        params = {"code": kindred_auth_code, "state": session["client_state"]}
        sep = "&" if urlsplit(target).query else "?"
        redirect_url = f"{target}{sep}{urlencode(params)}"
        logger.info(
            "MCP OAuth: code-from-session complete for client %s → %s",
            session["client_id"],
            session["redirect_uri"],
        )
        return JSONResponse({"redirect_url": redirect_url}, headers=_CORS_HEADERS)

    # -----------------------------------------------------------------------
    # Token endpoint
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/token", methods=["POST"])  # type: ignore[untyped-decorator]
    async def oauth_token(request: Request) -> Response:
        if not settings.secret_key:
            raise HTTPException(status_code=501, detail="SECRET_KEY not configured")

        form = await request.form()
        grant_type = str(form.get("grant_type", ""))

        if grant_type == "refresh_token":
            refresh_token = str(form.get("refresh_token", ""))
            if not refresh_token:
                raise HTTPException(status_code=400, detail="refresh_token is required")
            key = hash_credential(refresh_token)
            if not cleanup_and_get(refresh_tokens, key):
                _revoke_if_reused(request, form, refresh_token)
            session = _authenticate_and_consume(
                request,
                form,
                refresh_tokens,
                key,
                "Invalid or expired refresh_token",
            )
            try:
                persisted = delete_refresh_token(refresh_token)
            except StoreUnavailableError as exc:
                cleanup_and_store(refresh_tokens, key, session)
                raise HTTPException(
                    status_code=503, detail="Token store unavailable, try again"
                ) from exc
            if not persisted:
                raise HTTPException(status_code=400, detail="Invalid or expired refresh_token")
            return _issue_token_response(
                session["user_id"],
                session.get("email"),
                session["client_id"],
                session.get("scope", "mcp"),
                f"{_login_root(refresh_token)}.{secrets.token_urlsafe(32)}",
            )

        if grant_type != "authorization_code":
            raise HTTPException(status_code=400, detail="Unsupported grant_type")

        code = str(form.get("code", ""))
        redirect_uri = str(form.get("redirect_uri", ""))
        code_verifier = str(form.get("code_verifier", ""))

        session = _authenticate_and_consume(
            request, form, auth_codes, code, "Invalid or expired authorization code"
        )
        if redirect_uri != session["redirect_uri"]:
            raise HTTPException(status_code=400, detail="redirect_uri mismatch")

        if session.get("code_challenge_method") == "S256":
            if not code_verifier:
                raise HTTPException(status_code=400, detail="code_verifier is required")
            if _pkce_s256(code_verifier) != session["code_challenge"]:
                raise HTTPException(status_code=400, detail="PKCE verification failed")

        client_id = session["client_id"]
        response = _issue_token_response(
            session["user_id"],
            session.get("email"),
            client_id,
            session.get("scope", "mcp"),
            secrets.token_urlsafe(32),
        )
        # The table may have pruned this client while it had no refresh token.
        # Saved after the token, whose row keeps this save from pruning it again.
        save_registered_client(client_id, registered_clients[client_id])
        return response
