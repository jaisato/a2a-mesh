"""Server-side sessions, OIDC flows, rotation, idle/absolute timeouts and CSRF verification."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from a2a_mesh.console.migrations import database_engine
from a2a_mesh.console.sessions import (
    ROLE_APPROVER,
    ROLE_VIEWER,
    SessionStore,
    sanitize_next_path,
)


def test_sanitize_next_path_blocks_open_redirects() -> None:
    assert sanitize_next_path("/incidents/123?status=working") == "/incidents/123?status=working"
    for bad in (None, "", "https://evil.example", "//evil.example", "/\\evil", "/ok\r\nx"):
        assert sanitize_next_path(bad) == "/"


@pytest.mark.anyio
async def test_oidc_flow_is_single_use_and_expires(tmp_path: Path) -> None:
    now = [datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)]
    engine = database_engine(f"sqlite+aiosqlite:///{tmp_path}/flows.db")
    try:
        store = SessionStore(engine, clock=lambda: now[0])
        await store.initialize()

        token, flow = await store.create_oidc_flow("/incidents")
        assert flow.next_path == "/incidents"
        assert await store.consume_oidc_flow(None) is None
        assert await store.consume_oidc_flow("unknown") is None

        consumed = await store.consume_oidc_flow(token)
        assert consumed == flow
        assert await store.consume_oidc_flow(token) is None  # single-use

        token2, _ = await store.create_oidc_flow("/")
        now[0] += timedelta(seconds=301)
        assert await store.consume_oidc_flow(token2) is None
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_session_hashing_rotation_timeouts_and_csrf(tmp_path: Path) -> None:
    now = [datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC)]
    engine = database_engine(f"sqlite+aiosqlite:///{tmp_path}/sessions.db")
    try:
        store = SessionStore(engine, idle_seconds=300, absolute_seconds=900, clock=lambda: now[0])
        await store.initialize()

        raw1, s1 = await store.create_session(
            subject="sub-1",
            username="approver",
            roles=[ROLE_APPROVER, ROLE_VIEWER],
            id_token_hint="id-hint-1",
        )
        assert s1.can_view
        assert s1.can_approve
        # Raw cookie token must never be stored in plaintext in the DB.
        async with engine.connect() as conn:
            stored_ids = [
                r[0]
                for r in (await conn.execute(text("SELECT session_id_hash FROM console_sessions")))
            ]
        assert raw1 not in stored_ids

        # Rotation invalidates the old session token.
        raw2, s2 = await store.create_session(
            subject="sub-1",
            username="approver",
            roles=[ROLE_VIEWER],
            replace_token=raw1,
        )
        assert raw2 != raw1
        assert s2.can_view
        assert not s2.can_approve
        assert await store.get_session(raw1) is None
        assert await store.get_session(None) is None

        # CSRF check
        assert store.verify_csrf(s2, s2.csrf_token) is True
        assert store.verify_csrf(s2, "wrong") is False
        assert store.verify_csrf(s2, None) is False

        # Read-only active check does NOT extend idle timeout
        assert await store.is_session_active(None) is False
        assert await store.is_session_active("unknown") is False
        assert await store.is_session_active(raw2) is True
        now[0] += timedelta(seconds=200)
        assert await store.is_session_active(raw2) is True
        refreshed = await store.get_session(raw2)
        assert refreshed is not None
        assert refreshed.last_seen_at == now[0]

        # Idle timeout expires session (detected by read-only check too)
        now[0] += timedelta(seconds=301)
        assert await store.is_session_active(raw2) is False
        assert await store.get_session(raw2) is None

        # Absolute timeout expires even an active session
        raw3, _ = await store.create_session(subject="sub-2", username="v", roles=[ROLE_VIEWER])
        for _ in range(4):
            now[0] += timedelta(seconds=200)
            assert await store.get_session(raw3) is not None
        now[0] += timedelta(seconds=101)
        assert await store.get_session(raw3) is None

        # Explicit delete returns deleted session for logout
        raw4, _ = await store.create_session(
            subject="sub-3", username="a", roles=[ROLE_APPROVER], id_token_hint="hint-4"
        )
        deleted = await store.delete_session(raw4)
        assert deleted is not None
        assert deleted.id_token_hint == "hint-4"
        assert await store.delete_session(raw4) is None
        assert await store.delete_session(None) is None
    finally:
        await engine.dispose()
