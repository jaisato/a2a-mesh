"""What the mesh-tools answer from: a ``WorldProvider`` port and the recorded snapshot behind it.

``RecordedWorld`` reads ``data/world/world.json`` (built by ``scripts/build-world-snapshot.py``
from real Renfe GTFS-Realtime alerts plus rodalies-pulse's SYNTHETIC replay: line catalogue, trip
updates, weather and ``SYN-`` alerts; every answer built on the replay says so in ``source``).
PR 11 adds a live provider over rodalies-pulse's API (``/api/v1/lines/status``,
``/api/v1/incidents``) and P2 tickets behind the same port. Every answer
is bounded (list caps, text cuts) because it flows back into an LLM prompt.
"""

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, Protocol

from a2a_mesh.contracts import validate

__all__ = [
    "MAX_INCIDENTS",
    "WORLD_DIR_ENV",
    "RecordedWorld",
    "WorldProvider",
    "default_world_dir",
]

WORLD_DIR_ENV: Final = "MESH_WORLD_DIR"
SYNTHETIC_SOURCE: Final = "synthetic replay (rodalies-pulse), not live data"
MAX_INCIDENTS: Final = 10
_SUMMARY_CHARS: Final = 280
_RECENT_HOURS: Final = 3
_LANGUAGE_PREFERENCE: Final = ("ca", "es", "en")


class WorldProvider(Protocol):
    """Read-only questions the diagnosis graph may ask about the network."""

    def line_status(self, line_ids: Sequence[str]) -> dict[str, Any]: ...

    def line_punctuality(self, line_id: str, hours: int) -> dict[str, Any]: ...

    def weather(self, line_ids: Sequence[str]) -> dict[str, Any]: ...

    def active_incidents(self, line_ids: Sequence[str] | None) -> dict[str, Any]: ...

    def similar_tickets(self, text: str, line_ids: Sequence[str]) -> dict[str, Any]: ...


def default_world_dir() -> Path:
    configured = os.environ.get(WORLD_DIR_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "data" / "world"


def _summary(description: dict[str, str]) -> str:
    language = next(lang for lang in _LANGUAGE_PREFERENCE if lang in description)
    text = " ".join(description[language].split())
    return text if len(text) <= _SUMMARY_CHARS else text[: _SUMMARY_CHARS - 1] + "…"


class RecordedWorld:
    """The committed snapshot; incidents are checked against ``incident.v1`` when loaded."""

    def __init__(self, directory: Path | None = None) -> None:
        source = (directory or default_world_dir()) / "world.json"
        self._world: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
        for incident in self._world["incidents"]:
            validate("incident.v1", incident)
        self.as_of: str = self._world["as_of"]

    def _line(self, line_id: str) -> dict[str, Any] | None:
        line: dict[str, Any] | None = self._world["lines"].get(line_id)
        return line

    def _alerts(self, line_id: str) -> int:
        return sum(line_id in incident["lines"] for incident in self._world["incidents"])

    def line_status(self, line_ids: Sequence[str]) -> dict[str, Any]:
        lines: list[dict[str, Any]] = []
        for line_id in line_ids:
            line = self._line(line_id)
            entry: dict[str, Any] = {"line_id": line_id, "known": line is not None}
            if line is not None:
                entry |= {"name": line["name"], **line["status"]}
            entry["active_alerts"] = self._alerts(line_id)
            lines.append(entry)
        return {"as_of": self.as_of, "source": SYNTHETIC_SOURCE, "lines": lines}

    def line_punctuality(self, line_id: str, hours: int) -> dict[str, Any]:
        line = self._line(line_id)
        if line is None:
            return {"as_of": self.as_of, "line_id": line_id, "known": False, "hours": []}
        return {
            "as_of": self.as_of,
            "source": SYNTHETIC_SOURCE,
            "line_id": line_id,
            "known": True,
            "baseline_pct": line["baseline_pct"],
            "hours": line["hourly"][-hours:],
        }

    def weather(self, line_ids: Sequence[str]) -> dict[str, Any]:
        stations: dict[str, list[str]] = {}
        for line_id in line_ids:
            line = self._line(line_id)
            for station in line["weather_stations"] if line is not None else []:
                stations.setdefault(station, []).append(line_id)
        answer = []
        for station_id, lines in sorted(stations.items()):
            station = self._world["weather_stations"][station_id]
            recent = station["observations"][-_RECENT_HOURS:]
            answer.append(
                {
                    "station_id": station_id,
                    "name": station["name"],
                    "lines": lines,
                    **recent[-1],
                    f"max_gust_kmh_{_RECENT_HOURS}h": max(o["wind_gust_kmh"] for o in recent),
                    f"precip_mm_{_RECENT_HOURS}h": round(sum(o["precip_mm"] for o in recent), 1),
                }
            )
        return {"as_of": self.as_of, "source": SYNTHETIC_SOURCE, "stations": answer}

    def active_incidents(self, line_ids: Sequence[str] | None) -> dict[str, Any]:
        wanted = set(line_ids) if line_ids else None
        matching = [
            incident
            for incident in self._world["incidents"]
            if wanted is None or wanted & set(incident["lines"])
        ]
        matching.sort(key=lambda incident: incident["detected_at"], reverse=True)
        return {
            "as_of": self.as_of,
            "total": len(matching),
            "incidents": [
                {
                    "incident_id": incident["incident_id"],
                    "source": incident["source"],
                    "detected_at": incident["detected_at"],
                    "lines": incident["lines"],
                    "cause": incident["cause"],
                    "effect": incident["effect"],
                    "severity": incident["severity"],
                    # UNTRUSTED alert text, cut short; the graph wraps tool output as data.
                    "summary": _summary(incident["description"]),
                }
                for incident in matching[:MAX_INCIDENTS]
            ],
        }

    def similar_tickets(self, text: str, line_ids: Sequence[str]) -> dict[str, Any]:  # noqa: ARG002
        return {
            "tickets": [],
            "note": "No ticket history yet: P2 (legacy-to-ai) tickets arrive with PR 11.",
        }
