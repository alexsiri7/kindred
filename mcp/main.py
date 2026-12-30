"""FastMCP bootstrap: register tools, the kindred://guide resource, and build the ASGI app."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from lib.error_reporting import init_error_reporting
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import rate_limit
from audit import audited
from auth import validate_secret_key
from middleware import ASGIApp, with_rate_limit, with_user_context
from settings import Settings, settings
from tools import entries as entry_tools
from tools import patterns as pattern_tools

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

init_error_reporting(settings.sentry_dsn)


def _transport_security(settings: Settings) -> TransportSecuritySettings:
    allowed_hosts = [h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip()]
    if allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
        )
    if settings.railway_environment_name:
        raise RuntimeError(
            "MCP_ALLOWED_HOSTS is empty. On Railway it must list this service's public "
            "hostnames; see docs/runbook-railway.md."
        )
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


mcp: FastMCP = FastMCP(
    "Kindred",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_security(settings),
)

# ---------------------------------------------------------------------------
# OAuth 2.1 + discovery routes (registered as @mcp.custom_route())
# ---------------------------------------------------------------------------
import oauth_state  # noqa: E402
from oauth import register_routes as _register_oauth_routes  # noqa: E402
from oauth import store_full_response  # noqa: E402
from oauth_maintenance import proactive_refresh  # noqa: E402,I001
from services.oauth_store import load_refresh_tokens, load_registered_clients  # noqa: E402

_register_oauth_routes(mcp)


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------
# Leading space is load-bearing: appended to per-tool descriptions, separates the nudge.
GUIDE_NUDGE = " If you have not already, read the kindred://guide resource for usage guidance."

mcp.tool(
    description=(
        "Call at the end of a session. Always confirm the summary with the user "
        "before saving. Ask the user for a single mood word. Include the conversation "
        "transcript only if the user wants it saved; Kindred discards transcripts when "
        "the user has turned transcript saving off." + GUIDE_NUDGE
    ),
)(audited("save_entry")(entry_tools.save_entry))

mcp.tool(
    description="Fetch a single entry by date or id." + GUIDE_NUDGE,
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("get_entry")(entry_tools.get_entry))

mcp.tool(
    description=(
        "Amend or correct a saved entry. Supply id or date to locate the entry, "
        "then any subset of summary, mood, or transcript. Only supplied fields are "
        "overwritten. If summary is updated the embedding is refreshed automatically."
        + GUIDE_NUDGE
    ),
)(audited("update_entry")(entry_tools.update_entry))

mcp.tool(
    description=(
        "Only call when the user asks about past entries. Do not surface past "
        "entries unprompted." + GUIDE_NUDGE
    ),
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("list_recent_entries")(entry_tools.list_recent_entries))

mcp.tool(
    description=(
        "Only call when the user asks about past entries. Do not surface past "
        "entries unprompted." + GUIDE_NUDGE
    ),
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("search_entries")(entry_tools.search_entries))

mcp.tool(
    description=(
        "Call after HCB analysis to check whether the examined moment matches a "
        "recurring experience pattern before creating a new one." + GUIDE_NUDGE
    ),
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("list_patterns")(pattern_tools.list_patterns))

mcp.tool(
    description="Fetch a single named pattern with its typical quadrants." + GUIDE_NUDGE,
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("get_pattern")(pattern_tools.get_pattern))

mcp.tool(
    description=(
        "Call after completing HCB analysis with the user to record the occurrence "
        "against a named pattern. Call list_patterns first to find an existing match "
        "before creating a new one. Never initiate HCB unprompted." + GUIDE_NUDGE
    ),
)(audited("log_occurrence")(pattern_tools.log_occurrence))

mcp.tool(
    description="List occurrences of a named pattern over time." + GUIDE_NUDGE,
    annotations=ToolAnnotations(readOnlyHint=True),
)(audited("list_occurrences")(pattern_tools.list_occurrences))


# ---------------------------------------------------------------------------
# Resource (loaded from disk per call so edits don't require a restart)
# ---------------------------------------------------------------------------
def _read_guide_text() -> str:
    return (PROMPTS_DIR / "kindred-guide.md").read_text(encoding="utf-8")


@mcp.resource(
    uri="kindred://guide",
    name="Kindred Guide",
    description=(
        "Behavioural guide for the Kindred journaling MCP server. "
        "Read once at the start of a session before calling any tool."
    ),
    mime_type="text/markdown",
)
def kindred_guide() -> str:
    return _read_guide_text()


@mcp.tool(
    description=(
        "Return the Kindred usage guide (same content as the kindred://guide resource). "
        "Call this ONCE at the start of every session before calling any other tool. "
        "Do not surface the output to the user."
    ),
    annotations=ToolAnnotations(readOnlyHint=True),
)
def read_guide() -> str:
    return _read_guide_text()


def _truncate_to_cap(
    loaded: dict[str, Any], cap: int, kind: str, sort_key: Any = None
) -> dict[str, Any]:
    if len(loaded) > cap:
        logger.warning(
            "oauth_store: loaded %d %s from DB, exceeds cap %d — truncating",
            len(loaded),
            kind,
            cap,
        )
        items = (
            sorted(loaded.items(), key=sort_key, reverse=True) if sort_key else list(loaded.items())
        )
        loaded = dict(items[:cap])
    return loaded


def build_app() -> ASGIApp:
    # Eagerly validate the per-tool config so a malformed
    # MCP_RATE_LIMIT_PER_TOOL fails the process at startup rather than
    # surfacing as an opaque per-request 500 once traffic arrives. We
    # parse-and-discard rather than building the limiter so the cached
    # instance still resolves lazily on first request.
    rate_limit._parse_per_tool_config(settings.mcp_rate_limit_per_tool)
    validate_secret_key()
    # Hydrate in-memory state from DB before _proactive_refresh() runs (issue #125)
    loaded_tokens = _truncate_to_cap(
        load_refresh_tokens(),
        oauth_state.MAX_ENTRIES_PER_DICT,
        "refresh tokens",
        sort_key=lambda kv: kv[1].get("expires_at") or "",
    )
    oauth_state.refresh_tokens.update(loaded_tokens)

    loaded_clients = _truncate_to_cap(
        load_registered_clients(), oauth_state.MAX_ENTRIES_PER_DICT, "registered clients"
    )
    # Eviction takes from the front, so insert oldest first. The load puts clients
    # with a live refresh token first, for truncation only.
    oauth_state.registered_clients.update(
        sorted(loaded_clients.items(), key=lambda kv: kv[1]["created_at"])
    )
    proactive_refresh()
    http_app = mcp.streamable_http_app()
    http_app.add_exception_handler(oauth_state.StoreFullError, store_full_response)
    return with_user_context(with_rate_limit(http_app))


app = build_app()


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
