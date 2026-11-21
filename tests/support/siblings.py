"""Fakes of the sibling projects, derived from their source (each part names the files).

- rodalies-pulse (P1): ``src/rodalies_pulse/api/main.py`` and its gold marts; the rows are the ones
  the real marts hold for the synthetic replay (sampled from a copy of its
  ``warehouse/rodalies_gold.duckdb`` with the API's own queries).
- pregunta-dades (P4): ``entrypoints/mcp/server.py`` (stateless JSON at /mcp), ``etag.py`` (the
  bearer token and an ``X-Tenant-Id`` equal to the token's tenant, else 401/403) and ``tools.py``
  (the answers of ``list_metrics`` and ``query_metric``).
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import httpx2
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.types import ASGIApp, Receive, Scope, Send

LINES: list[dict[str, Any]] = [
    {
        "line_id": "R1",
        "line_name": "Molins de Rei - Maçanet-Massanes (per Mataró)",
        "route_color_hex": "#7DBCEC",
        "corridor_type": "coastal",
        "operational_status": "DEGRADED",
        "punctuality_pct": 63.64,
        "avg_delay_minutes": 4.17,
        "p95_delay_seconds": 1107.8,
        "severe_incidents": 2,
        "weather_explained_share_pct": 48.01,
        "active_alert_text": "TMB L2 Badalona Pompeu Fabra: reforç de freqüència activat.",
        "last_update_ts": "2026-11-13 20:11:54+01",
    },
    {
        "line_id": "R7",
        "line_name": "Barcelona Fabra i Puig - Cerdanyola Universitat",
        "route_color_hex": "#B57CBB",
        "corridor_type": "urban",
        "operational_status": "OPERATIONAL",
        "punctuality_pct": 100,
        "avg_delay_minutes": 0,
        "p95_delay_seconds": 0,
        "severe_incidents": 0,
        "weather_explained_share_pct": 0,
        "active_alert_text": None,
        "last_update_ts": None,
    },
]
HOURS: list[dict[str, Any]] = [
    {
        "line_id": "R1",
        "observation_hour": f"2026-11-13 {hour:02d}:00:00+01",
        "time_band": "OFF_PEAK",
        "stop_events_count": 8,
        "punctuality_pct": 75.0 + hour,
        "avg_delay_minutes": 2.05,
        "p50_delay_seconds": 107.5,
        "p95_delay_seconds": 324.0,
        "severe_incident_count": 0,
    }
    for hour in range(20, 7, -1)  # newest first, as the API orders them
]
WEATHER: list[dict[str, Any]] = [
    {
        "line_id": "R3",
        "corridor_type": "single_track",
        "total_observations": 107,
        "adverse_weather_obs": 9,
        "calm_avg_delay_minutes": 3.707,
        "adverse_avg_delay_minutes": 15.496,
        "peak_precip_mm": 23.5,
        "peak_wind_gust_kmh": 58.9,
        "weather_attributed_delay_minutes": 106.1,
        "total_delay_minutes": 502.72,
        "weather_explained_share_pct": 21.11,
    }
]
ALERTS: list[dict[str, Any]] = [
    {
        "alert_id": "AVISO_525910",
        "provider": "RENFE_RODALIES",
        "line_id": "R4",
        "stop_id": "72209",
        "cause": "INFRASTRUCTURE",
        "severity": "WARNING",
        "description_text": "R4: Retards puntuals de 10 minuts a Sabadell Nord per incidència.",
        "detection_latency_seconds": 80.0,
        "within_5min_detection_sla": True,
        "active_start_ts": "2026-11-13 19:27:11+01",
    },
    {
        "alert_id": "SYN-R1-STORM",
        "provider": "RENFE_RODALIES",
        "line_id": "R1",
        "stop_id": None,
        "cause": "WEATHER",
        "severity": "SEVERE",
        "description_text": "R1: Demores de fins a 25 minuts per temporal marítim. " * 10,
        "detection_latency_seconds": 120.0,
        "within_5min_detection_sla": True,
        "active_start_ts": "2026-11-13 10:00:00+00",
    },
]


def fake_p1(
    *,
    lines: Any = None,
    alerts: Any = None,
    status: int = 200,
    mode: str = "replay",
    incidents_status: int = 200,
) -> Callable[[httpx.Request], httpx.Response]:
    """rodalies-pulse's routes: 503 for every gold route until the warehouse exists."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "ingestion_mode": mode})
        if status != 200:
            return httpx.Response(status, json={"detail": "Gold DuckDB warehouse not initialized"})
        if path == "/api/v1/lines/status":
            rows = LINES if lines is None else lines
            return httpx.Response(200, json={"count": len(rows), "lines": rows})
        if path == "/api/v1/lines/R1/punctuality":
            return httpx.Response(200, json={"line_id": "R1", "hours": HOURS})
        if path.endswith("/punctuality"):
            return httpx.Response(404, json={"detail": "Unknown Rodalies line"})
        if path == "/api/v1/weather-attribution":
            return httpx.Response(200, json={"attribution": WEATHER})
        if path == "/api/v1/incidents" and incidents_status != 200:
            return httpx.Response(incidents_status)
        if path == "/api/v1/incidents":
            rows = ALERTS if alerts is None else alerts
            return httpx.Response(200, json={"count": len(rows), "incidents": rows})
        return httpx.Response(404)

    return handle


TOKEN = "p4-demo-token-for-tests-only"  # the fake P4 accepts this one; never a real JWT
TENANT = "cat-transit-public"
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

METRICS: dict[str, Any] = {
    "catalog_version": "2026.11.1",
    "locale": "ca",
    "tenant_id": TENANT,
    "trace_id": "0af7651916cd43dd8448eb211c80319c",
    "count": 2,
    "metrics": [
        {
            "name": "rodalies_punctuality_pct",
            "domain": "punctuality",
            "title": "Puntualitat de Rodalies",
            "description": "Percentatge de circulacions a l'hora. " * 40,
            "unit": "percent",
            "allowed_dimensions": ["line_id", "comarca"] + [f"dim_{n}" for n in range(20)],
            "allowed_granularities": ["day", "month"],
            "bounds": {"min_value": 0, "max_value": 100},
        },
        {
            "name": "weather_delay_minutes",
            "domain": "weather_impact",
            "title": "Minuts de retard per meteorologia",
            "description": "…",
            "unit": "minutes",
            "allowed_dimensions": ["line_id"],
            "allowed_granularities": ["day"],
            "bounds": {"min_value": 0, "max_value": None},
        },
    ],
}


def query_answer(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "engine": "duckdb_parquet_semantic",
        "catalog_version": "2026.11.1",
        "cube": "punctuality",
        "dbt_model": "fct_line_daily_punctuality",
        "rls_regions_applied": ["all"],
        "compiled_sql": "SELECT line_id, avg(p) FROM gold.fct WHERE line_id = ? GROUP BY 1",
        "sql_parameters": ["R1"],
        "row_count": len(rows),
        "rows": rows,
        "latency_ms": 3.2,
        "governance_badge": "governed_metric",
        "tenant_id": TENANT,
        "locale": "ca",
        "trace_id": "0af7651916cd43dd8448eb211c80319c",
    }


def fake_p4(calls: list[dict[str, Any]]) -> MCPServer:
    server = MCPServer("pregunta-dades")

    @server.tool(annotations=READ_ONLY, structured_output=True)
    def list_metrics(domain: str | None = None, search: str | None = None) -> dict[str, Any]:
        calls.append({"tool": "list_metrics", "domain": domain, "search": search})
        return METRICS

    @server.tool(annotations=READ_ONLY, structured_output=True)
    def query_metric(
        metrics: list[str],
        dimensions: list[str] | None = None,
        granularity: str | None = None,
        filters: dict[str, str] | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        calls.append(
            {
                "tool": "query_metric",
                "metrics": metrics,
                "dimensions": dimensions,
                "granularity": granularity,
                "filters": filters,
                "limit": limit,
            }
        )
        if metrics == ["unknown_metric"]:
            raise ValueError("Metric not found")
        rows = [
            {
                "line_id": f"R{n}",
                "rodalies_punctuality_pct": 90.5 - n,
                "note": "x" * 500,
                "nested": {"a": 1},
                **{f"extra_{k}": k for k in range(20)},
            }
            for n in range(30)
        ]
        return query_answer(rows)

    return server


class Gate:
    """P4's gateway rules: the bearer token, then X-Tenant-Id equal to the token's tenant."""

    def __init__(self, app: ASGIApp, seen: list[dict[str, str]]) -> None:
        self._app = app
        self._seen = seen

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {key.decode(): value.decode() for key, value in scope["headers"]}
            self._seen.append(headers)
            status = 0
            if headers.get("authorization") != f"Bearer {TOKEN}":
                status = 401
            elif headers.get("x-tenant-id", TENANT) != TENANT:
                status = 403
            if status:
                await send({"type": "http.response.start", "status": status, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await self._app(scope, receive, send)


@asynccontextmanager
async def p4(
    calls: list[dict[str, Any]], seen: list[dict[str, str]]
) -> AsyncIterator[httpx2.ASGITransport]:
    app = fake_p4(calls).streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=["p4.test:*", "p4.test"]
        ),
    )
    async with app.router.lifespan_context(app):
        yield httpx2.ASGITransport(app=Gate(app, seen))
