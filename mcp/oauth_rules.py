"""Pure OAuth 2.1 policy and validation rules for the Kindred MCP server.

This module intentionally has no framework, HTTP, configuration or storage
dependencies (no starlette, httpx, settings, services.oauth_store or
oauth_state stores). Callers in ``oauth.py`` handle transport, persistence,
logging and token minting, and map ``OAuthRuleError`` to HTTP responses.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import unquote_plus, urlsplit

from oauth_state import hash_credential

MAX_CLIENT_NAME_LENGTH = 100
MAX_REDIRECT_URIS = 10

_CONFIDENTIAL_AUTH_METHODS = frozenset({"client_secret_post", "client_secret_basic"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class RefusalReason(Enum):
    """Typed reasons why an OAuth policy check refuses a request or grant."""

    INVALID_REDIRECT_URI = "invalid_redirect_uri"
    UNSUPPORTED_RESPONSE_TYPE = "unsupported_response_type"
    UNSUPPORTED_CODE_CHALLENGE_METHOD = "unsupported_code_challenge_method"
    MISSING_REDIRECT_URI = "missing_redirect_uri"
    MISSING_CODE_CHALLENGE = "missing_code_challenge"
    UNKNOWN_AUTHORIZE_CLIENT = "unknown_authorize_client"
    UNREGISTERED_REDIRECT_URI = "unregistered_redirect_uri"
    MALFORMED_BASIC_AUTH = "malformed_basic_auth"
    UNKNOWN_CLIENT = "unknown_client"
    CLIENT_MISMATCH = "client_mismatch"
    CLIENT_AUTH_REQUIRED = "client_auth_required"
    CLIENT_AUTH_FAILED = "client_auth_failed"
    REDIRECT_URI_MISMATCH = "redirect_uri_mismatch"
    MISSING_CODE_VERIFIER = "missing_code_verifier"
    PKCE_VERIFICATION_FAILED = "pkce_verification_failed"


class OAuthRuleError(Exception):
    """Raised when an OAuth grant or registration rule refuses the input."""

    def __init__(self, reason: RefusalReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class ClientRegistration:
    """Validated dynamic client registration record and issued credentials."""

    client_id: str
    client_secret: str
    record: dict[str, Any]

    def response_body(self) -> dict[str, Any]:
        """RFC 7591 registration response carrying the plaintext client secret."""
        return {**self.record, "client_secret": self.client_secret}


def is_valid_redirect_uri(uri: object) -> bool:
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


def clean_client_name(name: object) -> str:
    """A client-supplied name as one bounded line of printable text.

    The name reaches the logs and the consent screen, so line breaks, control
    characters and bidi overrides become spaces. A non-string counts as unnamed.
    """
    if not isinstance(name, str):
        return ""
    printable = "".join(c if c.isprintable() else " " for c in name)
    return " ".join(printable.split())[:MAX_CLIENT_NAME_LENGTH]


def pkce_s256(verifier: str) -> str:
    """Compute ``BASE64URL(SHA256(verifier))`` with no padding (RFC 7636 §4.6)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def login_root(token: str) -> str:
    """The first refresh token of the login ``token`` belongs to.

    Later tokens are ``<first token>~<random>``; no first token contains a ``~``.
    ``upsert_oauth_refresh_token`` in migration 015 splits tokens the same way.
    """
    return token.split("~", 1)[0]


def legacy_successor(token: str, secret_key: str) -> str:
    """The token the previous version replaced ``token`` with (#185).

    Only needed to trace tokens it rotated. Delete, with its caller's loop, once
    this version has been deployed for ``REFRESH_TOKEN_TTL_SECONDS``.
    """
    match = re.match(r"([0-9]{1,4})\.", token)
    count = int(match[1]) if match else 0
    digest = hmac.digest(
        secret_key.encode(), b"refresh-token-successor:" + token.encode(), "sha256"
    )
    return f"{count + 1}.{base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')}"


def build_client_registration(body: Mapping[str, Any]) -> ClientRegistration:
    """Validate an RFC 7591 registration body and build the stored client record."""
    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > MAX_REDIRECT_URIS
        or not all(is_valid_redirect_uri(u) for u in redirect_uris)
    ):
        raise OAuthRuleError(RefusalReason.INVALID_REDIRECT_URI)

    client_id = uuid.uuid4().hex
    client_secret = secrets.token_urlsafe(32)
    record: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": hash_credential(client_secret),
        "redirect_uris": list(redirect_uris),
        "client_name": clean_client_name(body.get("client_name")),
        "grant_types": body.get("grant_types", ["authorization_code"]),
        "response_types": body.get("response_types", ["code"]),
        "token_endpoint_auth_method": body.get(
            "token_endpoint_auth_method", "client_secret_post"
        ),
        "scope": body.get("scope", "mcp"),
    }
    return ClientRegistration(
        client_id=client_id,
        client_secret=client_secret,
        record=record,
    )


def validate_authorization_request(
    *,
    response_type: str,
    code_challenge_method: str,
    redirect_uri: str,
    code_challenge: str,
    client: Mapping[str, Any] | None,
) -> None:
    """Validate an authorization request against a registered client."""
    if response_type != "code":
        raise OAuthRuleError(RefusalReason.UNSUPPORTED_RESPONSE_TYPE)
    if code_challenge_method != "S256":
        raise OAuthRuleError(RefusalReason.UNSUPPORTED_CODE_CHALLENGE_METHOD)
    if not redirect_uri:
        raise OAuthRuleError(RefusalReason.MISSING_REDIRECT_URI)
    if not code_challenge:
        raise OAuthRuleError(RefusalReason.MISSING_CODE_CHALLENGE)
    if not client:
        raise OAuthRuleError(RefusalReason.UNKNOWN_AUTHORIZE_CLIENT)
    registered_uris = client.get("redirect_uris")
    if (
        not isinstance(registered_uris, list)
        or redirect_uri not in registered_uris
        or not is_valid_redirect_uri(redirect_uri)
    ):
        raise OAuthRuleError(RefusalReason.UNREGISTERED_REDIRECT_URI)


def parse_client_credentials(
    authorization_header: str = "",
    form_client_id: str = "",
    form_client_secret: str = "",
) -> tuple[str, str]:
    """Extract ``(client_id, client_secret)`` from HTTP Basic auth or form fields.

    RFC 6749 §2.3.1: Basic credentials are form-urlencoded before base64.
    Empty strings mean "not supplied".
    """
    if authorization_header[:6].lower() == "basic ":
        try:
            decoded = base64.b64decode(
                authorization_header[6:].strip(), validate=True
            ).decode("utf-8")
        except Exception as exc:
            raise OAuthRuleError(RefusalReason.MALFORMED_BASIC_AUTH) from exc
        basic_id, sep, basic_secret = decoded.partition(":")
        if not sep:
            raise OAuthRuleError(RefusalReason.MALFORMED_BASIC_AUTH)
        return unquote_plus(basic_id), unquote_plus(basic_secret)
    return form_client_id, form_client_secret


def check_client_credentials(
    client: Mapping[str, Any] | None,
    *,
    bound_client_id: str,
    presented_id: str,
    presented_secret: str,
) -> None:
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
    if not client:
        raise OAuthRuleError(RefusalReason.UNKNOWN_CLIENT)
    if presented_id and not secrets.compare_digest(presented_id, bound_client_id):
        raise OAuthRuleError(RefusalReason.CLIENT_MISMATCH)

    method = client.get("token_endpoint_auth_method", "client_secret_post")
    if method not in _CONFIDENTIAL_AUTH_METHODS:
        return

    expected_hash = str(client.get("client_secret") or "")
    if not presented_id or not presented_secret or not expected_hash:
        raise OAuthRuleError(RefusalReason.CLIENT_AUTH_REQUIRED)
    if not secrets.compare_digest(hash_credential(presented_secret), expected_hash):
        raise OAuthRuleError(RefusalReason.CLIENT_AUTH_FAILED)


def validate_code_redemption(
    entry: Mapping[str, Any],
    *,
    redirect_uri: str,
    code_verifier: str,
) -> None:
    """Validate ``redirect_uri`` and PKCE ``code_verifier`` for an auth code."""
    if redirect_uri != entry["redirect_uri"]:
        raise OAuthRuleError(RefusalReason.REDIRECT_URI_MISMATCH)

    if entry.get("code_challenge_method") == "S256":
        if not code_verifier:
            raise OAuthRuleError(RefusalReason.MISSING_CODE_VERIFIER)
        if pkce_s256(code_verifier) != entry["code_challenge"]:
            raise OAuthRuleError(RefusalReason.PKCE_VERIFICATION_FAILED)
