import json
import shutil
from pathlib import Path

import pytest

from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.tools.world import MAX_INCIDENTS, RecordedWorld, default_world_dir

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def world() -> RecordedWorld:
    return RecordedWorld(ROOT / "data" / "world")


def test_default_world_dir_is_the_repository_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MESH_WORLD_DIR", raising=False)
    assert default_world_dir() == ROOT / "data" / "world"
    monkeypatch.setenv("MESH_WORLD_DIR", "/srv/world")
    assert default_world_dir() == Path("/srv/world")


def test_line_status_covers_known_and_unknown_lines(world: RecordedWorld) -> None:
    answer = world.line_status(["R1", "RL4"])
    r1, rl4 = answer["lines"]
    assert answer["as_of"] == world.as_of
    assert r1["known"] is True
    assert r1["status"] in {"normal", "degraded", "disrupted"}
    assert 0 <= r1["punctuality_pct"] <= 100
    assert r1["active_alerts"] >= 1
    assert rl4 == {"line_id": "RL4", "known": False, "active_alerts": 3}


def test_punctuality_returns_the_last_hours(world: RecordedWorld) -> None:
    answer = world.line_punctuality("R2N", 3)
    assert answer["known"] is True
    assert len(answer["hours"]) == 3
    assert answer["hours"] == sorted(answer["hours"], key=lambda hour: hour["hour"])
    assert world.line_punctuality("X9", 3) == {
        "as_of": world.as_of,
        "line_id": "X9",
        "known": False,
        "hours": [],
    }


def test_weather_is_grouped_by_station(world: RecordedWorld) -> None:
    answer = world.weather(["R1", "R2N", "nope"])
    stations = {station["station_id"]: station for station in answer["stations"]}
    assert stations["0252D"]["lines"] == ["R1", "R2N"]
    assert stations["0076"]["lines"] == ["R2N"]
    assert {"max_gust_kmh_3h", "precip_mm_3h", "observed_at"} <= set(stations["0252D"])


def test_active_incidents_filter_bound_and_summarise(world: RecordedWorld) -> None:
    everything = world.active_incidents(None)
    assert everything["total"] > MAX_INCIDENTS - 1
    assert len(everything["incidents"]) <= MAX_INCIDENTS
    r7 = world.active_incidents(["R7"])["incidents"]
    assert "AVISO_521806" in [incident["incident_id"] for incident in r7]
    assert all(len(incident["summary"]) <= 280 for incident in everything["incidents"])
    dates = [incident["detected_at"] for incident in everything["incidents"]]
    assert dates == sorted(dates, reverse=True)


def test_similar_tickets_are_empty_until_pr_11(world: RecordedWorld) -> None:
    answer = world.similar_tickets("signal fault", ["R1"])
    assert answer["tickets"] == []
    assert "products and orders" in answer["note"]


def test_committed_snapshot_incidents_are_valid_and_cite_real_alerts() -> None:
    incidents = json.loads((ROOT / "data/world/world.json").read_text())["incidents"]
    real = [incident for incident in incidents if incident["source"] == "renfe-gtfs-rt"]
    assert len(real) >= 4
    assert all({"ca", "es"} <= set(incident["description"]) for incident in real)
    for incident in incidents:
        validate("incident.v1", incident)


def test_a_snapshot_with_an_invalid_incident_is_refused(tmp_path: Path) -> None:
    shutil.copy(ROOT / "data/world/world.json", tmp_path / "world.json")
    document = json.loads((tmp_path / "world.json").read_text())
    document["incidents"][0]["cause"] = "ALIENS"
    (tmp_path / "world.json").write_text(json.dumps(document))
    with pytest.raises(ContractError):
        RecordedWorld(tmp_path)
