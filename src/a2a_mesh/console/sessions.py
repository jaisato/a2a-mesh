"""Server-side sessions, OIDC login flow state and CSRF synchronizer tokens in ``mesh_console``.

Cookies hold only opaque random tokens; Postgres stores only their SHA-256 hashes, so a read-only
database leak cannot hijack active browser sessions. Login always rotates the session token. Idle
and absolute timeouts are enforced on every read.
"""

import hashlib
import json
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from a2a_mesh.console.migrations import apply_migrations

__all__ = [
    "OIDC_FLOW_COOKIE",
    "ROLE_APPROVER",
    "ROLE_VIEWER",
    "SESSION_COOKIE",
    "ConsoleSession",
    "OidcFlow",
    "SessionStore",
    "sanitize_next_path",
]

SESSION_COOKIE: Final = "mesh_session"
OIDC_FLOW_COOKIE: Final = "mesh_oidc_flow"
ROLE_VIEWER: Final = "incident-viewer"
ROLE_APPROVER: Final = "incident-approver"
_FLOW_TTL_SECONDS: Final = 300


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)


def sanitize_next_path(value: str | None) -> str:
    """Only accept same-origin relative paths (never protocol-relative ``//evil`` or schemes)."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    if "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "/"
    return value


@dataclass(frozen=True, slots=True)
class OidcFlow:
    state: str
    nonce: str
    code_verifier: str
    next_path: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ConsoleSession:
    subject: str
    username: str
    roles: tuple[str, ...]
    csrf_token: str
    id_token_hint: str | None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime

    @property
    def can_view(self) -> bool:
        return ROLE_VIEWER in self.roles or ROLE_APPROVER in self.roles

    @property
    def can_approve(self) -> bool:
        return ROLE_APPROVER in self.roles


class SessionStore:
    """Database-backed OIDC login states and browser sessions."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        idle_seconds: int = 1800,
        absolute_seconds: int = 28800,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._idle = timedelta(seconds=idle_seconds)
        self._absolute = timedelta(seconds=absolute_seconds)
        self._clock = clock

    async def initialize(self) -> None:
        await apply_migrations(self._engine)

    async def create_oidc_flow(self, next_path: str | None = None) -> tuple[str, OidcFlow]:
        now = self._clock().astimezone(UTC)
        expires = now + timedelta(seconds=_FLOW_TTL_SECONDS)
        raw_flow_id = secrets.token_urlsafe(32)
        flow = OidcFlow(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            code_verifier=secrets.token_urlsafe(64),
            next_path=sanitize_next_path(next_path),
            expires_at=expires,
        )
        async with self._engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM console_oidc_flows WHERE expires_at <= :now"),
                {"now": _iso(now)},
            )
            await conn.execute(
                text(
                    "INSERT INTO console_oidc_flows "
                    "(flow_id_hash, state, nonce, code_verifier, next_path, created_at, expires_at)"
                    " VALUES (:fid, :state, :nonce, :verifier, :next_path, :created, :expires)"
                ),
                {
                    "fid": _token_hash(raw_flow_id),
                    "state": flow.state,
                    "nonce": flow.nonce,
                    "verifier": flow.code_verifier,
                    "next_path": flow.next_path,
                    "created": _iso(now),
                    "expires": _iso(expires),
                },
            )
        return raw_flow_id, flow

    async def consume_oidc_flow(self, raw_flow_id: str | None) -> OidcFlow | None:
        if not raw_flow_id:
            return None
        now = self._clock().astimezone(UTC)
        flow_hash = _token_hash(raw_flow_id)
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "DELETE FROM console_oidc_flows WHERE flow_id_hash = :fid "
                            "RETURNING state, nonce, code_verifier, next_path, expires_at"
                        ),
                        {"fid": flow_hash},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        expires = _parse_iso(str(row["expires_at"]))
        if now >= expires:
            return None
        return OidcFlow(
            state=str(row["state"]),
            nonce=str(row["nonce"]),
            code_verifier=str(row["code_verifier"]),
            next_path=str(row["next_path"]),
            expires_at=expires,
        )

    async def create_session(
        self,
        *,
        subject: str,
        username: str,
        roles: Sequence[str],
        id_token_hint: str | None = None,
        replace_token: str | None = None,
    ) -> tuple[str, ConsoleSession]:
        """Mint a fresh opaque session cookie (and delete ``replace_token`` on rotation)."""
        now = self._clock().astimezone(UTC)
        expires = now + self._absolute
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        clean_roles = tuple(sorted(set(roles)))
        session = ConsoleSession(
            subject=subject,
            username=username,
            roles=clean_roles,
            csrf_token=csrf_token,
            id_token_hint=id_token_hint,
            created_at=now,
            last_seen_at=now,
            expires_at=expires,
        )
        async with self._engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM console_sessions WHERE expires_at <= :now"),
                {"now": _iso(now)},
            )
            if replace_token:
                await conn.execute(
                    text("DELETE FROM console_sessions WHERE session_id_hash = :old"),
                    {"old": _token_hash(replace_token)},
                )
            await conn.execute(
                text(
                    "INSERT INTO console_sessions ("
                    "session_id_hash, subject, username, roles_json, csrf_token, "
                    "id_token_hint, created_at, last_seen_at, expires_at"
                    ") VALUES ("
                    ":sid, :sub, :user, :roles, :csrf, :hint, :created, :seen, :expires"
                    ")"
                ),
                {
                    "sid": _token_hash(raw_token),
                    "sub": session.subject,
                    "user": session.username,
                    "roles": json.dumps(list(clean_roles)),
                    "csrf": session.csrf_token,
                    "hint": session.id_token_hint,
                    "created": _iso(now),
                    "seen": _iso(now),
                    "expires": _iso(expires),
                },
            )
        return raw_token, session

    async def get_session(self, raw_token: str | None) -> ConsoleSession | None:
        if not raw_token:
            return None
        now = self._clock().astimezone(UTC)
        sid = _token_hash(raw_token)
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "SELECT subject, username, roles_json, csrf_token, id_token_hint, "
                            "created_at, last_seen_at, expires_at "
                            "FROM console_sessions WHERE session_id_hash = :sid"
                        ),
                        {"sid": sid},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            created_at = _parse_iso(str(row["created_at"]))
            last_seen_at = _parse_iso(str(row["last_seen_at"]))
            expires_at = _parse_iso(str(row["expires_at"]))
            if now >= expires_at or now - last_seen_at >= self._idle:
                await conn.execute(
                    text("DELETE FROM console_sessions WHERE session_id_hash = :sid"),
                    {"sid": sid},
                )
                return None
            await conn.execute(
                text(
                    "UPDATE console_sessions SET last_seen_at = :now WHERE session_id_hash = :sid"
                ),
                {"now": _iso(now), "sid": sid},
            )
        roles = tuple(str(r) for r in json.loads(str(row["roles_json"])))
        return ConsoleSession(
            subject=str(row["subject"]),
            username=str(row["username"]),
            roles=roles,
            csrf_token=str(row["csrf_token"]),
            id_token_hint=row["id_token_hint"],
            created_at=created_at,
            last_seen_at=now,
            expires_at=expires_at,
        )

    async def is_session_active(self, raw_token: str | None) -> bool:
        """Read-only validity check that does not extend ``last_seen_at`` (used by SSE streams)."""
        if not raw_token:
            return False
        now = self._clock().astimezone(UTC)
        sid = _token_hash(raw_token)
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "SELECT last_seen_at, expires_at "
                            "FROM console_sessions WHERE session_id_hash = :sid"
                        ),
                        {"sid": sid},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return False
        last_seen_at = _parse_iso(str(row["last_seen_at"]))
        expires_at = _parse_iso(str(row["expires_at"]))
        return now < expires_at and now - last_seen_at < self._idle

    async def delete_session(self, raw_token: str | None) -> ConsoleSession | None:
        if not raw_token:
            return None
        sid = _token_hash(raw_token)
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "DELETE FROM console_sessions WHERE session_id_hash = :sid "
                            "RETURNING subject, username, roles_json, csrf_token, id_token_hint, "
                            "created_at, last_seen_at, expires_at"
                        ),
                        {"sid": sid},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        roles = tuple(str(r) for r in json.loads(str(row["roles_json"])))
        return ConsoleSession(
            subject=str(row["subject"]),
            username=str(row["username"]),
            roles=roles,
            csrf_token=str(row["csrf_token"]),
            id_token_hint=row["id_token_hint"],
            created_at=_parse_iso(str(row["created_at"])),
            last_seen_at=_parse_iso(str(row["last_seen_at"])),
            expires_at=_parse_iso(str(row["expires_at"])),
        )

    @staticmethod
    def verify_csrf(session: ConsoleSession, submitted: str | None) -> bool:
        if not submitted:
            return False
        return secrets.compare_digest(session.csrf_token, submitted)
