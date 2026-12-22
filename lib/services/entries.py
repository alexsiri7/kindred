"""Entry business logic: save, get, list, search, update, delete.

Async/sync convention: these are sync. supabase-py 2.x is sync; the MCP
side wraps calls in ``asyncio.to_thread`` (see mcp/tools/entries.py); the
web side calls them directly from sync FastAPI routes.
"""

from __future__ import annotations

from typing import Any

from lib import db, embeddings
from lib.errors import InvalidInputError, NotFoundError

MAX_LIMIT = 50
MAX_QUERY_LENGTH = 2000


def _check_limit(limit: int) -> None:
    if not 0 <= limit <= MAX_LIMIT:
        raise InvalidInputError(f"limit must be between 0 and {MAX_LIMIT}")


def save_entry(
    user_id: str,
    jwt_token: str | None,
    date: str,
    summary: str,
    mood: str | None = None,
    transcript: list[dict[str, str]] | None = None,
) -> str:
    """Persist a journaling session and embed its summary.

    Same-day re-entry creates a separate row per call (same as legacy
    behaviour — not a service-level concern).
    """
    if transcript is not None and not db.transcript_enabled(user_id, jwt_token):
        transcript = None
    entry_id = db.insert_entry(user_id, jwt_token, date, summary, mood, transcript)
    vector = embeddings.embed(summary)
    db.insert_embedding(user_id, jwt_token, entry_id, vector, summary)
    return entry_id


def get_entry_by_date_or_id(
    user_id: str,
    jwt_token: str | None,
    *,
    date: str | None = None,
    entry_id: str | None = None,
) -> dict[str, Any]:
    """Lookup a single entry by either ``date`` or ``entry_id`` (exactly one)."""
    if (date is None) == (entry_id is None):
        raise InvalidInputError("provide exactly one of `date` or `entry_id`")
    if entry_id is not None:
        row = db.get_entry_by_id(user_id, jwt_token, entry_id)
    else:
        assert date is not None
        row = db.get_entry_by_date(user_id, jwt_token, date)
    if row is None:
        raise NotFoundError("entry not found")
    return row


def get_entry_with_occurrences(
    user_id: str, jwt_token: str | None, entry_id: str
) -> dict[str, Any]:
    """Single entry + its linked pattern_occurrences (web GET /entries/:id shape)."""
    entry = db.get_entry_by_id(user_id, jwt_token, entry_id)
    if entry is None:
        raise NotFoundError("entry not found")
    entry["occurrences"] = db.list_occurrences_for_entry(user_id, jwt_token, entry_id)
    return entry


def list_recent_entries(
    user_id: str, jwt_token: str | None, limit: int = 10
) -> list[dict[str, Any]]:
    _check_limit(limit)
    return db.list_recent_entries(user_id, jwt_token, limit)


def search_entries(
    user_id: str,
    jwt_token: str | None,
    query: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    if not query.strip():
        raise InvalidInputError("query must not be empty")
    if len(query) > MAX_QUERY_LENGTH:
        raise InvalidInputError(f"query must be at most {MAX_QUERY_LENGTH} characters")
    _check_limit(limit)
    vector = embeddings.embed(query)
    return db.match_entries(user_id, jwt_token, vector, limit)


def update_entry(
    user_id: str,
    jwt_token: str | None,
    *,
    date: str | None = None,
    entry_id: str | None = None,
    summary: str | None = None,
    mood: str | None = None,
    transcript: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Partially update an existing entry, re-embedding if summary changes.

    Note: entry row and embedding are updated in two separate DB calls (no
    cross-table transaction available via PostgREST). The embedding is
    pre-computed before any DB write so that a failed embedding API call
    leaves the DB unchanged.
    """
    if (date is None) == (entry_id is None):
        raise InvalidInputError("provide exactly one of `date` or `entry_id`")
    if entry_id is None:
        assert date is not None
        row = db.get_entry_by_date(user_id, jwt_token, date)
        if row is None:
            raise NotFoundError("entry not found")
        entry_id = str(row["id"])
    transcript_dropped = False
    if transcript is not None and not db.transcript_enabled(user_id, jwt_token):
        transcript = None
        transcript_dropped = True

    patch: dict[str, Any] = {}
    if summary is not None:
        patch["summary"] = summary
    if mood is not None:
        patch["mood"] = mood
    if transcript is not None:
        patch["transcript"] = transcript
    if not patch:
        if transcript_dropped:
            raise InvalidInputError("transcript saving is turned off in Settings")
        raise InvalidInputError("at least one field must be supplied")
    # Pre-compute embedding BEFORE writing to DB so a network failure
    # doesn't leave entry/embedding in diverged state.
    vector: list[float] | None = None
    if summary is not None:
        vector = embeddings.embed(summary)
    updated = db.update_entry(user_id, jwt_token, entry_id, patch)
    if updated is None:
        raise NotFoundError("entry not found")
    if vector is not None:
        db.update_embedding(user_id, jwt_token, entry_id, vector, summary)  # type: ignore[arg-type]
    return updated


def delete_entry(user_id: str, jwt_token: str | None, entry_id: str) -> None:
    if db.get_entry_by_id(user_id, jwt_token, entry_id) is None:
        raise NotFoundError("entry not found")
    db.delete_entry(user_id, jwt_token, entry_id)
