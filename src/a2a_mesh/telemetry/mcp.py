"""``execute_tool <tool>`` on the MCP server, inside the ``mcp`` SDK's own span.

The SDK (2.3) already continues the caller's trace from ``params._meta.traceparent`` (SEP-414) and
opens ``tools/call <tool>``; this middleware runs inside it and adds the GenAI ``execute_tool`` span
the client side also opens, so both ends of a tool call read the same way in a trace.
"""

import re
from typing import Any, Final

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

from a2a_mesh.telemetry.spans import execute_tool

__all__ = ["ToolSpans"]

_TOOL: Final = re.compile(r"[a-z0-9_]{1,64}")


class ToolSpans:
    """MCP server middleware: one ``execute_tool`` span per ``tools/call``."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        name = ctx.params.get("name") if ctx.method == "tools/call" and ctx.params else None
        if not isinstance(name, str):
            return await call_next(ctx)
        # The name comes from the caller: anything but a tool-shaped name is not echoed.
        with execute_tool(name if _TOOL.fullmatch(name) else "unknown"):
            return await call_next(ctx)
