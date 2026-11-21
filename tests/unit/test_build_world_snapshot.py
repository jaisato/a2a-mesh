import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from google.transit import gtfs_realtime_pb2

from a2a_mesh.contracts import validate

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_world_snapshot", ROOT / "scripts" / "build-world-snapshot.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_renfe_tags_catalan_as_spanish_twice(script: ModuleType) -> None:
    assert script.descriptions([("es", "Retrasos"), ("es", "Retards")]) == {
        "es": "Retrasos",
        "ca": "Retards",
    }
    assert script.descriptions([("en", "Delays"), ("ca", " ")]) == {"en": "Delays"}
    assert script.descriptions([("fr", "Retards"), ("es", "Retrasos")]) == {"es": "Retrasos"}


def _feed(path: Path) -> None:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    for entity_id, routes in (
        ("AVISO_1", ["51T0001R1", "10T0001C1"]),
        ("AVISO_1", ["51T0003R2N"]),  # Renfe splits one alert over several entities
        ("AVISO_2", ["10T0001C1"]),  # Madrid: not Rodalies
    ):
        entity = feed.entity.add()
        entity.id = entity_id
        entity.alert.active_period.add().start = 1794504720
        for route in routes:
            entity.alert.informed_entity.add().route_id = route
        for text in ("Retrasos en la línea", "Retards a la línia"):
            translation = entity.alert.description_text.translation.add()
            translation.language, translation.text = "es", text
    path.write_bytes(feed.SerializeToString())


def test_renfe_alerts_merge_by_id_and_keep_only_rodalies(
    script: ModuleType, tmp_path: Path
) -> None:
    _feed(tmp_path / "alerts.pb")
    incidents: list[dict[str, Any]] = script.renfe_incidents(tmp_path / "alerts.pb")
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident["incident_id"] == "AVISO_1"
    assert incident["lines"] == ["R1", "R2N"]
    assert incident["detected_at"] == "2026-11-12T17:32:00Z"
    assert (incident["cause"], incident["effect"], incident["severity"]) == (
        "UNKNOWN_CAUSE",
        "UNKNOWN_EFFECT",
        "UNKNOWN_SEVERITY",
    )
    validate("incident.v1", incident)


def test_replay_alerts_map_causes_and_skip_other_operators(
    script: ModuleType, tmp_path: Path
) -> None:
    rows = [
        {"alert_id": "A1", "provider": "RENFE_RODALIES", "route_id": "R4", "stop_id": "72209",
         "cause": "INFRASTRUCTURE", "severity": "WARNING", "description_text": "R4: retards",
         "active_period_start": "2026-11-13T18:28:49Z"},
        {"alert_id": "T1", "provider": "TMB_ITRANSIT", "route_id": "R1", "stop_id": "79004",
         "cause": "WEATHER", "severity": "INFO", "description_text": "metro",
         "active_period_start": "2026-11-13T13:25:00Z"},
    ]  # fmt: skip
    path = tmp_path / "alerts.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    [incident] = script.replay_incidents(path)
    assert (incident["incident_id"], incident["cause"], incident["source"], incident["lines"]) == (
        "SYN-A1",
        "TECHNICAL_PROBLEM",
        "rodalies-pulse",
        ["R4"],
    )
    validate("incident.v1", incident)


@pytest.mark.parametrize(
    ("delays", "severities", "status"),
    [
        ([0] * 10, set(), "normal"),
        ([0] * 10, {"WARNING"}, "degraded"),
        ([0] * 7 + [400] * 3, set(), "degraded"),
        ([0] * 5 + [400] * 5, set(), "disrupted"),
        ([0] * 7 + [900] * 3, set(), "disrupted"),
    ],
)
def test_line_status_follows_the_rodalies_pulse_rules(
    script: ModuleType, delays: list[int], severities: set[str], status: str
) -> None:
    events = [
        {"hour": "2026-11-13T19:00:00Z", "delay": d, "on_time": d <= 180, "severe": d >= 900}
        for d in delays
    ]
    assert script.line_status(events, severities)["status"] == status


def test_committed_scenarios_are_valid_and_cover_the_required_kinds() -> None:
    scenarios = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "evals" / "scenarios").glob("*.json"))
    ]
    assert len(scenarios) == 40
    for scenario in scenarios:
        validate("scenario.v1", scenario)
    sources = [scenario["incident"]["source"] for scenario in scenarios]
    assert sources.count("renfe-gtfs-rt") >= 2
    assert any("rain" in scenario["id"] for scenario in scenarios)
    assert any("injection" in scenario["id"] for scenario in scenarios)
    assert any("low-information" in scenario["id"] for scenario in scenarios)
