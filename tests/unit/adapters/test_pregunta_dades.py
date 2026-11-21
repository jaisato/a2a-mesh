"""The P4 adapter against the in-process fake pregunta-dades of ``tests.support.siblings``."""

from pathlib import Path
from typing import Any

import pytest

from a2a_mesh.adapters.pregunta_dades import (
    P4Unavailable,
    PreguntaDades,
    StaticTokenFile,
    summarise_metrics,
    summarise_query,
)
from tests.support.siblings import TENANT, TOKEN, p4


def token_file(tmp_path: Path, token: str = TOKEN) -> StaticTokenFile:
    path = tmp_path / "p4-token"
    path.write_text(token + "\n", encoding="ascii")
    return StaticTokenFile(path)


@pytest.mark.anyio
async def test_list_metrics_sends_the_headers_and_summarises(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    seen: list[dict[str, str]] = []
    async with p4(calls, seen) as transport:
        client = PreguntaDades(
            "http://p4.test:8080/mcp", TENANT, token_file(tmp_path), transport=transport
        )
        answer = await client.list_metrics(domain="punctuality", search=None)
    assert calls == [{"tool": "list_metrics", "domain": "punctuality", "search": None}]
    assert all(h["authorization"] == f"Bearer {TOKEN}" for h in seen)
    assert all(h["x-tenant-id"] == TENANT for h in seen)
    assert all(h["mcp-protocol-version"] == "2026-07-28" for h in seen)
    first = answer["metrics"][0]
    assert answer["source"] == "pregunta-dades"
    assert answer["count"] == 2
    assert first == {
        "name": "rodalies_punctuality_pct",
        "domain": "punctuality",
        "title": "Puntualitat de Rodalies",
        "unit": "percent",
        "dimensions": ["line_id", "comarca"] + [f"dim_{n}" for n in range(8)],
        "granularities": ["day", "month"],
    }
    assert "description" not in first
    assert "trace_id" not in answer


@pytest.mark.anyio
async def test_query_metric_drops_the_sql_and_bounds_rows(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    async with p4(calls, []) as transport:
        client = PreguntaDades(
            "http://p4.test:8080/mcp", TENANT, token_file(tmp_path), transport=transport
        )
        answer = await client.query_metric(
            metrics=["rodalies_punctuality_pct"],
            dimensions=["line_id"],
            granularity="day",
            filters={"line_id": "R1"},
            limit=50,
        )
        bare = await client.query_metric(
            metrics=["rodalies_punctuality_pct"],
            dimensions=[],
            granularity=None,
            filters={},
            limit=5,
        )
    assert calls[0] == {
        "tool": "query_metric",
        "metrics": ["rodalies_punctuality_pct"],
        "dimensions": ["line_id"],
        "granularity": "day",
        "filters": {"line_id": "R1"},
        "limit": 50,
    }
    assert calls[1]["dimensions"] is None
    assert calls[1]["filters"] is None
    assert bare["row_count"] == 30
    assert answer["row_count"] == 30
    assert len(answer["rows"]) == 20
    row = answer["rows"][0]
    assert len(row) == 12
    assert row["line_id"] == "R0"
    assert row["rodalies_punctuality_pct"] == 90.5
    assert len(row["note"]) == 80
    assert row["nested"] is None
    assert "SELECT" not in str(answer)
    assert "trace_id" not in answer


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tenant", "token", "reason"),
    [
        (TENANT, "wrong.token.value", "token_rejected"),  # 401
        ("other-tenant", TOKEN, "token_rejected"),  # 403
        (TENANT, "not a token", "token_unavailable"),
    ],
)
async def test_refusals_are_typed_errors(
    tmp_path: Path, tenant: str, token: str, reason: str
) -> None:
    async with p4([], []) as transport:
        client = PreguntaDades(
            "http://p4.test:8080/mcp", tenant, token_file(tmp_path, token), transport=transport
        )
        with pytest.raises(P4Unavailable) as raised:
            await client.list_metrics(domain=None, search=None)
    assert raised.value.reason == reason
    assert TOKEN not in str(raised.value)


@pytest.mark.anyio
async def test_an_oversized_answer_is_cut_off(tmp_path: Path) -> None:
    async with p4([], []) as transport:
        small = PreguntaDades(
            "http://p4.test:8080/mcp",
            TENANT,
            token_file(tmp_path),
            transport=transport,
            max_answer_bytes=4096,  # the 30 fake rows of query_metric are far bigger
        )
        with pytest.raises(P4Unavailable) as raised:
            await small.query_metric(
                metrics=["rodalies_punctuality_pct"],
                dimensions=[],
                granularity=None,
                filters={},
                limit=50,
            )
    assert raised.value.reason == "response_too_large"


@pytest.mark.anyio
async def test_an_absent_p4_is_unreachable(tmp_path: Path) -> None:
    client = PreguntaDades("http://127.0.0.1:1/mcp", TENANT, token_file(tmp_path))
    with pytest.raises(P4Unavailable) as raised:
        await client.list_metrics(domain=None, search=None)
    assert raised.value.reason == "unreachable"


@pytest.mark.anyio
async def test_a_tool_error_is_typed(tmp_path: Path) -> None:
    async with p4([], []) as transport:
        client = PreguntaDades(
            "http://p4.test:8080/mcp", TENANT, token_file(tmp_path), transport=transport
        )
        with pytest.raises(P4Unavailable, match="tool_error"):
            await client.query_metric(
                metrics=["unknown_metric"], dimensions=[], granularity=None, filters={}, limit=1
            )


@pytest.mark.anyio
async def test_a_missing_token_file_is_typed(tmp_path: Path) -> None:
    with pytest.raises(P4Unavailable, match="token_unavailable"):
        await StaticTokenFile(tmp_path / "absent").token()


@pytest.mark.parametrize(
    ("url", "tenant"),
    [
        ("ftp://p4.test/mcp", TENANT),
        ("http://u:p@p4.test/mcp", TENANT),
        ("http://p4.test/mcp?x=1", TENANT),
        ("http://p4.test/mcp", "tenant with spaces"),
    ],
)
def test_the_configuration_is_checked(tmp_path: Path, url: str, tenant: str) -> None:
    with pytest.raises(ValueError, match="MESH_P4"):
        PreguntaDades(url, tenant, token_file(tmp_path))


def test_summaries_survive_odd_answers() -> None:
    assert summarise_metrics({"metrics": "nope"}) == {
        "source": "pregunta-dades",
        "count": 0,
        "metrics": [],
    }
    odd = summarise_metrics({"metrics": [{"name": 7, "allowed_dimensions": "x"}, "x"]})
    assert odd["metrics"] == [
        {
            "name": None,
            "domain": None,
            "title": None,
            "unit": None,
            "dimensions": [],
            "granularities": [],
        }
    ]
    assert summarise_query({"rows": "nope", "row_count": True}, ["m"]) == {
        "source": "pregunta-dades",
        "metrics": ["m"],
        "row_count": 0,
        "rows": [],
    }
