"""Process entrypoint for the operator console (``mesh-console``, port 8080 in-container)."""

import asyncio
import logging

import uvicorn
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from a2a_mesh.console.app import ConsoleDeps, build_app
from a2a_mesh.console.approvals import ApprovalMinter
from a2a_mesh.console.audit import AuditStore
from a2a_mesh.console.auth import OidcAuthenticator
from a2a_mesh.console.clients import CommsBoardClient, DiagnosisClient, ScenarioCatalog
from a2a_mesh.console.migrations import apply_migrations, database_engine
from a2a_mesh.console.sessions import SessionStore
from a2a_mesh.console.settings import ConsoleSettings
from a2a_mesh.security import ClientCredentialsTokenSource
from a2a_mesh.telemetry import configure as configure_telemetry

__all__ = ["build_runtime", "main"]


async def build_runtime(settings: ConsoleSettings) -> tuple[FastAPI, AsyncEngine, ConsoleDeps]:
    """Wire the console from environment settings and apply database migrations idempotently."""
    engine = database_engine(settings.db_url, settings.db_password)
    await apply_migrations(engine)
    token_source: ClientCredentialsTokenSource | None = None
    if settings.service_token_url and settings.service_client_secret:
        token_source = ClientCredentialsTokenSource(
            settings.service_token_url,
            settings.service_client_id,
            settings.service_client_secret,
        )
    deps = ConsoleDeps(
        settings=settings,
        sessions=SessionStore(
            engine,
            idle_seconds=settings.session_idle_seconds,
            absolute_seconds=settings.session_absolute_seconds,
        ),
        audit=AuditStore(engine),
        auth=OidcAuthenticator(settings),
        minter=ApprovalMinter.from_path(
            settings.approval_signing_key_path,
            issuer=settings.approval_issuer,
            ttl_seconds=settings.approval_ttl_seconds,
        ),
        diagnosis=DiagnosisClient(settings.diagnosis_url, token_source=token_source),
        comms=CommsBoardClient(settings.comms_url),
        scenarios=ScenarioCatalog.load(settings.scenarios_dir),
    )
    return build_app(deps), engine, deps


async def _serve(settings: ConsoleSettings) -> None:  # pragma: no cover - exercised by compose
    app, engine, deps = await build_runtime(settings)
    try:
        config = uvicorn.Config(app, host="0.0.0.0", port=settings.port)  # noqa: S104
        await uvicorn.Server(config).serve()
    finally:
        await deps.auth.aclose()
        await deps.diagnosis.aclose()
        await deps.comms.aclose()
        await engine.dispose()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO)
    configure_telemetry("mesh-console")
    asyncio.run(_serve(ConsoleSettings.from_env()))
