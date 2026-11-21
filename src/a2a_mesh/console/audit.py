"""Append-only, hash-chained audit trail for the operator console (``mesh_console``).

Adapted from ``ai-act-as-code``'s version-1 audit chain: every event is encoded canonically with
RFC 8785 (JCS) using ``a2a_mesh.contracts.canonical_bytes``, hashed with a domain separator and
chained to the previous event's hash starting from ``GENESIS``. On Postgres, database triggers
serialize inserts with an advisory lock, verify sequence/previous_hash/event_hash and reject any
UPDATE, DELETE or TRUNCATE; SQLite installs matching UPDATE/DELETE triggers for unit tests.

Approval JWS tokens and raw ``jti`` values are never stored here — only ``payload_sha256`` and
``approval_jti_sha256``.
"""

import argparse
import asyncio
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from a2a_mesh.console.migrations import apply_migrations, database_engine
from a2a_mesh.contracts import CanonicalizationError, canonical_json, loads_exact

__all__ = [
    "AUDIT_KINDS",
    "EVENT_DOMAIN",
    "GENESIS",
    "AuditEvent",
    "AuditIntegrityError",
    "AuditStore",
    "ChainReport",
    "compute_event_hash",
    "format_timestamp",
    "verify_cli",
]

GENESIS: Final = "sha256:" + "0" * 64
EVENT_DOMAIN: Final = b"a2a-mesh/console-audit/v1\n"
AUDIT_KINDS: Final = frozenset(
    {
        "auth_login",
        "auth_logout",
        "incident_submitted",
        "review_shown",
        "decision_submitted",
        "decision_rejected",
    }
)


class AuditIntegrityError(ValueError):
    """A broken link, tampered column, non-canonical record or invalid hash in ``audit_events``."""

    def __init__(self, code: str, *, seq: int | None = None) -> None:
        detail = f"{code} at seq {seq}" if seq is not None else code
        super().__init__(detail)
        self.code = code
        self.seq = seq


def format_timestamp(value: datetime) -> str:
    """UTC timestamp with microsecond precision, stable across canonicalization and storage."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("audit timestamps require a timezone")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_event_hash(canonical_record: str) -> str:
    """Domain-separated SHA-256 over the UTF-8 JCS canonical record."""
    digest = hashlib.sha256(EVENT_DOMAIN + canonical_record.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


@dataclass(frozen=True, slots=True)
class AuditEvent:
    seq: int
    event_id: str
    occurred_at: str
    kind: str
    actor_sub: str
    incident_id: str | None
    task_id: str | None
    action_id: str | None
    payload_sha256: str | None
    approval_jti_sha256: str | None
    result_ref: str | None
    details: dict[str, Any]
    previous_hash: str
    canonical_record: str
    event_hash: str


@dataclass(frozen=True, slots=True)
class ChainReport:
    count: int
    head_seq: int
    head_hash: str


def _body_dict(
    *,
    seq: int,
    event_id: str,
    occurred_at: str,
    kind: str,
    actor_sub: str,
    incident_id: str | None,
    task_id: str | None,
    action_id: str | None,
    payload_sha256: str | None,
    approval_jti_sha256: str | None,
    result_ref: str | None,
    details: Mapping[str, Any],
    previous_hash: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "seq": seq,
        "event_id": event_id,
        "occurred_at": occurred_at,
        "kind": kind,
        "actor_sub": actor_sub,
        "incident_id": incident_id,
        "task_id": task_id,
        "action_id": action_id,
        "payload_sha256": payload_sha256,
        "approval_jti_sha256": approval_jti_sha256,
        "result_ref": result_ref,
        "details": dict(details),
        "previous_hash": previous_hash,
    }


def _row_to_event(row: Mapping[Any, Any]) -> AuditEvent:
    details_raw = row["details_json"]
    details = json.loads(details_raw) if isinstance(details_raw, str) else dict(details_raw)
    return AuditEvent(
        seq=int(row["seq"]),
        event_id=str(row["event_id"]),
        occurred_at=str(row["occurred_at"]),
        kind=str(row["kind"]),
        actor_sub=str(row["actor_sub"]),
        incident_id=row["incident_id"],
        task_id=row["task_id"],
        action_id=row["action_id"],
        payload_sha256=row["payload_sha256"],
        approval_jti_sha256=row["approval_jti_sha256"],
        result_ref=row["result_ref"],
        details=details,
        previous_hash=str(row["previous_hash"]),
        canonical_record=str(row["canonical_record"]),
        event_hash=str(row["event_hash"]),
    )


class AuditStore:
    """Append-only, hash-chained audit log backed by ``mesh_console`` (Postgres or SQLite)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sqlite_lock = asyncio.Lock()

    async def initialize(self) -> None:
        await apply_migrations(self._engine)

    async def append(
        self,
        *,
        kind: str,
        actor_sub: str,
        incident_id: str | None = None,
        task_id: str | None = None,
        action_id: str | None = None,
        payload_sha256: str | None = None,
        approval_jti_sha256: str | None = None,
        result_ref: str | None = None,
        details: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        if kind not in AUDIT_KINDS:
            raise ValueError(f"unknown audit kind: {kind}")
        if not actor_sub:
            raise ValueError("actor_sub is required")
        timestamp = format_timestamp(occurred_at or datetime.now(UTC))
        detail_map = dict(details or {})
        event_id = str(uuid.uuid4())
        if self._engine.dialect.name == "postgresql":
            return await self._insert_row(
                kind=kind,
                actor_sub=actor_sub,
                incident_id=incident_id,
                task_id=task_id,
                action_id=action_id,
                payload_sha256=payload_sha256,
                approval_jti_sha256=approval_jti_sha256,
                result_ref=result_ref,
                details=detail_map,
                occurred_at=timestamp,
                event_id=event_id,
            )
        async with self._sqlite_lock:
            return await self._insert_row(
                kind=kind,
                actor_sub=actor_sub,
                incident_id=incident_id,
                task_id=task_id,
                action_id=action_id,
                payload_sha256=payload_sha256,
                approval_jti_sha256=approval_jti_sha256,
                result_ref=result_ref,
                details=detail_map,
                occurred_at=timestamp,
                event_id=event_id,
            )

    async def _insert_row(
        self,
        *,
        kind: str,
        actor_sub: str,
        incident_id: str | None,
        task_id: str | None,
        action_id: str | None,
        payload_sha256: str | None,
        approval_jti_sha256: str | None,
        result_ref: str | None,
        details: dict[str, Any],
        occurred_at: str,
        event_id: str,
    ) -> AuditEvent:
        async with self._engine.begin() as conn:
            if self._engine.dialect.name == "postgresql":
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended('mesh_console_audit', 0))")
                )
            tail = (
                await conn.execute(
                    text("SELECT seq, event_hash FROM audit_events ORDER BY seq DESC LIMIT 1")
                )
            ).first()
            seq = (int(tail[0]) + 1) if tail is not None else 1
            previous_hash = str(tail[1]) if tail is not None else GENESIS
            body = _body_dict(
                seq=seq,
                event_id=event_id,
                occurred_at=occurred_at,
                kind=kind,
                actor_sub=actor_sub,
                incident_id=incident_id,
                task_id=task_id,
                action_id=action_id,
                payload_sha256=payload_sha256,
                approval_jti_sha256=approval_jti_sha256,
                result_ref=result_ref,
                details=details,
                previous_hash=previous_hash,
            )
            canonical_record = canonical_json(body).decode("utf-8")
            event_hash = compute_event_hash(canonical_record)
            details_json = canonical_json(details).decode("utf-8")
            await conn.execute(
                text(
                    "INSERT INTO audit_events ("
                    "seq, event_id, occurred_at, kind, actor_sub, incident_id, task_id, "
                    "action_id, payload_sha256, approval_jti_sha256, result_ref, details_json, "
                    "previous_hash, canonical_record, event_hash"
                    ") VALUES ("
                    ":seq, :event_id, :occurred_at, :kind, :actor_sub, :incident_id, :task_id, "
                    ":action_id, :payload_sha256, :approval_jti_sha256, :result_ref, "
                    ":details_json, :previous_hash, :canonical_record, :event_hash"
                    ")"
                ),
                {
                    "seq": seq,
                    "event_id": event_id,
                    "occurred_at": occurred_at,
                    "kind": kind,
                    "actor_sub": actor_sub,
                    "incident_id": incident_id,
                    "task_id": task_id,
                    "action_id": action_id,
                    "payload_sha256": payload_sha256,
                    "approval_jti_sha256": approval_jti_sha256,
                    "result_ref": result_ref,
                    "details_json": details_json,
                    "previous_hash": previous_hash,
                    "canonical_record": canonical_record,
                    "event_hash": event_hash,
                },
            )
        return AuditEvent(
            seq=seq,
            event_id=event_id,
            occurred_at=occurred_at,
            kind=kind,
            actor_sub=actor_sub,
            incident_id=incident_id,
            task_id=task_id,
            action_id=action_id,
            payload_sha256=payload_sha256,
            approval_jti_sha256=approval_jti_sha256,
            result_ref=result_ref,
            details=details,
            previous_hash=previous_hash,
            canonical_record=canonical_record,
            event_hash=event_hash,
        )

    async def list_recent(self, *, limit: int = 100) -> list[AuditEvent]:
        capped = max(1, min(limit, 500))
        async with self._engine.connect() as conn:
            result = await conn.execute(
                text("SELECT * FROM audit_events ORDER BY seq DESC LIMIT :limit"),
                {"limit": capped},
            )
            return [_row_to_event(row) for row in result.mappings().all()]

    async def list_all(self) -> list[AuditEvent]:
        async with self._engine.connect() as conn:
            result = await conn.execute(text("SELECT * FROM audit_events ORDER BY seq ASC"))
            return [_row_to_event(row) for row in result.mappings().all()]

    async def verify_chain(self) -> ChainReport:
        """Recompute and verify every link, column and canonical record in ``audit_events``."""
        async with self._engine.connect() as conn:
            result = await conn.execute(text("SELECT * FROM audit_events ORDER BY seq ASC"))
            rows = result.mappings().all()
        if not rows:
            return ChainReport(count=0, head_seq=0, head_hash=GENESIS)
        expected_prev = GENESIS
        seen_ids: set[str] = set()
        for expected_seq, row in enumerate(rows, 1):
            seq = int(row["seq"])
            if seq != expected_seq:
                raise AuditIntegrityError("sequence_gap", seq=seq)
            if row["previous_hash"] != expected_prev:
                raise AuditIntegrityError("broken_link", seq=seq)
            event_id = str(row["event_id"])
            if event_id in seen_ids:
                raise AuditIntegrityError("duplicate_event_id", seq=seq)
            seen_ids.add(event_id)
            raw_record = str(row["canonical_record"])
            try:
                parsed = loads_exact(raw_record)
                reencoded = canonical_json(parsed).decode("utf-8")
            except CanonicalizationError:
                raise AuditIntegrityError("noncanonical_record", seq=seq) from None
            if not isinstance(parsed, dict) or reencoded != raw_record:
                raise AuditIntegrityError("noncanonical_record", seq=seq)
            raw_details = str(row["details_json"])
            try:
                details = loads_exact(raw_details)
                canonical_details = canonical_json(details).decode("utf-8")
            except CanonicalizationError:
                raise AuditIntegrityError("column_mismatch", seq=seq) from None
            if not isinstance(details, dict) or canonical_details != raw_details:
                raise AuditIntegrityError("column_mismatch", seq=seq)
            expected_body = _body_dict(
                seq=seq,
                event_id=event_id,
                occurred_at=str(row["occurred_at"]),
                kind=str(row["kind"]),
                actor_sub=str(row["actor_sub"]),
                incident_id=row["incident_id"],
                task_id=row["task_id"],
                action_id=row["action_id"],
                payload_sha256=row["payload_sha256"],
                approval_jti_sha256=row["approval_jti_sha256"],
                result_ref=row["result_ref"],
                details=details,
                previous_hash=str(row["previous_hash"]),
            )
            if canonical_json(expected_body).decode("utf-8") != raw_record:
                raise AuditIntegrityError("column_mismatch", seq=seq)
            computed = compute_event_hash(raw_record)
            if str(row["event_hash"]) != computed:
                raise AuditIntegrityError("hash_mismatch", seq=seq)
            expected_prev = computed
        return ChainReport(count=len(rows), head_seq=len(rows), head_hash=expected_prev)


async def _verify_from_url(
    db_url: str, db_password: str, *, include_events: bool = False
) -> tuple[ChainReport, list[AuditEvent]]:
    engine = database_engine(db_url, db_password)
    try:
        store = AuditStore(engine)
        report = await store.verify_chain()
        events = await store.list_all() if include_events else []
        return report, events
    finally:
        await engine.dispose()


def verify_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint (``mesh-audit-verify`` / ``scripts/verify-audit-chain.py``)."""
    parser = argparse.ArgumentParser(description="Verify the console hash-chained audit trail.")
    parser.add_argument(
        "--db-url",
        default=os.environ.get(
            "MESH_CONSOLE_DB_URL",
            "postgresql+asyncpg://mesh_console@postgres:5432/mesh_console",
        ),
    )
    parser.add_argument(
        "--db-password",
        default=os.environ.get("MESH_CONSOLE_DB_PASSWORD", ""),
    )
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("--include-events", action="store_true")
    parser.add_argument("--min-events", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        report, events = asyncio.run(
            _verify_from_url(args.db_url, args.db_password, include_events=args.include_events)
        )
    except AuditIntegrityError as error:
        sys.stderr.write(f"audit chain invalid: {error}\n")
        return 1
    except Exception as error:  # noqa: BLE001 - report connection/schema failure cleanly
        sys.stderr.write(f"audit chain check failed: {type(error).__name__}: {error}\n")
        return 1
    if report.count < args.min_events:
        sys.stderr.write(
            f"audit chain has {report.count} events, expected at least {args.min_events}\n"
        )
        return 1
    if args.as_json:
        payload: dict[str, Any] = {
            "ok": True,
            "count": report.count,
            "head_seq": report.head_seq,
            "head_hash": report.head_hash,
        }
        if args.include_events:
            payload["events"] = [
                {
                    "seq": e.seq,
                    "event_id": e.event_id,
                    "occurred_at": e.occurred_at,
                    "kind": e.kind,
                    "actor_sub": e.actor_sub,
                    "incident_id": e.incident_id,
                    "task_id": e.task_id,
                    "action_id": e.action_id,
                    "payload_sha256": e.payload_sha256,
                    "approval_jti_sha256": e.approval_jti_sha256,
                    "result_ref": e.result_ref,
                    "details": e.details,
                    "event_hash": e.event_hash,
                }
                for e in events
            ]
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        sys.stdout.write(
            f"audit chain valid: {report.count} events, head seq {report.head_seq}, "
            f"head hash {report.head_hash}\n"
        )
    return 0
