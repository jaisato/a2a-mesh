"""Schema migrations for the console database (``mesh_console``).

A minimal, idempotent, versioned SQL migration runner is used instead of Alembic: the console owns
only three focused tables (``console_oidc_flows``, ``console_sessions``, ``audit_events``) plus
append-only database triggers, so shipping explicit SQL statements avoids an extra dependency while
keeping schema history tracked in ``schema_migrations`` and serialized on Postgres with a
transaction advisory lock (ADR-0009).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

__all__ = [
    "MIGRATIONS",
    "Migration",
    "apply_migrations",
    "database_engine",
]

_CREATE_MIGRATIONS_TABLE: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""

_PG_V1: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS console_oidc_flows (
        flow_id_hash TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        nonce TEXT NOT NULL,
        code_verifier TEXT NOT NULL,
        next_path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_console_oidc_flows_expires ON console_oidc_flows (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS console_sessions (
        session_id_hash TEXT PRIMARY KEY,
        subject TEXT NOT NULL,
        username TEXT NOT NULL,
        roles_json TEXT NOT NULL,
        csrf_token TEXT NOT NULL,
        id_token_hint TEXT,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_console_sessions_expires ON console_sessions (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        seq BIGINT PRIMARY KEY CHECK (seq > 0),
        event_id TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_sub TEXT NOT NULL,
        incident_id TEXT,
        task_id TEXT,
        action_id TEXT,
        payload_sha256 TEXT,
        approval_jti_sha256 TEXT,
        result_ref TEXT,
        details_json TEXT NOT NULL,
        previous_hash TEXT NOT NULL,
        canonical_record TEXT NOT NULL CHECK (octet_length(canonical_record) <= 262144),
        event_hash TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_events_incident ON audit_events (incident_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_kind ON audit_events (kind)",
    """
    CREATE OR REPLACE FUNCTION forbid_audit_mutation() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'audit_events_immutable';
    END
    $$
    """,
    """
    CREATE OR REPLACE FUNCTION enforce_audit_chain() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
        tail_seq BIGINT;
        tail_hash TEXT;
        expected_hash TEXT;
    BEGIN
        PERFORM pg_advisory_xact_lock(hashtextextended('mesh_console_audit', 0));
        SELECT seq, event_hash INTO tail_seq, tail_hash
        FROM audit_events
        ORDER BY seq DESC
        LIMIT 1;
        IF NEW.seq <> COALESCE(tail_seq, 0) + 1 OR
           NEW.previous_hash <> COALESCE(tail_hash, 'sha256:' || repeat('0', 64)) THEN
            RAISE EXCEPTION 'audit_sequence_invalid';
        END IF;
        expected_hash := 'sha256:' || encode(
            sha256(
                convert_to(
                    'a2a-mesh/console-audit/v1' || chr(10) || NEW.canonical_record,
                    'UTF8'
                )
            ),
            'hex'
        );
        IF NEW.event_hash <> expected_hash THEN
            RAISE EXCEPTION 'audit_hash_mismatch';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    "DROP TRIGGER IF EXISTS audit_events_no_update_delete ON audit_events",
    """
    CREATE TRIGGER audit_events_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_mutation()
    """,
    "DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events",
    """
    CREATE TRIGGER audit_events_no_truncate
    BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_audit_mutation()
    """,
    "DROP TRIGGER IF EXISTS audit_events_before_insert ON audit_events",
    """
    CREATE TRIGGER audit_events_before_insert
    BEFORE INSERT ON audit_events
    FOR EACH ROW EXECUTE FUNCTION enforce_audit_chain()
    """,
)

_SQLITE_V1: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS console_oidc_flows (
        flow_id_hash TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        nonce TEXT NOT NULL,
        code_verifier TEXT NOT NULL,
        next_path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_console_oidc_flows_expires ON console_oidc_flows (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS console_sessions (
        session_id_hash TEXT PRIMARY KEY,
        subject TEXT NOT NULL,
        username TEXT NOT NULL,
        roles_json TEXT NOT NULL,
        csrf_token TEXT NOT NULL,
        id_token_hint TEXT,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_console_sessions_expires ON console_sessions (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        seq INTEGER PRIMARY KEY CHECK (seq > 0),
        event_id TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_sub TEXT NOT NULL,
        incident_id TEXT,
        task_id TEXT,
        action_id TEXT,
        payload_sha256 TEXT,
        approval_jti_sha256 TEXT,
        result_ref TEXT,
        details_json TEXT NOT NULL,
        previous_hash TEXT NOT NULL,
        canonical_record TEXT NOT NULL CHECK (length(canonical_record) <= 262144),
        event_hash TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_events_incident ON audit_events (incident_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_kind ON audit_events (kind)",
    """
    CREATE TRIGGER IF NOT EXISTS audit_events_no_update
    BEFORE UPDATE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events_immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
    BEFORE DELETE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events_immutable');
    END
    """,
)


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    postgres: tuple[str, ...]
    sqlite: tuple[str, ...]


MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(
        version=1,
        name="console_tables_and_audit_chain",
        postgres=_PG_V1,
        sqlite=_SQLITE_V1,
    ),
)


def database_engine(url: str, password: str = "") -> AsyncEngine:
    """An async engine for ``url`` (no password embedded); ``password`` joins when a user is set."""
    parsed = make_url(url)
    if parsed.username and password:
        parsed = parsed.set(password=password)
    return create_async_engine(parsed, pool_pre_ping=True)


async def apply_migrations(
    engine: AsyncEngine,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> list[int]:
    """Apply every unapplied migration idempotently and return the newly applied version numbers."""
    dialect = engine.dialect.name
    applied_now: list[int] = []
    async with engine.begin() as conn:
        if dialect == "postgresql":
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended('mesh_console_migrations', 0))")
            )
        await conn.execute(text(_CREATE_MIGRATIONS_TABLE))
        rows = await conn.execute(text("SELECT version FROM schema_migrations"))
        done = {int(row[0]) for row in rows.fetchall()}
        for migration in migrations:
            if migration.version in done:
                continue
            statements = migration.postgres if dialect == "postgresql" else migration.sqlite
            for statement in statements:
                await conn.execute(text(statement))
            await conn.execute(
                text(
                    "INSERT INTO schema_migrations (version, name, applied_at) "
                    "VALUES (:version, :name, :applied_at)"
                ),
                {
                    "version": migration.version,
                    "name": migration.name,
                    "applied_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                },
            )
            applied_now.append(migration.version)
    return applied_now
