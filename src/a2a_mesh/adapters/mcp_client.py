"""MCP client adapter for the diagnosis graph, on the official ``mcp`` 2.3 client.

``langchain-mcp-adapters`` is not used: the graph needs only "list read-only tools" and "call one
with a timeout", and binding plain OpenAI-format tool definitions to the chat model avoids another
dependency that would have to track mcp 2.x and the stateless 2026-07-28 protocol. A URL target is
spoken to as 2026-07-28 (no initialize handshake, no session); tests pass an in-process server.
"""

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

from mcp import Client
from mcp.types import CallToolResult, TextContent

from a2a_mesh.telemetry.spans import execute_tool, fail

__all__ = ["MCP_PROTOCOL", "McpSession", "McpToolbox", "ToolOutcome", "ToolSpec", "compact"]

MCP_PROTOCOL: Final = "2026-07-28"
_ERROR_CHARS: Final = 300


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]

    def as_openai_tool(self) -> dict[str, Any]:
        """The definition ``bind_tools`` accepts for an OpenAI-compatible model."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.input_schema),
            },
        }


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    ok: bool
    data: dict[str, Any]


def _outcome(result: CallToolResult) -> ToolOutcome:
    if not result.is_error and isinstance(result.structured_content, dict):
        return ToolOutcome(True, result.structured_content)
    text = " ".join(part.text for part in result.content if isinstance(part, TextContent))
    return ToolOutcome(False, {"error": text[:_ERROR_CHARS] or "tool error"})


class McpSession:
    """One connection's worth of tool calls (stateless on the wire)."""

    def __init__(self, client: Client, timeout_seconds: float) -> None:
        self._client = client
        self._timeout = timeout_seconds

    async def read_only_tools(self) -> list[ToolSpec]:
        """Tools the server marks read-only; anything else is never offered to the model."""
        listing = await self._client.list_tools()
        return [
            ToolSpec(tool.name, tool.description or "", tool.input_schema)
            for tool in listing.tools
            if tool.annotations is not None and tool.annotations.read_only_hint is True
        ]

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        # The SDK's client span inside this one carries the W3C context in params._meta.
        with execute_tool(name) as span:
            try:
                result = await self._client.call_tool(
                    name, dict(arguments), read_timeout_seconds=self._timeout
                )
            except Exception as error:  # noqa: BLE001 - a tool failure is an outcome, not a crash
                fail(span, type(error).__name__)
                return ToolOutcome(False, {"error": f"{name} unavailable: {type(error).__name__}"})
            outcome = _outcome(result)
            if not outcome.ok:
                fail(span, "tool_error")
            return outcome


class McpToolbox:
    """Opens sessions to mesh-tools: a URL (2026-07-28) or an in-process server in tests."""

    def __init__(
        self, target: Any, *, timeout_seconds: float = 10.0, mode: str | None = None
    ) -> None:
        self._target = target
        self._timeout = timeout_seconds
        self._mode = mode or (MCP_PROTOCOL if isinstance(target, str) else "auto")

    @asynccontextmanager
    async def session(self) -> AsyncIterator[McpSession]:
        async with Client(
            self._target, mode=self._mode, read_timeout_seconds=self._timeout
        ) as client:
            yield McpSession(client, self._timeout)


def compact(data: Mapping[str, Any]) -> str:
    """Tool output as compact JSON text for a prompt or a ToolMessage."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
