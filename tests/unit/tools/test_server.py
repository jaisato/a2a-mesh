import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer

from a2a_mesh.adapters.mcp_client import McpToolbox, ToolSpec, compact
from a2a_mesh.security import ProductionGuardError
from a2a_mesh.tools.server import TOOL_NAMES, app_from_env, build_app, build_server
from a2a_mesh.tools.world import RecordedWorld

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def server() -> MCPServer:
    return build_server(RecordedWorld(ROOT / "data" / "world"))


@pytest.mark.anyio
async def test_every_tool_is_read_only_and_bounded(server: MCPServer) -> None:
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert [tool.name for tool in tools] == list(TOOL_NAMES)
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.output_schema is not None
        schema = json.dumps(tool.input_schema)
        assert '"maxItems": 20' in schema or '"maximum": 24' in schema
    tickets = next(tool for tool in tools if tool.name == "find_similar_tickets")
    assert "no ticket search" in (tickets.description or "")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "arguments", "key"),
    [
        ("get_line_status", {"line_ids": ["R1", "R4"]}, "lines"),
        ("get_line_punctuality", {"line_id": "R1", "hours": 24}, "hours"),
        ("get_weather", {"line_ids": ["R3"]}, "stations"),
        ("get_active_incidents", {}, "incidents"),
        ("get_active_incidents", {"line_ids": ["R1"]}, "incidents"),
        ("find_similar_tickets", {"text": "avaria", "line_ids": ["R1"]}, "tickets"),
    ],
)
async def test_tools_answer_structured_content(
    server: MCPServer, name: str, arguments: dict[str, Any], key: str
) -> None:
    toolbox = McpToolbox(server)
    async with toolbox.session() as session:
        outcome = await session.call(name, arguments)
    assert outcome.ok
    assert key in outcome.data


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_line_status", {"line_ids": ["R1; DROP"]}),
        ("get_line_status", {"line_ids": [f"R{n}" for n in range(21)]}),
        ("get_line_punctuality", {"line_id": "R1", "hours": 25}),
        ("find_similar_tickets", {"text": "x" * 501, "line_ids": ["R1"]}),
        ("open_ticket", {}),
    ],
)
async def test_out_of_bounds_calls_are_errors(
    server: MCPServer, name: str, arguments: dict[str, Any]
) -> None:
    async with McpToolbox(server).session() as session:
        outcome = await session.call(name, arguments)
    assert not outcome.ok
    assert len(outcome.data["error"]) <= 300


@pytest.mark.anyio
async def test_only_read_only_tools_are_offered() -> None:
    mixed = MCPServer("mixed")

    @mixed.tool()
    def delete_everything() -> str:
        return "boom"

    toolbox = McpToolbox(build_server(RecordedWorld(ROOT / "data" / "world")))
    async with toolbox.session() as session:
        specs = await session.read_only_tools()
    assert [spec.name for spec in specs] == list(TOOL_NAMES)
    async with McpToolbox(mixed).session() as session:
        assert await session.read_only_tools() == []
    spec = specs[0]
    assert spec.as_openai_tool()["function"]["name"] == spec.name
    assert isinstance(spec, ToolSpec)


def test_compact_json_is_sorted_and_tight() -> None:
    assert compact({"b": 1, "a": "è"}) == '{"a":"è","b":1}'


@pytest.mark.anyio
async def test_streamable_http_app_is_stateless_json() -> None:
    app = build_app(RecordedWorld(ROOT / "data" / "world"), ["mesh-tools:*"])
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://mesh-tools:8080"
        ) as http,
    ):
        health = await http.get("/healthz")
        assert health.json() == {"status": "ok"}
        transport = streamable_http_client("http://mesh-tools:8080/mcp", http_client=http)
        toolbox = McpToolbox(transport, mode="2026-07-28")
        async with toolbox.session() as session:
            outcome = await session.call("get_line_status", {"line_ids": ["R2N"]})
        assert outcome.ok
        assert outcome.data["lines"][0]["line_id"] == "R2N"
        refused = await http.post(
            "/mcp", json={}, headers={"Host": "evil.example", "Content-Type": "application/json"}
        )
        assert refused.status_code in {400, 403, 421}


def test_production_refuses_the_synthetic_recorded_world() -> None:
    with pytest.raises(ProductionGuardError, match="recorded"):
        app_from_env({})
    with pytest.raises(ProductionGuardError):
        app_from_env({"MESH_ENV": "production"})


@pytest.mark.anyio
async def test_local_app_from_env_serves_with_the_configured_hosts() -> None:
    app = app_from_env({"MESH_ENV": "local", "MESH_TOOLS_ALLOWED_HOSTS": "tools.test:*, "})
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://tools.test:8080"
        ) as http,
    ):
        assert (await http.get("/healthz")).json() == {"status": "ok"}
