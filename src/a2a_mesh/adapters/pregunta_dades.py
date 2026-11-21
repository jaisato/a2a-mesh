"""pregunta-dades (P4) over MCP 2026-07-28: governed metrics as extra read-only tools.

Derived from pregunta-dades ``src/pregunta_dades/entrypoints/mcp/server.py`` (stateless
streamable HTTP with JSON answers at ``POST /mcp``, an OAuth 2.1 resource server that requires an
RS256 bearer with scope ``metrics:read``), ``entrypoints/mcp/etag.py`` (``X-Tenant-Id`` must equal
the token's ``tenant_id``, or 403) and ``entrypoints/mcp/tools.py`` (``list_metrics`` and
``query_metric``: their input schemas, some arguments mirrored into ``Mcp-Param-*`` headers through
``x-mcp-header``, and their structured answers). Each call opens one stateless connection, lists
the tools (which is how the ``mcp`` client learns the header mirrors) and calls one.

Answers are summarised before they reach the LLM: the compiled SQL, parameters, trace ids and
long texts are dropped, and lists, rows and strings are cut. Every failure is a ``P4Unavailable``
with a fixed reason code. The bearer token comes from a ``TokenSource``: a file today; PR 9 adds
Keycloak client credentials behind the same protocol.
"""

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Protocol, cast

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from opentelemetry import propagate

from a2a_mesh.adapters.mcp_client import MCP_PROTOCOL
from a2a_mesh.security import OAuth2TokenError

__all__ = [
    "P4_CLIENT_ID_ENV",
    "P4_CLIENT_SECRET_ENV",
    "P4_SCOPE_ENV",
    "P4_TENANT_ENV",
    "P4_TOKEN_FILE_ENV",
    "P4_TOKEN_SOURCE_ENV",
    "P4_TOKEN_URL_ENV",
    "P4_URL_ENV",
    "SOURCE",
    "P4Unavailable",
    "PreguntaDades",
    "StaticTokenFile",
    "TokenSource",
    "summarise_metrics",
    "summarise_query",
]

P4_URL_ENV: Final = "MESH_P4_URL"
P4_TENANT_ENV: Final = "MESH_P4_TENANT_ID"
P4_TOKEN_SOURCE_ENV: Final = "MESH_P4_TOKEN_SOURCE"  # noqa: S105 - a variable name
P4_TOKEN_FILE_ENV: Final = "MESH_P4_TOKEN_FILE"  # noqa: S105 - a variable name
P4_TOKEN_URL_ENV: Final = "MESH_P4_TOKEN_URL"  # noqa: S105 - a variable name
P4_CLIENT_ID_ENV: Final = "MESH_P4_CLIENT_ID"
P4_CLIENT_SECRET_ENV: Final = "MESH_P4_CLIENT_SECRET"  # noqa: S105 - a variable name
P4_SCOPE_ENV: Final = "MESH_P4_SCOPE"
SOURCE: Final = "pregunta-dades"
_TIMEOUT_SECONDS: Final = 10.0
# One P4 answer is a catalog page or at most 500 rows (its own limit): a few hundred KiB at most.
MAX_ANSWER_BYTES: Final = 1024 * 1024
_MAX_METRICS: Final = 25
_MAX_ROWS: Final = 20
_MAX_FIELDS: Final = 12
_MAX_LIST: Final = 10
_TEXT_CHARS: Final = 120
_VALUE_CHARS: Final = 80
_TOKEN: Final = re.compile(r"^[A-Za-z0-9._~+/=-]{1,8192}$")
_TENANT: Final = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


class P4Unavailable(Exception):  # noqa: N818 - named like the other adapters' errors
    """P4 gave no usable answer; ``reason`` is a fixed code, safe to show, never P4's text."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"pregunta-dades unavailable: {reason}")


class _Capped(httpx2.AsyncByteStream):
    def __init__(self, inner: httpx2.AsyncByteStream, guard: "_Guard") -> None:
        self._inner = inner
        self._guard = guard

    async def __aiter__(self) -> AsyncIterator[bytes]:
        read = 0
        async for chunk in self._inner:
            read += len(chunk)
            if read > self._guard.limit:
                self._guard.too_large = True
                raise P4Unavailable("response_too_large")
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Guard(httpx2.AsyncBaseTransport):
    """Caps every answer's bytes and remembers a 401 or 403, so a refusal is named as such."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, limit: int) -> None:
        self._inner = inner
        self.limit = limit
        self.too_large = False
        self.rejected = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        propagate.inject(request.headers)
        response = await self._inner.handle_async_request(request)
        if response.status_code in {401, 403}:
            self.rejected = True
        stream = cast("httpx2.AsyncByteStream", response.stream)
        return httpx2.Response(
            response.status_code,
            headers=response.headers,
            stream=_Capped(stream, self),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class TokenSource(Protocol):
    """Where the bearer token for P4 comes from (PR 9: Keycloak client credentials)."""

    async def token(self) -> str: ...


class StaticTokenFile:
    """A token kept in a file and read on every call, so a renewed one is picked up."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def token(self) -> str:
        try:
            token = self._path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise P4Unavailable("token_unavailable") from error
        if not _TOKEN.match(token):
            raise P4Unavailable("token_unavailable")
        return token


def _text(value: Any, limit: int = _TEXT_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _names(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    return [name for item in items[:_MAX_LIST] if (name := _text(item, 64)) is not None]


def _scalar(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    return _text(value, _VALUE_CHARS)  # nested values become None: nothing unbounded passes


def summarise_metrics(answer: Mapping[str, Any]) -> dict[str, Any]:
    """``list_metrics``: name, domain, title, unit, dimensions and granularities, at most 25."""
    metrics = answer.get("metrics")
    rows = [item for item in metrics if isinstance(item, dict)] if isinstance(metrics, list) else []
    return {
        "source": SOURCE,
        "count": len(rows),
        "metrics": [
            {
                "name": _text(item.get("name"), 64),
                "domain": _text(item.get("domain"), 64),
                "title": _text(item.get("title")),
                "unit": _text(item.get("unit"), 32),
                "dimensions": _names(item.get("allowed_dimensions")),
                "granularities": _names(item.get("allowed_granularities")),
            }
            for item in rows[:_MAX_METRICS]
        ],
    }


def summarise_query(answer: Mapping[str, Any], metrics: Sequence[str]) -> dict[str, Any]:
    """``query_metric``: the row count and the first 20 rows, 12 scalar fields each."""
    raw = answer.get("rows")
    rows = [row for row in raw if isinstance(row, dict)] if isinstance(raw, list) else []
    count = answer.get("row_count")
    return {
        "source": SOURCE,
        "metrics": list(metrics),
        "row_count": count if isinstance(count, int) and not isinstance(count, bool) else len(rows),
        "rows": [
            {str(key)[:64]: _scalar(value) for key, value in list(row.items())[:_MAX_FIELDS]}
            for row in rows[:_MAX_ROWS]
        ],
    }


class PreguntaDades:
    """A stateless MCP client for P4 with the bearer token and ``X-Tenant-Id`` on every request."""

    def __init__(
        self,
        url: str,
        tenant_id: str,
        tokens: TokenSource,
        *,
        timeout_seconds: float = _TIMEOUT_SECONDS,
        transport: httpx2.AsyncBaseTransport | None = None,
        max_answer_bytes: int = MAX_ANSWER_BYTES,
    ) -> None:
        parts = httpx2.URL(url)
        if parts.scheme not in {"http", "https"} or not parts.host or parts.query or parts.userinfo:
            raise ValueError(f"{P4_URL_ENV} must be an http(s) URL without query or credentials")
        if not _TENANT.match(tenant_id):
            raise ValueError(f"{P4_TENANT_ENV} must be the token's tenant_id")
        self._url = url
        self._tenant = tenant_id
        self._tokens = tokens
        self._timeout = timeout_seconds
        self._transport = transport
        self._max_answer_bytes = max_answer_bytes

    async def aclose(self) -> None:
        """Close the underlying token source when it owns an async HTTP client."""
        close = getattr(self._tokens, "aclose", None)
        if callable(close):
            await close()

    async def call(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """One tool call; the structured answer, or ``P4Unavailable``."""
        try:
            token = await self._tokens.token()
        except OAuth2TokenError:
            raise P4Unavailable("token_unavailable") from None
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": self._tenant}
        guard = _Guard(self._transport or httpx2.AsyncHTTPTransport(), self._max_answer_bytes)
        try:
            async with (
                httpx2.AsyncClient(
                    headers=headers,
                    timeout=self._timeout,
                    follow_redirects=False,
                    transport=guard,
                ) as http,
                Client(
                    streamable_http_client(self._url, http_client=http),
                    mode=MCP_PROTOCOL,
                    read_timeout_seconds=self._timeout,
                ) as client,
            ):
                await client.list_tools()  # teaches the client the x-mcp-header mirrors
                result = await client.call_tool(
                    name, dict(arguments), read_timeout_seconds=self._timeout
                )
        except Exception as error:
            reason = "token_rejected" if guard.rejected else "unreachable"
            raise P4Unavailable("response_too_large" if guard.too_large else reason) from error
        if result.is_error or not isinstance(result.structured_content, dict):
            raise P4Unavailable("tool_error")
        return result.structured_content

    async def list_metrics(self, *, domain: str | None, search: str | None) -> dict[str, Any]:
        arguments = {key: value for key, value in (("domain", domain), ("search", search)) if value}
        return summarise_metrics(await self.call("list_metrics", arguments))

    async def query_metric(
        self,
        *,
        metrics: Sequence[str],
        dimensions: Sequence[str],
        granularity: str | None,
        filters: Mapping[str, str],
        limit: int,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"metrics": list(metrics), "limit": limit}
        if dimensions:
            arguments["dimensions"] = list(dimensions)
        if granularity:
            arguments["granularity"] = granularity
        if filters:
            arguments["filters"] = dict(filters)
        return summarise_query(await self.call("query_metric", arguments), metrics)
