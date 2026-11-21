"""Postgres-backed audit trail tests: triggers forbid UPDATE/DELETE/TRUNCATE and forged inserts."""

import asyncio
from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from a2a_mesh.console.audit import GENESIS, AuditStore
from a2a_mesh.console.migrations import apply_migrations
from tests.support.postgres import postgres_url


@pytest.fixture(scope="module")
def postgres() -> Iterator[str]:
    with postgres_url() as url:
        yield url


@pytest.mark.anyio
async def test_postgres_audit_chain_triggers_and_concurrency(postgres: str) -> None:
    engine = create_async_engine(postgres)
    try:
        assert await apply_migrations(engine) == [1]
        assert await apply_migrations(engine) == []
        store = AuditStore(engine)
        await asyncio.gather(
            *(
                store.append(
                    kind="decision_submitted",
                    actor_sub=f"user-{idx}",
                    incident_id="AVISO_PG",
                    action_id=f"act-{idx}",
                    payload_sha256=f"{idx:064x}",
                    approval_jti_sha256=f"{idx + 100:064x}",
                    result_ref="rev-pg",
                )
                for idx in range(12)
            )
        )
        report = await store.verify_chain()
        assert (report.count, report.head_seq) == (12, 12)

        with pytest.raises(DBAPIError, match="audit_events_immutable"):
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE audit_events SET actor_sub = 'x' WHERE seq = 1"))

        with pytest.raises(DBAPIError, match="audit_events_immutable"):
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM audit_events WHERE seq = 1"))

        with pytest.raises(DBAPIError, match="audit_events_immutable"):
            async with engine.begin() as conn:
                await conn.execute(text("TRUNCATE TABLE audit_events"))

        with pytest.raises(DBAPIError, match="audit_sequence_invalid"):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO audit_events (seq, event_id, occurred_at, kind, actor_sub, "
                        "details_json, previous_hash, canonical_record, event_hash) VALUES "
                        "(99, 'bad-seq', '2026-11-21T00:00:00.000000Z', 'auth_login', 'u', "
                        "'{}', :prev, '{}', :prev)"
                    ),
                    {"prev": GENESIS},
                )

        with pytest.raises(DBAPIError, match="audit_hash_mismatch"):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO audit_events (seq, event_id, occurred_at, kind, actor_sub, "
                        "details_json, previous_hash, canonical_record, event_hash) VALUES "
                        "(13, 'bad-hash', '2026-11-21T00:00:00.000000Z', 'auth_login', 'u', "
                        "'{}', :prev, '{}', :bad)"
                    ),
                    {"prev": report.head_hash, "bad": GENESIS},
                )
    finally:
        await engine.dispose()
