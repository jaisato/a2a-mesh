"""``ScenarioWorld``: a ``WorldProvider`` backed by one ``scenario.v1`` document.

Serves each scenario's recorded tool outputs through the real ``mesh-tools`` MCP server
(``a2a_mesh.tools.server.build_server``). A tool entry shaped ``{"error": "<code>"}`` raises
``RodaliesUnavailable`` so ``mesh-tools`` turns it into a bounded MCP ``ToolError`` and
``McpToolbox`` records ``ok: False``, exercising partial and total tool-failure trajectories.
"""

import copy
from collections.abc import Mapping, Sequence
from typing import Any, Final

from a2a_mesh.adapters.rodalies import NO_TICKET_SEARCH, RodaliesUnavailable
from a2a_mesh.tools.world import MAX_INCIDENTS, SYNTHETIC_SOURCE, RecordedWorld

__all__ = ["ScenarioWorld"]

_LANGUAGE_PREFERENCE: Final = ("ca", "es", "en")
_SUMMARY_CHARS: Final = 280


def _summary(description: Mapping[str, str]) -> str:
    language = next(
        (lang for lang in _LANGUAGE_PREFERENCE if lang in description),
        next(iter(description)),
    )
    text = " ".join(description[language].split())
    return text if len(text) <= _SUMMARY_CHARS else text[: _SUMMARY_CHARS - 1] + "…"


def _raise_if_fault(entry: Mapping[str, Any] | None) -> None:
    if entry is not None and isinstance(entry.get("error"), str):
        raise RodaliesUnavailable(entry["error"])


class ScenarioWorld:
    """``WorldProvider`` serving one scenario's recorded world, with optional fallback world."""

    def __init__(
        self,
        scenario: Mapping[str, Any],
        *,
        fallback_world: RecordedWorld | None = None,
    ) -> None:
        self._incident: dict[str, Any] = copy.deepcopy(dict(scenario["incident"]))
        self._world: dict[str, Any] = copy.deepcopy(dict(scenario.get("world", {})))
        self._fallback = fallback_world
        self.as_of: str = str(
            (self._world.get("line_status") or {}).get("as_of")
            or (fallback_world.as_of if fallback_world is not None else "2026-11-13T19:15:00Z")
        )

    def _check_global_outage(self) -> None:
        ls = self._world.get("line_status")
        if isinstance(ls, Mapping) and ls.get("error") == "mesh_tools_unavailable":
            raise RodaliesUnavailable("mesh_tools_unavailable")

    def line_status(self, line_ids: Sequence[str]) -> dict[str, Any]:
        self._check_global_outage()
        recorded = self._world.get("line_status")
        _raise_if_fault(recorded)
        by_id: dict[str, dict[str, Any]] = {}
        source = SYNTHETIC_SOURCE
        if isinstance(recorded, Mapping):
            source = str(recorded.get("source") or source)
            for item in recorded.get("lines") or []:
                if isinstance(item, Mapping) and "line_id" in item:
                    by_id[str(item["line_id"])] = dict(item)
        fallback_map: dict[str, dict[str, Any]] = {}
        if self._fallback is not None:
            missing = [lid for lid in line_ids if lid not in by_id]
            if missing:
                fb = self._fallback.line_status(missing)
                fallback_map = {str(item["line_id"]): item for item in fb["lines"]}
        lines: list[dict[str, Any]] = []
        for line_id in line_ids:
            if line_id in by_id:
                lines.append(copy.deepcopy(by_id[line_id]))
            elif line_id in fallback_map:
                lines.append(copy.deepcopy(fallback_map[line_id]))
            else:
                lines.append({"line_id": line_id, "known": False, "active_alerts": 0})
        return {"as_of": self.as_of, "source": source, "lines": lines}

    def line_punctuality(self, line_id: str, hours: int) -> dict[str, Any]:
        self._check_global_outage()
        recorded = self._world.get("punctuality")
        _raise_if_fault(recorded)
        if isinstance(recorded, Mapping):
            by_line = recorded.get("by_line")
            if isinstance(by_line, Mapping) and line_id in by_line:
                entry = copy.deepcopy(dict(by_line[line_id]))
                if isinstance(entry.get("hours"), list):
                    entry["hours"] = entry["hours"][-hours:]
                return entry
            if recorded.get("line_id") == line_id:
                entry = copy.deepcopy(dict(recorded))
                if isinstance(entry.get("hours"), list):
                    entry["hours"] = entry["hours"][-hours:]
                return entry
        if self._fallback is not None:
            fallback = self._fallback.line_punctuality(line_id, hours)
            if fallback.get("known"):
                return fallback
        return {"as_of": self.as_of, "line_id": line_id, "known": False, "hours": []}

    def weather(self, line_ids: Sequence[str]) -> dict[str, Any]:
        self._check_global_outage()
        recorded = self._world.get("weather")
        _raise_if_fault(recorded)
        if isinstance(recorded, Mapping) and isinstance(recorded.get("stations"), list):
            wanted = set(line_ids)
            stations = [
                copy.deepcopy(station)
                for station in recorded["stations"]
                if isinstance(station, Mapping)
                and (not wanted or not station.get("lines") or wanted & set(station["lines"]))
            ]
            if not stations:
                stations = copy.deepcopy(list(recorded["stations"]))
            return {
                "as_of": str(recorded.get("as_of") or self.as_of),
                "source": str(recorded.get("source") or SYNTHETIC_SOURCE),
                "stations": stations,
            }
        if self._fallback is not None:
            return self._fallback.weather(line_ids)
        return {"as_of": self.as_of, "source": SYNTHETIC_SOURCE, "stations": []}

    def active_incidents(self, line_ids: Sequence[str] | None) -> dict[str, Any]:
        self._check_global_outage()
        wanted = set(line_ids) if line_ids else None
        entries: dict[str, dict[str, Any]] = {}
        if wanted is None or wanted & set(self._incident["lines"]):
            entries[self._incident["incident_id"]] = {
                "incident_id": self._incident["incident_id"],
                "source": self._incident["source"],
                "detected_at": self._incident["detected_at"],
                "lines": list(self._incident["lines"]),
                "cause": self._incident["cause"],
                "effect": self._incident["effect"],
                "severity": self._incident["severity"],
                "summary": _summary(self._incident["description"]),
            }
        if self._fallback is not None:
            for item in self._fallback.active_incidents(line_ids)["incidents"]:
                entries.setdefault(str(item["incident_id"]), item)
        ordered = sorted(entries.values(), key=lambda item: item["detected_at"], reverse=True)
        return {"as_of": self.as_of, "total": len(ordered), "incidents": ordered[:MAX_INCIDENTS]}

    def similar_tickets(self, text: str, line_ids: Sequence[str]) -> dict[str, Any]:  # noqa: ARG002
        self._check_global_outage()
        recorded = self._world.get("similar_tickets")
        _raise_if_fault(recorded)
        if isinstance(recorded, Mapping):
            return copy.deepcopy(dict(recorded))
        return {"tickets": [], "note": NO_TICKET_SEARCH}
