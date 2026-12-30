"""Postgres-backed atomicity and signature tests for migration 017 (log_occurrence)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import jwt
import platformdirs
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
    has_pgcrypto = conn.execute(
        "select exists (select 1 from pg_available_extensions where name = 'pgcrypto')"
    ).fetchone()
    pgcrypto_available = bool(has_pgcrypto and has_pgcrypto[0])

    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        migration_sql = path.read_text()
        if not pgcrypto_available:
            migration_sql = migration_sql.replace(
                "create extension if not exists pgcrypto;",
                "-- pgcrypto unavailable in embedded test Postgres",
            )
        conn.execute(migration_sql)
    conn.execute(
        "grant select, insert, update, delete on all tables in schema public to authenticated;"
    )


@pytest.fixture(scope="module")
def pg_uri(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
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


def _counts_for_user(
    pg_uri: str, user_id: str
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    with psycopg.connect(pg_uri) as conn:
        patterns = conn.execute(
            """
            select id::text, name, occurrence_count, typical_thoughts,
                   typical_emotions, typical_behaviors, typical_sensations
            from patterns
            where user_id = %s
            """,
            (user_id,),
        ).fetchall()
        occurrences = conn.execute(
            """
            select id::text, pattern_id::text, entry_id::text, date::text
            from pattern_occurrences
            where user_id = %s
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

        patterns, occurrences = _counts_for_user(pg_uri, user_id)
        assert patterns == []
        assert occurrences == []
    finally:
        with psycopg.connect(pg_uri, autocommit=True) as conn:
            conn.execute(
                "drop trigger if exists inject_occurrence_insert_failure on pattern_occurrences"
            )
            conn.execute("drop function if exists fail_occurrence_insert()")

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

    patterns, occurrences = _counts_for_user(pg_uri, user_id)
    assert len(patterns) == 1
    pattern_id, name, count, thoughts, emotions, behaviors, sensations = patterns[0]
    assert name == "Sunday dread"
    assert count == 1
    assert (thoughts, emotions, behaviors, sensations) == (
        "this week will be brutal",
        "dread",
        "doomscrolling",
        "tight chest",
    )
    assert occurrences == [(occ_id, pattern_id, entry_id, "2026-05-01")]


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

    with psycopg.connect(pg_uri, autocommit=True) as conn:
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
                "dread",
                "avoidance",
                "heavy shoulders",
            )

        patterns, occurrences = _counts_for_user(pg_uri, user_id)
        assert len(patterns) == 1
        pattern_id = patterns[0][0]
        assert patterns[0][2] == 1
        assert occurrences == [(first_occ_id, pattern_id, entry_id, "2026-05-01")]
    finally:
        with psycopg.connect(pg_uri, autocommit=True) as conn:
            conn.execute("drop trigger if exists inject_pattern_count_update_failure on patterns")
            conn.execute("drop function if exists fail_pattern_count_update()")

    second_occ_id = db.log_occurrence(
        user_id,
        None,
        "sunday dread",
        entry_id,
        "2026-05-01",
        "second thought",
        "dread",
        "avoidance",
        "heavy shoulders",
    )

    patterns, occurrences = _counts_for_user(pg_uri, user_id)
    assert len(patterns) == 1
    assert patterns[0][1] == "Sunday dread"
    assert patterns[0][2] == 2
    assert {row[0] for row in occurrences} == {first_occ_id, second_occ_id}
    assert all(row[1] == pattern_id for row in occurrences)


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

    patterns, occurrences = _counts_for_user(pg_uri, user_id)
    assert len(set(occ_ids)) == workers
    assert len(patterns) == 1
    assert patterns[0][2] == workers
    assert len(occurrences) == workers
