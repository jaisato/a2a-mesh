"""The P1 adapter against the fake rodalies-pulse of ``tests.support.siblings``."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from a2a_mesh.adapters.rodalies import (
    MAX_INCIDENTS,
    RodaliesPulse,
    RodaliesPulseWorld,
    RodaliesUnavailable,
    max_age_from_env,
    to_incident,
)
from a2a_mesh.contracts import validate
from tests.support.siblings import ALERTS, LINES, fake_p1

NOW = datetime(2026, 11, 13, 20, 0, tzinfo=UTC)  # the replay's evening, as the alerts' dates


def world(handler: Callable[[httpx.Request], httpx.Response]) -> RodaliesPulseWorld:
    return RodaliesPulseWorld(
        RodaliesPulse("http://p1.test:8000/", transport=httpx.MockTransport(handler)),
        now=lambda: NOW,
    )


def test_line_status_maps_the_mart() -> None:
    answer = world(fake_p1()).line_status(["R1", "R7", "R99"])
    r1, r7, unknown = answer["lines"]
    assert answer["source"] == "rodalies-pulse"
    assert r1 == {
        "line_id": "R1",
        "known": True,
        "name": "Molins de Rei - Maçanet-Massanes (per Mataró)",
        "status": "degraded",
        "window_hours": 3,
        "punctuality_pct": 63.64,
        "avg_delay_minutes": 4.17,
        "severe_events": 2,
        "weather_explained_share_pct": 48.01,
        "last_update": "2026-11-13T19:11:54Z",
        "alert_on_record": True,
    }
    assert r7["status"] == "normal"
    assert r7["last_update"] is None
    assert r7["alert_on_record"] is False
    assert unknown == {"line_id": "R99", "known": False}
    assert "TMB" not in json.dumps(answer)  # the mart's alert text never rides along


def test_line_status_never_reads_the_incident_history() -> None:
    answer = world(fake_p1(incidents_status=500)).line_status(["R1"])
    assert answer["lines"][0]["status"] == "degraded"


def test_active_means_within_the_window() -> None:
    def at(minutes: int, alert_id: str) -> dict[str, Any]:
        stamp = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S+00")
        return dict(ALERTS[0], alert_id=alert_id, active_start_ts=stamp)

    alerts = [at(-2 * 24 * 60, "OLD"), at(-60, "HOUR"), at(3, "SKEW"), at(10, "FUTURE")]
    answer = world(fake_p1(alerts=alerts)).active_incidents(None)
    assert [incident["incident_id"] for incident in answer["incidents"]] == ["SKEW", "HOUR"]
    narrow = RodaliesPulseWorld(
        RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(alerts=alerts))),
        max_age=timedelta(minutes=30),
        now=lambda: NOW,
    )
    assert narrow.active_incidents(None)["total"] == 1


def test_max_age_from_env() -> None:
    assert max_age_from_env({}) == timedelta(hours=12)
    assert max_age_from_env({"MESH_RODALIES_MAX_AGE_MINUTES": "90"}) == timedelta(minutes=90)
    for raw in ("0", "10081", "soon", "-5"):
        with pytest.raises(ValueError, match="MESH_RODALIES_MAX_AGE_MINUTES"):
            max_age_from_env({"MESH_RODALIES_MAX_AGE_MINUTES": raw})


def test_punctuality_is_the_last_hours_in_order() -> None:
    answer = world(fake_p1()).line_punctuality("R1", 3)
    assert [hour["hour"] for hour in answer["hours"]] == [
        "2026-11-13T17:00:00Z",
        "2026-11-13T18:00:00Z",
        "2026-11-13T19:00:00Z",
    ]
    assert answer["hours"][-1] == {
        "hour": "2026-11-13T19:00:00Z",
        "punctuality_pct": 95.0,
        "avg_delay_minutes": 2.05,
        "severe_events": 0,
        "stop_events": 8,
    }
    assert world(fake_p1()).line_punctuality("R99", 6) | {"as_of": None} == {
        "as_of": None,
        "line_id": "R99",
        "known": False,
        "hours": [],
    }


def test_weather_is_per_line_attribution() -> None:
    answer = world(fake_p1()).weather(["R3", "R1"])
    assert answer["lines"] == [
        {
            "line_id": "R3",
            "peak_precip_mm": 23.5,
            "peak_wind_gust_kmh": 58.9,
            "adverse_weather_observations": 9,
            "observations": 107,
            "weather_attributed_delay_minutes": 106.1,
            "weather_explained_share_pct": 21.11,
        }
    ]


def test_active_incidents_are_bounded_and_newest_first() -> None:
    many = [
        dict(ALERTS[0], alert_id=f"AVISO_{n}", active_start_ts=f"2026-11-13 10:{n:02d}:00+00")
        for n in range(MAX_INCIDENTS + 5)
    ]
    answer = world(fake_p1(alerts=many)).active_incidents(None)
    assert answer["total"] == MAX_INCIDENTS + 5
    assert len(answer["incidents"]) == MAX_INCIDENTS
    assert answer["incidents"][0]["incident_id"] == f"AVISO_{MAX_INCIDENTS + 4}"
    storm = world(fake_p1()).active_incidents(["R1"])
    assert storm["total"] == 1
    assert storm["incidents"][0]["cause"] == "WEATHER"
    assert len(storm["incidents"][0]["summary"]) <= 280


def test_to_incident_maps_an_alert_to_the_contract() -> None:
    incident = to_incident(ALERTS[0])
    assert incident == {
        "incident_id": "AVISO_525910",
        "source": "rodalies-pulse",
        "detected_at": "2026-11-13T18:27:11Z",
        "lines": ["R4"],
        "stops": ["72209"],
        "cause": "TECHNICAL_PROBLEM",
        "effect": "UNKNOWN_EFFECT",
        "severity": "WARNING",
        "description": {"ca": ALERTS[0]["description_text"]},
    }
    validate("incident.v1", incident)


@pytest.mark.parametrize(
    ("change", "field", "expected"),
    [
        ({"cause": "WEATHER"}, "cause", "WEATHER"),
        ({"cause": "STRIKE"}, "cause", "STRIKE"),
        ({"cause": "ACCIDENT"}, "cause", "ACCIDENT"),
        ({"cause": "OTHER_CAUSE"}, "cause", "OTHER_CAUSE"),
        ({"cause": "ALIENS"}, "cause", "UNKNOWN_CAUSE"),
        ({"severity": "SEVERE"}, "severity", "SEVERE"),
        ({"severity": "INFO"}, "severity", "INFO"),
        ({"severity": "CRITICAL"}, "severity", "UNKNOWN_SEVERITY"),
        ({"active_start_ts": "2026-11-13 10:00:00"}, "detected_at", "2026-11-13T10:00:00Z"),
        ({"stop_id": "bad stop!"}, "stops", None),
        ({"description_text": "x" * 3000}, "description", {"ca": "x" * 2000}),
    ],
)
def test_to_incident_mapping_rules(change: dict[str, Any], field: str, expected: Any) -> None:
    incident = to_incident(dict(ALERTS[0], **change))
    assert incident is not None
    assert incident.get(field) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"alert_id": "AVISO 1"},
        {"alert_id": "x" * 65},
        {"line_id": "R1;DROP"},
        {"description_text": "   "},
        {"active_start_ts": "yesterday"},
        {"active_start_ts": "1850-01-01 00:00:00+00"},
    ],
)
def test_alerts_the_contract_cannot_hold_are_skipped(change: dict[str, Any]) -> None:
    assert to_incident(dict(ALERTS[0], **change)) is None
    assert world(fake_p1(alerts=[dict(ALERTS[0], **change)])).active_incidents(None)["total"] == 0


@pytest.mark.parametrize("change", [{"severity": 3}, {"alert_id": None}, {"line_id": ["R1"]}])
def test_alerts_of_the_wrong_shape_fail_the_whole_answer(change: dict[str, Any]) -> None:
    assert to_incident(dict(ALERTS[0], **change)) is None
    with pytest.raises(RodaliesUnavailable, match="malformed_response"):
        world(fake_p1(alerts=[dict(ALERTS[0], **change)])).active_incidents(None)


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (fake_p1(status=503), "gold_not_ready"),
        (fake_p1(status=500), "unexpected_status"),
        (
            lambda _r: httpx.Response(307, headers={"Location": "http://evil.test/"}),
            "unexpected_status",
        ),
        (lambda _r: httpx.Response(200, content=b"<html>"), "malformed_response"),
        (fake_p1(lines=[dict(LINES[0], operational_status="ON_FIRE")]), "malformed_response"),
        (fake_p1(lines=[dict(LINES[0], punctuality_pct="63")]), "malformed_response"),
        (fake_p1(lines=[dict(LINES[0], line_name="x" * 201)]), "malformed_response"),
        (fake_p1(lines=[LINES[0]] * 65), "malformed_response"),
        (fake_p1(lines=[dict(LINES[0], last_update_ts="soon")]), "malformed_response"),
        (
            lambda _r: httpx.Response(200, content=b" " * (4 * 1024 * 1024 + 1)),
            "response_too_large",
        ),
    ],
)
def test_unexpected_answers_are_typed_errors(
    handler: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    with pytest.raises(RodaliesUnavailable) as raised:
        world(handler).line_status(["R1"])
    assert raised.value.reason == reason
    assert "evil" not in str(raised.value)


def test_transport_failures_are_unreachable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(RodaliesUnavailable) as raised:
        world(refuse).active_incidents(None)
    assert raised.value.reason == "unreachable"
    with pytest.raises(RodaliesUnavailable):
        world(fake_p1(status=503)).line_punctuality("R1", 6)


def test_health_reports_the_ingestion_mode() -> None:
    client = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(mode="live")))
    assert client.ingestion_mode() == "live"
    assert [incident["incident_id"] for incident in client.incidents()] == [
        "AVISO_525910",
        "SYN-R1-STORM",
    ]
    client.close()


@pytest.mark.parametrize(
    "url",
    ["ftp://p1.test", "http://p1.test/?x=1", "http://u:p@p1.test", "http://p1.test/#f", "p1"],
)
def test_the_url_is_checked(url: str) -> None:
    with pytest.raises(ValueError, match="MESH_RODALIES_URL"):
        RodaliesPulse(url)


def test_similar_tickets_says_why_it_is_empty() -> None:
    answer = world(fake_p1()).similar_tickets("avaria", ["R1"])
    assert answer["tickets"] == []
    assert "products and orders" in answer["note"]
