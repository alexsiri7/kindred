"""Regression test for SEC-001: queries must never carry another user's JWT.

``user_client`` used to hand back a process-wide ``supabase.Client`` mutated
in place via ``postgrest.auth()``. Under concurrency, a thread switch between
that mutation and the header copy at request-build time could leak another
user's token onto the current thread's request. This test drives that race
directly: many threads build requests back-to-back while the interpreter
switches threads as aggressively as possible.
"""

from __future__ import annotations

import sys
import threading

import pytest

from lib import db
from lib import settings as settings_module

JWT_SECRET = "test-jwt-secret-needs-to-be-at-least-32-bytes-long"
THREADS = 8
ITERATIONS = 2000


@pytest.fixture
def _supabase_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module.settings, "supabase_jwt_secret", JWT_SECRET)
    monkeypatch.setattr(settings_module.settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(settings_module.settings, "supabase_anon_key", "test-anon-key")


def test_user_client_never_mixes_up_tokens_under_concurrency(
    _supabase_jwt_secret: None,
) -> None:
    mismatches: list[str] = []
    errors: list[Exception] = []
    completed: list[int] = []
    original_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)

    def worker(thread_idx: int) -> None:
        expected = f"Bearer tok{thread_idx}"
        try:
            for _ in range(ITERATIONS):
                client = db.user_client(f"u{thread_idx}", f"tok{thread_idx}")
                request = client.table("entries").select("*").request
                actual = request.headers.get("Authorization")
                if actual != expected:
                    mismatches.append(f"thread {thread_idx} saw {actual!r}")
        except Exception as exc:
            errors.append(exc)
        else:
            completed.append(thread_idx)

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(original_interval)

    assert errors == []
    assert sorted(completed) == list(range(THREADS))
    assert mismatches == []
