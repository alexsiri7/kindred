"""Shared environment settings for both backends.

Both ``mcp/settings.py`` and ``web/backend/settings.py`` subclass
``CoreSettings`` to add backend-specific fields. Both subclasses (and the
``settings`` instance below) read the same ``.env`` independently, so a
single env-var name reaches all three.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class CoreSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    supabase_url: str = ""
    supabase_anon_key: str = ""
    # HS256 path. Asymmetric verification via JWKS is the planned upgrade;
    # when it lands, use an ES256 (P-256) Supabase signing key, not RS256: no
    # new RSA anywhere since the November 2026 rumour of a practical factoring
    # attack on RSA (HS256 is unaffected by it).
    supabase_jwt_secret: str = ""

    requesty_api_key: str = ""
    requesty_base_url: str = "https://router.requesty.ai/v1"

    sentry_dsn: str = ""

    # Connector token lifecycle. Tokens minted by POST /connect/token expire
    # this many days after creation; the lookup RPC returns NULL (→ 401) for
    # expired or revoked tokens.
    connector_token_ttl_days: int = 90


settings = CoreSettings()
