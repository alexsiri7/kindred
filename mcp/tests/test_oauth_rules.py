"""Pure unit tests for ``mcp/oauth_rules.py`` (no ASGI client, patches or DB)."""

from __future__ import annotations

import ast
import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest

import oauth_rules
from oauth_rules import (
    MAX_CLIENT_NAME_LENGTH,
    OAuthRuleError,
    RefusalReason,
    build_client_registration,
    check_client_credentials,
    clean_client_name,
    is_valid_redirect_uri,
    legacy_successor,
    login_root,
    parse_client_credentials,
    pkce_s256,
    validate_authorization_request,
    validate_code_redemption,
)

# RFC 7636 Appendix B test vector.
RFC_7636_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC_7636_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

CLIENT_SECRET = "super-secret-value"
CLIENT_SECRET_HASH = hashlib.sha256(CLIENT_SECRET.encode("utf-8")).hexdigest()


def _client(
    *,
    client_id: str = "client-1",
    method: str | None = "client_secret_post",
    secret_hash: str | None = CLIENT_SECRET_HASH,
    redirect_uris: Any = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "client_id": client_id,
        "redirect_uris": ["https://app.example/cb"] if redirect_uris is None else redirect_uris,
    }
    if method is not None:
        record["token_endpoint_auth_method"] = method
    if secret_hash is not None:
        record["client_secret"] = secret_hash
    return record


# ---------------------------------------------------------------------------
# Module boundary
# ---------------------------------------------------------------------------


def test_oauth_rules_imports_no_framework_config_or_stores() -> None:
    tree = ast.parse(Path(oauth_rules.__file__).read_text(encoding="utf-8"))
    forbidden_roots = {"starlette", "httpx", "settings", "services"}
    forbidden_state_names = {
        "oauth_sessions",
        "auth_codes",
        "registered_clients",
        "refresh_tokens",
        "cleanup_and_get",
        "cleanup_and_pop",
        "cleanup_and_store",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            assert root not in forbidden_roots
            if node.module == "oauth_state":
                imported = {alias.name for alias in node.names}
                assert imported.isdisjoint(forbidden_state_names)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        "https://app.example/cb",
        "https://app.example:8443/cb?x=1",
        "http://localhost/cb",
        "http://localhost:33418/cb",
        "http://127.0.0.1:8080/cb",
        "http://[::1]:8080/cb",
    ],
)
def test_is_valid_redirect_uri_accepts_https_and_loopback_http(uri: str) -> None:
    assert is_valid_redirect_uri(uri) is True


@pytest.mark.parametrize(
    "uri",
    [
        "",
        None,
        123,
        "http://evil.example/cb",
        "https://",
        "javascript:alert(1)//",
        "data:text/html,hello",
        "file:///etc/passwd",
        "https://app.example/cb#frag",
        "https://app.example/cb\r\nX-Injected: 1",
        "https://app.example/with space",
        "https://app.example/" + "a" * 2048,
    ],
)
def test_is_valid_redirect_uri_rejects_unsafe_values(uri: object) -> None:
    assert is_valid_redirect_uri(uri) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Café Client 2.0", "Café Client 2.0"),
        ("evil\r\nINFO forged\x1b[2K\u2028line", "evil INFO forged [2K line"),
        ("  spaced   out  ", "spaced out"),
        ("A" * 250, "A" * MAX_CLIENT_NAME_LENGTH),
        (None, ""),
        (["list"], ""),
    ],
)
def test_clean_client_name(raw: object, expected: str) -> None:
    assert clean_client_name(raw) == expected


def test_pkce_s256_matches_rfc_7636_vector() -> None:
    assert pkce_s256(RFC_7636_VERIFIER) == RFC_7636_CHALLENGE


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("first-token", "first-token"),
        ("first-token~second", "first-token"),
        ("first-token~second~third", "first-token"),
    ],
)
def test_login_root(token: str, expected: str) -> None:
    assert login_root(token) == expected


def test_legacy_successor_uses_given_secret_key() -> None:
    secret = "test-secret-do-not-use-in-prod-needs-32-bytes-minimum"
    step_1 = legacy_successor("refresh-token-value", secret)
    step_2 = legacy_successor(step_1, secret)
    assert step_1 == "1.62Ab85D3KjBn_HFReVWXN4raNEHgnVHrVinIWVer6Rs"
    assert step_2 == "2.myvxX4mh4jGdgwtfgV-M8S-Qj04muF8gcddPr1kfB7w"
    assert legacy_successor("refresh-token-value", secret + "-other") != step_1


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_build_client_registration_applies_defaults_and_hashes_secret() -> None:
    reg = build_client_registration({"redirect_uris": ["https://app.example/cb"]})

    assert len(reg.client_id) == 32
    assert len(reg.client_secret) >= 32
    expected_hash = hashlib.sha256(reg.client_secret.encode("utf-8")).hexdigest()
    assert reg.record == {
        "client_id": reg.client_id,
        "client_secret": expected_hash,
        "redirect_uris": ["https://app.example/cb"],
        "client_name": "",
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
        "scope": "mcp",
    }
    response = reg.response_body()
    assert response["client_secret"] == reg.client_secret
    assert response["client_id"] == reg.client_id
    assert response["grant_types"] == ["authorization_code"]
    assert response["response_types"] == ["code"]
    assert response["token_endpoint_auth_method"] == "client_secret_post"
    assert response["scope"] == "mcp"


def test_build_client_registration_preserves_explicit_fields_and_cleans_name() -> None:
    reg = build_client_registration(
        {
            "redirect_uris": ["http://127.0.0.1:4000/cb"],
            "client_name": "My\nClient",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "mcp offline",
        }
    )

    assert reg.record["client_name"] == "My Client"
    assert reg.record["grant_types"] == ["authorization_code", "refresh_token"]
    assert reg.record["token_endpoint_auth_method"] == "none"
    assert reg.record["scope"] == "mcp offline"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"redirect_uris": []},
        {"redirect_uris": "https://app.example/cb"},
        {"redirect_uris": [f"https://app.example/cb/{i}" for i in range(11)]},
        {"redirect_uris": ["https://app.example/cb", "http://evil.example/cb"]},
    ],
)
def test_build_client_registration_rejects_invalid_redirect_uris(body: dict[str, Any]) -> None:
    with pytest.raises(OAuthRuleError) as exc_info:
        build_client_registration(body)
    assert exc_info.value.reason is RefusalReason.INVALID_REDIRECT_URI


# ---------------------------------------------------------------------------
# Authorization request validation
# ---------------------------------------------------------------------------


def test_validate_authorization_request_accepts_valid_request() -> None:
    validate_authorization_request(
        response_type="code",
        code_challenge_method="S256",
        redirect_uri="https://app.example/cb",
        code_challenge=RFC_7636_CHALLENGE,
        client=_client(),
    )


@pytest.mark.parametrize(
    ("kwargs", "expected_reason"),
    [
        (
            {
                "response_type": "token",
                "code_challenge_method": "plain",
                "redirect_uri": "",
                "code_challenge": "",
                "client": None,
            },
            RefusalReason.UNSUPPORTED_RESPONSE_TYPE,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "plain",
                "redirect_uri": "",
                "code_challenge": "",
                "client": None,
            },
            RefusalReason.UNSUPPORTED_CODE_CHALLENGE_METHOD,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "",
                "code_challenge": "",
                "client": None,
            },
            RefusalReason.MISSING_REDIRECT_URI,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "https://app.example/cb",
                "code_challenge": "",
                "client": None,
            },
            RefusalReason.MISSING_CODE_CHALLENGE,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "https://app.example/cb",
                "code_challenge": RFC_7636_CHALLENGE,
                "client": None,
            },
            RefusalReason.UNKNOWN_AUTHORIZE_CLIENT,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "https://other.example/cb",
                "code_challenge": RFC_7636_CHALLENGE,
                "client": _client(),
            },
            RefusalReason.UNREGISTERED_REDIRECT_URI,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "javascript:alert(1)//",
                "code_challenge": RFC_7636_CHALLENGE,
                "client": _client(redirect_uris=["javascript:alert(1)//"]),
            },
            RefusalReason.UNREGISTERED_REDIRECT_URI,
        ),
        (
            {
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": "http://localhost:3341",
                "code_challenge": RFC_7636_CHALLENGE,
                "client": _client(redirect_uris="http://localhost:33418/cb"),
            },
            RefusalReason.UNREGISTERED_REDIRECT_URI,
        ),
    ],
)
def test_validate_authorization_request_refusals_and_order(
    kwargs: dict[str, Any], expected_reason: RefusalReason
) -> None:
    with pytest.raises(OAuthRuleError) as exc_info:
        validate_authorization_request(**kwargs)
    assert exc_info.value.reason is expected_reason


# ---------------------------------------------------------------------------
# Client credentials parsing and authentication
# ---------------------------------------------------------------------------


def test_parse_client_credentials_from_basic_header_takes_precedence() -> None:
    encoded = base64.b64encode(b"my+client:sec%3Aret:tail").decode("ascii")
    cid, secret = parse_client_credentials(
        authorization_header=f"basic {encoded}",
        form_client_id="other-client",
        form_client_secret="other-secret",
    )
    assert (cid, secret) == ("my client", "sec:ret:tail")


def test_parse_client_credentials_falls_back_to_form_fields() -> None:
    assert parse_client_credentials("", "cid", "sec") == ("cid", "sec")
    assert parse_client_credentials("Bearer token", "cid", "sec") == ("cid", "sec")


@pytest.mark.parametrize(
    "header",
    [
        "Basic !!!not-base64!!!",
        f"Basic {base64.b64encode(b'no-colon').decode('ascii')}",
        f"Basic {base64.b64encode(b'\xff\xfe:secret').decode('ascii')}",
    ],
)
def test_parse_client_credentials_rejects_malformed_basic_header(header: str) -> None:
    with pytest.raises(OAuthRuleError) as exc_info:
        parse_client_credentials(header, "cid", "sec")
    assert exc_info.value.reason is RefusalReason.MALFORMED_BASIC_AUTH


def test_check_client_credentials_public_client() -> None:
    public = _client(method="none", secret_hash=None)
    check_client_credentials(
        public, bound_client_id="client-1", presented_id="client-1", presented_secret=""
    )
    check_client_credentials(
        public, bound_client_id="client-1", presented_id="", presented_secret=""
    )


@pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic", None])
def test_check_client_credentials_confidential_client_succeeds(method: str | None) -> None:
    check_client_credentials(
        _client(method=method),
        bound_client_id="client-1",
        presented_id="client-1",
        presented_secret=CLIENT_SECRET,
    )


@pytest.mark.parametrize(
    ("client", "presented_id", "presented_secret", "expected_reason"),
    [
        (None, "client-1", CLIENT_SECRET, RefusalReason.UNKNOWN_CLIENT),
        (_client(method="none"), "other-client", "", RefusalReason.CLIENT_MISMATCH),
        (_client(), "other-client", CLIENT_SECRET, RefusalReason.CLIENT_MISMATCH),
        (_client(), "", CLIENT_SECRET, RefusalReason.CLIENT_AUTH_REQUIRED),
        (_client(), "client-1", "", RefusalReason.CLIENT_AUTH_REQUIRED),
        (_client(secret_hash=""), "client-1", CLIENT_SECRET, RefusalReason.CLIENT_AUTH_REQUIRED),
        (_client(), "client-1", "wrong-secret", RefusalReason.CLIENT_AUTH_FAILED),
        (_client(), "client-1", CLIENT_SECRET_HASH, RefusalReason.CLIENT_AUTH_FAILED),
    ],
)
def test_check_client_credentials_refusals(
    client: dict[str, Any] | None,
    presented_id: str,
    presented_secret: str,
    expected_reason: RefusalReason,
) -> None:
    with pytest.raises(OAuthRuleError) as exc_info:
        check_client_credentials(
            client,
            bound_client_id="client-1",
            presented_id=presented_id,
            presented_secret=presented_secret,
        )
    assert exc_info.value.reason is expected_reason


# ---------------------------------------------------------------------------
# Authorization-code redemption (redirect_uri + PKCE)
# ---------------------------------------------------------------------------


def test_validate_code_redemption_accepts_matching_redirect_and_pkce() -> None:
    entry = {
        "redirect_uri": "https://app.example/cb",
        "code_challenge_method": "S256",
        "code_challenge": RFC_7636_CHALLENGE,
    }
    validate_code_redemption(
        entry,
        redirect_uri="https://app.example/cb",
        code_verifier=RFC_7636_VERIFIER,
    )


def test_validate_code_redemption_skips_pkce_when_method_absent() -> None:
    validate_code_redemption(
        {"redirect_uri": "https://app.example/cb"},
        redirect_uri="https://app.example/cb",
        code_verifier="",
    )


@pytest.mark.parametrize(
    ("redirect_uri", "code_verifier", "expected_reason"),
    [
        ("https://wrong.example/cb", "", RefusalReason.REDIRECT_URI_MISMATCH),
        ("https://app.example/cb", "", RefusalReason.MISSING_CODE_VERIFIER),
        ("https://app.example/cb", "wrong-verifier", RefusalReason.PKCE_VERIFICATION_FAILED),
    ],
)
def test_validate_code_redemption_refusals(
    redirect_uri: str, code_verifier: str, expected_reason: RefusalReason
) -> None:
    entry = {
        "redirect_uri": "https://app.example/cb",
        "code_challenge_method": "S256",
        "code_challenge": RFC_7636_CHALLENGE,
    }
    with pytest.raises(OAuthRuleError) as exc_info:
        validate_code_redemption(
            entry,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
    assert exc_info.value.reason is expected_reason
