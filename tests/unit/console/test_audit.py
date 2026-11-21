"""Hash-chained append-only audit trail: chaining, tamper detection, DB triggers and CLI."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from a2a_mesh.console.audit import (
    GENESIS,
    AuditIntegrityError,
    AuditStore,
    compute_event_hash,
    format_timestamp,
    verify_cli,
)
from a2a_mesh.console.migrations import apply_migrations, database_engine


async def _sqlite_store(tmp_path: Path, name: str = "audit.db") -> tuple[AuditStore, AsyncEngine]:
    engine = database_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}")
    store = AuditStore(engine)
    await store.initialize()
    return store, engine


@pytest.mark.anyio
async def test_migrations_are_idempotent_and_chain_verifies(tmp_path: Path) -> None:
    engine = database_engine(f"sqlite+aiosqlite:///{tmp_path}/idempotent.db")
    try:
        first = await apply_migrations(engine)
        second = await apply_migrations(engine)
        assert first == [1]
        assert second == []
        store = AuditStore(engine)
        empty = await store.verify_chain()
        assert (empty.count, empty.head_seq, empty.head_hash) == (0, 0, GENESIS)

        e1 = await store.append(
            kind="review_shown",
            actor_sub="user-sub-1",
            incident_id="AVISO_1",
            task_id="task-1",
            result_ref="rev-1",
            details={"stage": "pending", "actions": ["a1"]},
        )
        e2 = await store.append(
            kind="decision_submitted",
            actor_sub="user-sub-1",
            incident_id="AVISO_1",
            task_id="task-1",
            action_id="a1",
            payload_sha256="a" * 64,
            approval_jti_sha256="b" * 64,
            result_ref="rev-1",
            details={"decision": "approve"},
        )
        assert e1.seq == 1
        assert e1.previous_hash == GENESIS
        assert e2.seq == 2
        assert e2.previous_hash == e1.event_hash
        report = await store.verify_chain()
        assert (report.count, report.head_seq, report.head_hash) == (2, 2, e2.event_hash)
        recent = await store.list_recent(limit=1)
        assert [e.seq for e in recent] == [2]
        assert [e.seq for e in await store.list_all()] == [1, 2]
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_database_triggers_refuse_update_and_delete(tmp_path: Path) -> None:
    store, engine = await _sqlite_store(tmp_path)
    try:
        await store.append(kind="auth_login", actor_sub="user-1", details={"roles": []})
        with pytest.raises((IntegrityError, OperationalError), match="audit_events_immutable"):
            async with engine.begin() as conn:
                await conn.execute(
                    text("UPDATE audit_events SET actor_sub = 'attacker' WHERE seq = 1")
                )
        with pytest.raises((IntegrityError, OperationalError), match="audit_events_immutable"):
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM audit_events WHERE seq = 1"))
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("UPDATE audit_events SET actor_sub = 'tampered' WHERE seq = 2", "column_mismatch"),
        ("UPDATE audit_events SET details_json = 'not-json' WHERE seq = 2", "column_mismatch"),
        ("UPDATE audit_events SET details_json = '[]' WHERE seq = 2", "column_mismatch"),
        (
            "UPDATE audit_events SET details_json = '{\"fresh\": 1}' WHERE seq = 2",
            "column_mismatch",
        ),
        ("UPDATE audit_events SET details_json = '{\"fresh\":1}' WHERE seq = 2", "column_mismatch"),
        (
            "UPDATE audit_events SET event_hash = 'sha256:' || "
            "replace(hex(zeroblob(32)), '0', 'f') WHERE seq = 2",
            "hash_mismatch",
        ),
        (
            "UPDATE audit_events SET previous_hash = 'sha256:' || "
            "replace(hex(zeroblob(32)), '0', 'e') WHERE seq = 2",
            "broken_link",
        ),
        ("UPDATE audit_events SET canonical_record = '{bad' WHERE seq = 2", "noncanonical_record"),
        ("UPDATE audit_events SET canonical_record = '[]' WHERE seq = 2", "noncanonical_record"),
        ("DELETE FROM audit_events WHERE seq = 1", "sequence_gap"),
    ],
)
async def test_tampering_bypassing_triggers_is_detected_by_verifier(
    tmp_path: Path, mutation: str, expected_code: str
) -> None:
    store, engine = await _sqlite_store(tmp_path)
    try:
        await store.append(kind="auth_login", actor_sub="sub-1")
        await store.append(
            kind="review_shown", actor_sub="sub-1", incident_id="INC-1", details={"fresh": True}
        )
        # Simulate an attacker with DDL privileges dropping triggers before tampering.
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER audit_events_no_update"))
            await conn.execute(text("DROP TRIGGER audit_events_no_delete"))
            await conn.exec_driver_sql(mutation)
        with pytest.raises(AuditIntegrityError) as exc_info:
            await store.verify_chain()
        assert exc_info.value.code == expected_code
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_duplicate_event_id_is_rejected_by_verifier(tmp_path: Path) -> None:
    store, engine = await _sqlite_store(tmp_path)
    try:
        first = await store.append(kind="auth_login", actor_sub="sub-1")
        second = await store.append(kind="auth_logout", actor_sub="sub-1")
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER audit_events_no_update"))
            await conn.execute(text("DROP TRIGGER audit_events_no_delete"))
            # Recreate table without UNIQUE constraint to prove verifier catches duplicate ids too.
            await conn.execute(text("ALTER TABLE audit_events RENAME TO audit_old"))
            await conn.execute(
                text(
                    "CREATE TABLE audit_events ("
                    "seq INTEGER PRIMARY KEY, event_id TEXT, occurred_at TEXT, kind TEXT, "
                    "actor_sub TEXT, incident_id TEXT, task_id TEXT, action_id TEXT, "
                    "payload_sha256 TEXT, approval_jti_sha256 TEXT, result_ref TEXT, "
                    "details_json TEXT, previous_hash TEXT, canonical_record TEXT, event_hash TEXT)"
                )
            )
            await conn.execute(text("INSERT INTO audit_events SELECT * FROM audit_old"))
            await conn.execute(
                text("UPDATE audit_events SET event_id = :eid WHERE seq = 2"),
                {"eid": first.event_id},
            )
        assert second.seq == 2
        with pytest.raises(AuditIntegrityError) as exc_info:
            await store.verify_chain()
        assert exc_info.value.code == "duplicate_event_id"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_append_rejects_invalid_kind_or_actor_and_naive_timestamp(tmp_path: Path) -> None:
    store, engine = await _sqlite_store(tmp_path)
    try:
        with pytest.raises(ValueError, match="unknown audit kind"):
            await store.append(kind="not_a_kind", actor_sub="sub-1")
        with pytest.raises(ValueError, match="actor_sub is required"):
            await store.append(kind="auth_login", actor_sub="")
        with pytest.raises(ValueError, match="timezone"):
            format_timestamp(datetime(2026, 11, 21, 10, 0, 0))  # noqa: DTZ001
        stamped = format_timestamp(datetime(2026, 11, 21, 10, 0, 0, tzinfo=UTC))
        assert stamped == "2026-11-21T10:00:00.000000Z"
        assert compute_event_hash("{}").startswith("sha256:")
    finally:
        await engine.dispose()


def test_verify_cli_reports_json_plain_and_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    db_url = f"sqlite+aiosqlite:///{tmp_path}/cli.db"

    async def _seed() -> None:
        store, engine = await _sqlite_store(tmp_path, "cli.db")
        try:
            await store.append(kind="review_shown", actor_sub="sub-1", incident_id="INC-1")
        finally:
            await engine.dispose()

    asyncio.run(_seed())

    pg_engine = database_engine("postgresql+asyncpg://mesh_console@db:5432/mesh_console", "secret")
    assert pg_engine.url.password == "secret"
    assert "secret" not in str(pg_engine.url)

    rc_plain = verify_cli(["--db-url", db_url])
    assert rc_plain == 0
    assert "audit chain valid: 1 events" in capsys.readouterr().out

    rc_json = verify_cli(["--db-url", db_url, "--json", "--include-events", "--min-events", "1"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert parsed["count"] == 1
    assert parsed["events"][0]["kind"] == "review_shown"

    rc_min = verify_cli(["--db-url", db_url, "--min-events", "2"])
    assert rc_min == 1
    assert "expected at least 2" in capsys.readouterr().err

    rc_missing = verify_cli(["--db-url", f"sqlite+aiosqlite:///{tmp_path}/nope.db"])
    assert rc_missing == 1
    assert "audit chain check failed" in capsys.readouterr().err

    async def _tamper() -> None:
        engine2 = database_engine(db_url)
        try:
            async with engine2.begin() as conn:
                await conn.execute(text("DROP TRIGGER audit_events_no_update"))
                await conn.execute(text("UPDATE audit_events SET actor_sub = 'evil' WHERE seq = 1"))
        finally:
            await engine2.dispose()

    asyncio.run(_tamper())
    rc_bad = verify_cli(["--db-url", db_url])
    assert rc_bad == 1
    assert "audit chain invalid: column_mismatch" in capsys.readouterr().err
