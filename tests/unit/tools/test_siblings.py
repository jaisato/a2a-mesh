"""mesh-tools over the sibling adapters: the live P1 world, P4's tools and their configuration."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client

from a2a_mesh.adapters.mcp_client import McpToolbox
from a2a_mesh.adapters.pregunta_dades import PreguntaDades, StaticTokenFile
from a2a_mesh.adapters.rodalies import RodaliesPulse, RodaliesPulseWorld
from a2a_mesh.security import ProductionGuardError
from a2a_mesh.tools.server import (
    P4_TOOL_NAMES,
    TOOL_NAMES,
    app_from_env,
    build_server,
    p4_from_env,
    world_from_env,
)
from a2a_mesh.tools.world import RecordedWorld
from tests.support.siblings import TENANT, TOKEN, fake_p1, p4


def live(**fake: Any) -> RodaliesPulseWorld:
    return RodaliesPulseWorld(
        RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(**fake))),
        now=lambda: datetime(2026, 11, 13, 20, 0, tzinfo=UTC),
    )


@pytest.mark.anyio
async def test_the_live_world_serves_the_same_tools() -> None:
    async with McpToolbox(build_server(live())).session() as session:
        status = await session.call("get_line_status", {"line_ids": ["R1"]})
        incidents = await session.call("get_active_incidents", {"line_ids": ["R4"]})
        hours = await session.call("get_line_punctuality", {"line_id": "R1", "hours": 2})
        weather = await session.call("get_weather", {"line_ids": ["R3"]})
        tickets = await session.call("find_similar_tickets", {"text": "x", "line_ids": ["R1"]})
    assert status.ok
    assert status.data["lines"][0]["status"] == "degraded"
    assert incidents.ok
    assert incidents.data["incidents"][0]["incident_id"] == "AVISO_525910"
    assert hours.ok
    assert len(hours.data["hours"]) == 2
    assert weather.ok
    assert weather.data["lines"][0]["line_id"] == "R3"
    assert tickets.ok
    assert tickets.data["tickets"] == []


@pytest.mark.anyio
async def test_a_failing_p1_is_a_fixed_tool_error() -> None:
    async with McpToolbox(build_server(live(status=503))).session() as session:
        outcome = await session.call("get_line_status", {"line_ids": ["R1"]})
    assert not outcome.ok
    assert outcome.data["error"].endswith("rodalies-pulse unavailable: gold_not_ready")
    assert "DuckDB" not in outcome.data["error"]


@pytest.mark.anyio
async def test_p4_tools_are_offered_only_when_configured(tmp_path: Path) -> None:
    token = tmp_path / "p4-token"
    token.write_text(TOKEN, encoding="ascii")
    async with Client(build_server(RecordedWorld())) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
    assert names == list(TOOL_NAMES)
    async with p4([], []) as transport:
        client_p4 = PreguntaDades(
            "http://p4.test/mcp", TENANT, StaticTokenFile(token), transport=transport
        )
        toolbox = McpToolbox(build_server(RecordedWorld(), client_p4))
        async with toolbox.session() as session:
            offered = [spec.name for spec in await session.read_only_tools()]
            metrics = await session.call("list_metrics", {"domain": "punctuality"})
            rows = await session.call(
                "query_metric",
                {"metrics": ["rodalies_punctuality_pct"], "filters": {"line_id": "R1"}},
            )
            too_many = await session.call("query_metric", {"metrics": ["a"] * 7})
            bad_name = await session.call("query_metric", {"metrics": ["DROP TABLE"]})
            failing = await session.call("query_metric", {"metrics": ["unknown_metric"]})
    assert offered == [*TOOL_NAMES, *P4_TOOL_NAMES]
    assert metrics.ok
    assert metrics.data["count"] == 2
    assert rows.ok
    assert len(rows.data["rows"]) == 20
    assert not too_many.ok
    assert not bad_name.ok
    assert not failing.ok
    assert failing.data["error"].endswith("unavailable: tool_error")


def test_world_selection() -> None:
    assert isinstance(world_from_env({"MESH_ENV": "test"}), RecordedWorld)
    assert isinstance(
        world_from_env({"MESH_WORLD": "rodalies-pulse", "MESH_RODALIES_URL": "http://p1:8000"}),
        RodaliesPulseWorld,
    )
    with pytest.raises(ProductionGuardError):
        world_from_env({"MESH_WORLD": "recorded"})
    with pytest.raises(ValueError, match="MESH_RODALIES_URL is required"):
        world_from_env({"MESH_WORLD": "rodalies-pulse"})
    with pytest.raises(ValueError, match="MESH_WORLD must be"):
        world_from_env({"MESH_ENV": "test", "MESH_WORLD": "mars"})
    with pytest.raises(ValueError, match="MESH_RODALIES_MAX_AGE_MINUTES"):
        world_from_env(
            {
                "MESH_WORLD": "rodalies-pulse",
                "MESH_RODALIES_URL": "http://p1:8000",
                "MESH_RODALIES_MAX_AGE_MINUTES": "0",
            }
        )


def test_production_serves_the_live_world_and_p4(tmp_path: Path) -> None:
    token = tmp_path / "p4-token"
    token.write_text(TOKEN, encoding="ascii")
    env = {
        "MESH_WORLD": "rodalies-pulse",
        "MESH_RODALIES_URL": "http://host.docker.internal:18085",
        "MESH_P4_URL": "http://host.docker.internal:18084/mcp",
        "MESH_P4_TENANT_ID": TENANT,
        "MESH_P4_TOKEN_FILE": str(token),
    }
    assert app_from_env(env) is not None
    assert isinstance(p4_from_env(env), PreguntaDades)
    assert p4_from_env({}) is None
    kc_env = {
        **env,
        "MESH_P4_TOKEN_SOURCE": "keycloak",
        "MESH_P4_TOKEN_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "MESH_P4_CLIENT_SECRET": "tools-secret",
    }
    assert isinstance(p4_from_env(kc_env), PreguntaDades)
    for broken, match in [
        ({"MESH_P4_TENANT_ID": ""}, "MESH_P4_TENANT_ID is required"),
        ({"MESH_P4_TOKEN_FILE": ""}, "MESH_P4_TOKEN_FILE is required"),
        ({"MESH_P4_TOKEN_SOURCE": "keycloak"}, "MESH_P4_TOKEN_URL is required"),
        (
            {
                "MESH_P4_TOKEN_SOURCE": "keycloak",
                "MESH_P4_TOKEN_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
            },
            "MESH_P4_CLIENT_SECRET is required",
        ),
        ({"MESH_P4_TOKEN_SOURCE": "magic"}, "MESH_P4_TOKEN_SOURCE must be static or keycloak"),
    ]:
        with pytest.raises(ValueError, match=match):
            p4_from_env(env | broken)


@pytest.mark.anyio
async def test_p4_maps_keycloak_token_failure_to_token_unavailable() -> None:
    from a2a_mesh.adapters.pregunta_dades import P4Unavailable
    from a2a_mesh.security import ClientCredentialsTokenSource

    tokens = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "mesh-tools",
        "tools-secret",
        default_scope="metrics:read",
        transport=httpx.MockTransport(lambda _: httpx.Response(503, text="down")),
    )
    client_p4 = PreguntaDades("http://p4.test/mcp", TENANT, tokens)
    try:
        with pytest.raises(P4Unavailable) as exc:
            await client_p4.list_metrics(domain=None, search=None)
        assert exc.value.reason == "token_unavailable"
    finally:
        await tokens.aclose()


@pytest.mark.anyio
async def test_tools_app_lifespan_closes_keycloak_token_source() -> None:
    from a2a_mesh.tools.server import build_app

    closed = False

    class _TrackingTokens:
        async def token(self) -> str:
            return TOKEN

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    client_p4 = PreguntaDades("http://p4.test/mcp", TENANT, _TrackingTokens())
    app = build_app(RecordedWorld(), ["mesh-tools:*"], client_p4)
    async with app.router.lifespan_context(app):
        assert not closed
    assert closed
