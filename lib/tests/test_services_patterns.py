"""Tests for lib.services.patterns — patched lib.db."""

from __future__ import annotations

from typing import Any

import pytest

from lib import db
from lib.errors import NotFoundError
from lib.services import patterns as patterns_service

USER_ID = "00000000-1111-2222-3333-444444444444"
ENTRY_ID = "55555555-6666-7777-8888-999999999999"
PATTERN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OCCURRENCE_ID = "ffffffff-1111-2222-3333-444444444444"


def test_log_occurrence_rejects_out_of_range_intensity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "get_entry_by_id", lambda *a: pytest.fail("read entry"))
    monkeypatch.setattr(db, "log_occurrence", lambda *a: pytest.fail("wrote occurrence"))
    with pytest.raises(ValueError):
        patterns_service.log_occurrence(
            USER_ID,
            None,
            "x",
            ENTRY_ID,
            "t",
            "e",
            "b",
            "s",
            intensity=7,
        )


def test_log_occurrence_records_via_atomic_db_call_using_entry_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Any, ...]] = []

    def fake_get_entry(
        user_id: str, jwt_token: str | None, entry_id: str
    ) -> dict[str, Any]:
        return {"id": entry_id, "date": "2026-05-01"}

    def fake_log_occurrence(*args: Any) -> str:
        calls.append(args)
        return OCCURRENCE_ID

    monkeypatch.setattr(db, "get_entry_by_id", fake_get_entry)
    monkeypatch.setattr(db, "log_occurrence", fake_log_occurrence)

    occ = patterns_service.log_occurrence(
        USER_ID,
        None,
        "Sunday dread",
        ENTRY_ID,
        "this week will be brutal",
        "dread",
        "doomscrolling",
        "tight chest",
        intensity=3,
        trigger="Sunday evening",
        notes="before sleep",
    )
    assert occ == OCCURRENCE_ID
    assert calls == [
        (
            USER_ID,
            None,
            "Sunday dread",
            ENTRY_ID,
            "2026-05-01",
            "this week will be brutal",
            "dread",
            "doomscrolling",
            "tight chest",
            3,
            "Sunday evening",
            "before sleep",
        )
    ]


def test_log_occurrence_writes_nothing_when_entry_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[Any] = []

    monkeypatch.setattr(db, "get_entry_by_id", lambda *a: None)
    monkeypatch.setattr(db, "log_occurrence", lambda *a: logged.append(a))

    with pytest.raises(NotFoundError):
        patterns_service.log_occurrence(
            USER_ID, None, "Sunday dread", ENTRY_ID, "t", "e", "b", "s"
        )
    assert logged == []


def test_log_occurrence_failure_writes_nothing_and_retry_records_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[Any, ...]] = []
    should_fail = True

    def fake_log_occurrence(*args: Any) -> str:
        nonlocal should_fail
        if should_fail:
            should_fail = False
            raise RuntimeError("db write failed")
        recorded.append(args)
        return OCCURRENCE_ID

    monkeypatch.setattr(db, "get_entry_by_id", lambda *a: {"id": ENTRY_ID, "date": "2026-05-01"})
    monkeypatch.setattr(db, "log_occurrence", fake_log_occurrence)

    with pytest.raises(RuntimeError, match="db write failed"):
        patterns_service.log_occurrence(
            USER_ID, None, "Sunday dread", ENTRY_ID, "t", "e", "b", "s"
        )
    assert recorded == []

    assert (
        patterns_service.log_occurrence(
            USER_ID, None, "Sunday dread", ENTRY_ID, "t", "e", "b", "s"
        )
        == OCCURRENCE_ID
    )
    assert len(recorded) == 1


def test_get_pattern_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "get_pattern", lambda *a, **k: None)
    with pytest.raises(LookupError):
        patterns_service.get_pattern(USER_ID, None, "missing")


def test_get_pattern_with_occurrences_returns_pattern_and_occurrences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "get_pattern", lambda u, j, pid: {"id": pid, "name": "test"})
    monkeypatch.setattr(
        db,
        "list_occurrences",
        lambda u, j, pid, since: [{"id": OCCURRENCE_ID}],
    )
    result = patterns_service.get_pattern_with_occurrences(USER_ID, None, PATTERN_ID)
    assert result["id"] == PATTERN_ID
    assert result["occurrences"] == [{"id": OCCURRENCE_ID}]


def test_get_pattern_with_occurrences_raises_when_pattern_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(db, "get_pattern", lambda *a, **k: None)
    with pytest.raises(LookupError):
        patterns_service.get_pattern_with_occurrences(USER_ID, None, PATTERN_ID)
