"""Postgres-backed atomicity and signature tests for migration 017 (log_occurrence)."""

from __future__ import annotations

import importlib.util
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt
import psycopg
import pytest
from postgrest.exceptions import APIError
from psycopg import sql

from lib import db
from lib import settings as settings_module

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
JWT_SECRET = "test-jwt-secret-needs-to-be-at-least-32-bytes-long"


def _apply_migrations(conn: psycopg.Connection[Any]) -> None:
    conn.execute(
        """
        create role anon nologin;
        create role authenticated nologin;
        create role service_role nologin;
        create schema auth;
        create schema extensions;
        create table auth.users (
            id uuid primary key,
            raw_user_meta_data jsonb default '{}'::jsonb,
            updated_at timestamptz
        );
        create or replace function auth.uid() returns uuid
        language sql stable as $$
            select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
        $$;
        grant usage on schema auth to authenticated, anon;
        grant usage on schema extensions to authenticated, anon;
        grant usage on schema public to authenticated, anon;
        grant execute on function auth.uid() to authenticated, anon;
        """
    )
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        # The embedded test Postgres does not ship pgcrypto, and no migration uses it.
        migration_sql = path.read_text().replace("create extension if not exists pgcrypto;", "")
        conn.execute(migration_sql)
    conn.execute(
        "grant select, insert, update, delete on all tables in schema public to authenticated;"
    )


@pytest.fixture(scope="module")
def pg_uri(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if importlib.util.find_spec("pgserver") is None:
        pytest.skip(
            "pgserver wheels exist only for Python 3.12 on macOS, Linux x86_64, Windows amd64"
        )
    import platformdirs

    runtime_dir = tmp_path_factory.mktemp("pg-rt")
    pgdata_dir = tmp_path_factory.mktemp("pg-data")
    mp = pytest.MonkeyPatch()
    mp.setattr(platformdirs, "user_runtime_path", lambda *_a, **_k: runtime_dir)
    import pgserver

    server = pgserver.get_server(str(pgdata_dir), cleanup_mode="delete")
    try:
        uri = server.get_uri()
        with psycopg.connect(uri, autocommit=True) as conn:
            _apply_migrations(conn)
        yield uri
    finally:
        server.cleanup()
        mp.undo()


@pytest.fixture(autouse=True)
def _wire_db_to_postgres(
    monkeypatch: pytest.MonkeyPatch, pg_uri: str
) -> Iterator[None]:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", JWT_SECRET)
    monkeypatch.setattr(
        settings_module.settings, "supabase_url", "https://example.supabase.co"
    )
    monkeypatch.setattr(settings_module.settings, "supabase_anon_key", "test-anon-key")

    def respond(request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) != ("POST", "/rest/v1/rpc/log_occurrence"):
            return httpx.Response(404, json={"message": f"unexpected path {request.url.path}"})

        token = request.headers["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], audience="authenticated")
        payload: dict[str, Any] = json.loads(request.content)
        args_sql = sql.SQL(", ").join(
            sql.SQL("{} => {}").format(sql.Identifier(key), sql.Placeholder(key))
            for key in payload
        )
        call_sql = sql.SQL("select public.log_occurrence({})").format(args_sql)

        try:
            with psycopg.connect(pg_uri) as conn, conn.transaction():
                conn.execute("set local role authenticated")
                conn.execute(
                    "select set_config('request.jwt.claim.sub', %s, true)",
                    (claims["sub"],),
                )
                row = conn.execute(call_sql, payload).fetchone()
                occ_id = str(row[0]) if row is not None else None
        except psycopg.Error as exc:
            return httpx.Response(
                400,
                json={
                    "code": exc.sqlstate or "P0001",
                    "message": str(exc),
                    "details": None,
                    "hint": None,
                },
            )
        return httpx.Response(200, json=occ_id)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(db, "_http", lambda: client)
    yield
    client.close()


def _seed_user_and_entry(pg_uri: str) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    entry_id = str(uuid.uuid4())
    with psycopg.connect(pg_uri, autocommit=True) as conn:
        conn.execute("insert into auth.users (id) values (%s)", (user_id,))
        conn.execute(
            """
            insert into entries (id, user_id, date, summary)
            values (%s, %s, '2026-05-01', 'hard evening')
            """,
            (entry_id, user_id),
        )
    return user_id, entry_id


def _clock_timestamp(pg_uri: str) -> datetime:
    with psycopg.connect(pg_uri) as conn:
        row = conn.execute("select clock_timestamp()").fetchone()
    assert row is not None
    return row[0]


def _rows_for_user(
    pg_uri: str, user_id: str
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    with psycopg.connect(pg_uri) as conn:
        patterns = conn.execute(
            """
            select id::text, name, occurrence_count, typical_thoughts,
                   typical_emotions, typical_behaviors, typical_sensations,
                   last_seen_at
            from patterns
            where user_id = %s
            """,
            (user_id,),
        ).fetchall()
        occurrences = conn.execute(
            """
            select id::text, pattern_id::text, entry_id::text, date::text,
                   thoughts, emotions, behaviors, sensations,
                   intensity, trigger, notes
            from pattern_occurrences
            where user_id = %s
            order by created_at, id
            """,
            (user_id,),
        ).fetchall()
    return patterns, occurrences


def test_log_occurrence_rolls_back_new_pattern_when_occurrence_insert_fails_and_retry_records_once(
    pg_uri: str,
) -> None:
    user_id, entry_id = _seed_user_and_entry(pg_uri)
    with psycopg.connect(pg_uri, autocommit=True) as conn:
        conn.execute(
            """
            create or replace function fail_occurrence_insert() returns trigger
            language plpgsql as $$
            begin
                raise exception 'injected occurrence insert failure';
            end;
            $$;
            create trigger inject_occurrence_insert_failure
                before insert on pattern_occurrences
                for each row execute function fail_occurrence_insert();
            """
        )

    try:
        with pytest.raises(APIError, match="injected occurrence insert failure"):
            db.log_occurrence(
                user_id,
                None,
                "Sunday dread",
                entry_id,
                "2026-05-01",
                "this week will be brutal",
                "dread",
                "doomscrolling",
                "tight chest",
                intensity=4,
                trigger="Sunday evening",
                notes="before bed",
            )

        patterns, occurrences = _rows_for_user(pg_uri, user_id)
        assert patterns == []
        assert occurrences == []
    finally:
        with psycopg.connect(pg_uri, autocommit=True) as conn:
            conn.execute(
                "drop trigger if exists inject_occurrence_insert_failure on pattern_occurrences"
            )
            conn.execute("drop function if exists fail_occurrence_insert()")

    before_log = _clock_timestamp(pg_uri)
    occ_id = db.log_occurrence(
        user_id,
        None,
        "Sunday dread",
        entry_id,
        "2026-05-01",
        "this week will be brutal",
        "dread",
        "doomscrolling",
        "tight chest",
        intensity=4,
        trigger="Sunday evening",
        notes="before bed",
    )
    after_log = _clock_timestamp(pg_uri)

    patterns, occurrences = _rows_for_user(pg_uri, user_id)
    assert len(patterns) == 1
    (
        pattern_id,
        name,
        count,
        thoughts,
        emotions,
        behaviors,
        sensations,
        last_seen_at,
    ) = patterns[0]
    assert name == "Sunday dread"
    assert count == 1
    assert (thoughts, emotions, behaviors, sensations) == (
        "this week will be brutal",
        "dread",
        "doomscrolling",
        "tight chest",
    )
    assert before_log <= last_seen_at <= after_log
    assert occurrences == [
        (
            occ_id,
            pattern_id,
            entry_id,
            "2026-05-01",
            "this week will be brutal",
            "dread",
            "doomscrolling",
            "tight chest",
            4,
            "Sunday evening",
            "before bed",
        )
    ]


def test_log_occurrence_rolls_back_occurrence_when_count_update_fails_and_retry_counts_once(
    pg_uri: str,
) -> None:
    user_id, entry_id = _seed_user_and_entry(pg_uri)
    first_occ_id = db.log_occurrence(
        user_id,
        None,
        "Sunday dread",
        entry_id,
        "2026-05-01",
        "first thought",
        "dread",
        "doomscrolling",
        "tight chest",
    )
    stale_seen_at = datetime(2020, 1, 1, tzinfo=UTC)

    with psycopg.connect(pg_uri, autocommit=True) as conn:
        conn.execute(
            "update patterns set last_seen_at = %s where user_id = %s",
            (stale_seen_at, user_id),
        )
        conn.execute(
            """
            create or replace function fail_pattern_count_update() returns trigger
            language plpgsql as $$
            begin
                raise exception 'injected count update failure';
            end;
            $$;
            create trigger inject_pattern_count_update_failure
                before update on patterns
                for each row execute function fail_pattern_count_update();
            """
        )

    try:
        with pytest.raises(APIError, match="injected count update failure"):
            db.log_occurrence(
                user_id,
                None,
                "sunday dread",
                entry_id,
                "2026-05-01",
                "second thought",
                "unease",
                "avoidance",
                "heavy shoulders",
                intensity=5,
                trigger="Sunday night",
                notes="before sleep",
            )

        patterns, occurrences = _rows_for_user(pg_uri, user_id)
        assert len(patterns) == 1
        (
            pattern_id,
            name,
            count,
            typical_thoughts,
            typical_emotions,
            typical_behaviors,
            typical_sensations,
            last_seen_at,
        ) = patterns[0]
        assert name == "Sunday dread"
        assert count == 1
        assert (
            typical_thoughts,
            typical_emotions,
            typical_behaviors,
            typical_sensations,
        ) == ("first thought", "dread", "doomscrolling", "tight chest")
        assert last_seen_at == stale_seen_at
        assert occurrences == [
            (
                first_occ_id,
                pattern_id,
                entry_id,
                "2026-05-01",
                "first thought",
                "dread",
                "doomscrolling",
                "tight chest",
                None,
                None,
                None,
            )
        ]
    finally:
        with psycopg.connect(pg_uri, autocommit=True) as conn:
            conn.execute("drop trigger if exists inject_pattern_count_update_failure on patterns")
            conn.execute("drop function if exists fail_pattern_count_update()")

    before_retry = _clock_timestamp(pg_uri)
    second_occ_id = db.log_occurrence(
        user_id,
        None,
        "sunday dread",
        entry_id,
        "2026-05-01",
        "second thought",
        "unease",
        "avoidance",
        "heavy shoulders",
        intensity=5,
        trigger="Sunday night",
        notes="before sleep",
    )
    after_retry = _clock_timestamp(pg_uri)

    patterns, occurrences = _rows_for_user(pg_uri, user_id)
    assert len(patterns) == 1
    (
        _,
        name,
        count,
        typical_thoughts,
        typical_emotions,
        typical_behaviors,
        typical_sensations,
        last_seen_at,
    ) = patterns[0]
    assert name == "Sunday dread"
    assert count == 2
    assert (
        typical_thoughts,
        typical_emotions,
        typical_behaviors,
        typical_sensations,
    ) == ("first thought", "dread", "doomscrolling", "tight chest")
    assert before_retry <= last_seen_at <= after_retry

    occ_by_id = {row[0]: row for row in occurrences}
    assert set(occ_by_id) == {first_occ_id, second_occ_id}
    assert occ_by_id[first_occ_id] == (
        first_occ_id,
        pattern_id,
        entry_id,
        "2026-05-01",
        "first thought",
        "dread",
        "doomscrolling",
        "tight chest",
        None,
        None,
        None,
    )
    assert occ_by_id[second_occ_id] == (
        second_occ_id,
        pattern_id,
        entry_id,
        "2026-05-01",
        "second thought",
        "unease",
        "avoidance",
        "heavy shoulders",
        5,
        "Sunday night",
        "before sleep",
    )


def test_log_occurrence_counts_all_concurrent_calls(pg_uri: str) -> None:
    user_id, entry_id = _seed_user_and_entry(pg_uri)
    workers = 8

    def log_one(i: int) -> str:
        return db.log_occurrence(
            user_id,
            None,
            "Racing thoughts" if i % 2 == 0 else "racing thoughts",
            entry_id,
            "2026-05-01",
            f"thought {i}",
            "anxiety",
            "pacing",
            "tight chest",
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        occ_ids = list(pool.map(log_one, range(workers)))

    patterns, occurrences = _rows_for_user(pg_uri, user_id)
    assert len(set(occ_ids)) == workers
    assert len(patterns) == 1
    assert patterns[0][2] == workers
    assert len(occurrences) == workers
