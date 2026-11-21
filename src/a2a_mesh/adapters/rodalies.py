"""rodalies-pulse (P1) over its read-only HTTP API: mesh-tools' live world and the incident feed.

Derived from rodalies-pulse ``src/rodalies_pulse/api/main.py`` (FastAPI, no auth, 503 "Gold
DuckDB warehouse not initialized yet" until its gold marts exist), its dbt marts
``dbt/models/gold/*.sql`` and ``contracts/service_alerts.yaml``:

- ``GET /api/v1/lines/status`` -> ``{count, lines[]}`` from ``mart_realtime_line_status``;
- ``GET /api/v1/lines/{line_id}/punctuality`` -> ``{line_id, hours[]}`` newest first, 404 for an
  unknown line;
- ``GET /api/v1/weather-attribution`` -> ``{attribution[]}`` per line;
- ``GET /api/v1/incidents`` -> ``{count, incidents[]}`` newest first, one row per alert;
- ``GET /health`` -> ``{status, warehouse_ready, ingestion_mode}`` (``replay`` or ``live``).

Every answer is fetched without redirects, with a timeout and a byte cap, then checked against
strict pydantic models (types, enums, bounded strings and lists). Anything else raises
``RodaliesUnavailable`` with a fixed reason code, so no P1 text reaches the LLM except the alert
descriptions, which are cut short and travel as untrusted data like every alert text.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.telemetry.spans import inject_trace

__all__ = [
    "DEFAULT_MAX_AGE",
    "MAX_AGE_ENV",
    "MAX_INCIDENTS",
    "NO_TICKET_SEARCH",
    "RODALIES_URL_ENV",
    "SOURCE",
    "RodaliesPulse",
    "RodaliesPulseWorld",
    "RodaliesUnavailable",
    "max_age_from_env",
    "recent",
    "to_incident",
]

RODALIES_URL_ENV: Final = "MESH_RODALIES_URL"
# How old an alert may be and still count as active (the world) or new (the intake): P1's alerts
# have no end time and /api/v1/incidents returns its whole history.
MAX_AGE_ENV: Final = "MESH_RODALIES_MAX_AGE_MINUTES"
DEFAULT_MAX_AGE: Final = timedelta(minutes=720)
# An alert dated further ahead than this is a clock or feed error, never a new incident.
_FUTURE_SKEW: Final = timedelta(minutes=5)
SOURCE: Final = "rodalies-pulse"
MAX_INCIDENTS: Final = 10
# find_similar_tickets has nothing to search: P2's search index (legacy-to-ai PR #33 included)
# covers products and orders, and its support-ticket API only opens and looks up by reference.
NO_TICKET_SEARCH: Final = (
    "No ticket search: legacy-to-ai (P2) indexes products and orders only; its support tickets "
    "can be opened and read back by reference but not searched."
)
_TIMEOUT_SECONDS: Final = 5.0
# shortcut: P1 has no limit parameter and /incidents and /punctuality return their whole history;
# past this cap (some 7,300 to 11,500 alerts at 365-576 bytes each) the incident tools and the
# intake fail closed (response_too_large) until P1 adds since/limit (docs/progress.md).
_MAX_BODY_BYTES: Final = 4 * 1024 * 1024
_MAX_ROWS: Final = 10_000
_SUMMARY_CHARS: Final = 280
_DESCRIPTION_CHARS: Final = 2000
_STATUS: Final = {"OPERATIONAL": "normal", "DEGRADED": "degraded", "DISRUPTED": "disrupted"}
# P1's alert causes (contracts/service_alerts.yaml) as GTFS-Realtime causes: INFRASTRUCTURE is what
# P1's classifier calls signalling, catenary and infrastructure faults, a technical problem.
_CAUSES: Final = {
    "WEATHER": "WEATHER",
    "TECHNICAL_PROBLEM": "TECHNICAL_PROBLEM",
    "INFRASTRUCTURE": "TECHNICAL_PROBLEM",
    "STRIKE": "STRIKE",
    "ACCIDENT": "ACCIDENT",
    "OTHER_CAUSE": "OTHER_CAUSE",
}
_SEVERITIES: Final = frozenset({"INFO", "WARNING", "SEVERE"})
_ID: Final = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_STOP: Final = re.compile(r"^[A-Za-z0-9._:-]{1,32}$")
_LINE: Final = r"^[A-Za-z0-9_-]{1,16}$"

Text = Annotated[str, Field(max_length=_DESCRIPTION_CHARS)]
Short = Annotated[str, Field(max_length=200)]
Stamp = Annotated[str, Field(max_length=40)]
Count = Annotated[int, Field(ge=0, le=10**9)]
Number = Annotated[float, Field(ge=-(10**9), le=10**9)]


class RodaliesUnavailable(Exception):  # noqa: N818 - named like the other adapters' errors
    """P1 gave no usable answer; ``reason`` is a fixed code, safe to show, never P1's text."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"rodalies-pulse unavailable: {reason}")


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)


class _Line(_Model):
    line_id: Annotated[str, Field(pattern=_LINE)]
    line_name: Short
    operational_status: Literal["OPERATIONAL", "DEGRADED", "DISRUPTED"]
    punctuality_pct: Number
    avg_delay_minutes: Number
    severe_incidents: Count
    weather_explained_share_pct: Number
    active_alert_text: Text | None = None
    last_update_ts: Stamp | None = None


class _Lines(_Model):
    lines: Annotated[list[_Line], Field(max_length=64)]


class _Hour(_Model):
    observation_hour: Stamp
    time_band: Short
    stop_events_count: Count
    punctuality_pct: Number
    avg_delay_minutes: Number
    severe_incident_count: Count


class _Punctuality(_Model):
    line_id: Short
    hours: Annotated[list[_Hour], Field(max_length=_MAX_ROWS)]


class _Attribution(_Model):
    line_id: Annotated[str, Field(pattern=_LINE)]
    total_observations: Count
    adverse_weather_obs: Count
    peak_precip_mm: Number
    peak_wind_gust_kmh: Number
    weather_attributed_delay_minutes: Number
    weather_explained_share_pct: Number


class _Weather(_Model):
    attribution: Annotated[list[_Attribution], Field(max_length=64)]


class _Alert(_Model):
    alert_id: Short
    provider: Short
    line_id: Short
    stop_id: Short | None = None
    cause: Short
    severity: Short
    description_text: Annotated[str, Field(max_length=20_000)]
    active_start_ts: Stamp


class _Incidents(_Model):
    incidents: Annotated[list[_Alert], Field(max_length=_MAX_ROWS)]


class _Health(_Model):
    ingestion_mode: Short


def _utc(stamp: str | None) -> str | None:
    """DuckDB's ``CAST(timestamptz AS VARCHAR)`` (``2026-11-13 20:11:54+01``) as RFC 3339 UTC."""
    if stamp is None:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError as error:
        raise RodaliesUnavailable("malformed_response") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)  # P1's naive timestamps are UTC event times
    return parsed.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def max_age_from_env(values: Mapping[str, str]) -> timedelta:
    raw = values.get(MAX_AGE_ENV) or str(int(DEFAULT_MAX_AGE.total_seconds() // 60))
    if not raw.isdigit() or not 1 <= int(raw) <= 10080:
        raise ValueError(f"{MAX_AGE_ENV} must be an integer from 1 to 10080 (a week)")
    return timedelta(minutes=int(raw))


def recent(
    incidents: Sequence[dict[str, Any]], now: datetime, max_age: timedelta
) -> list[dict[str, Any]]:
    """The incidents detected within ``max_age`` of ``now``, none dated more than 5 min ahead."""
    oldest = (now - max_age).strftime("%Y-%m-%dT%H:%M:%SZ")
    newest = (now + _FUTURE_SKEW).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [incident for incident in incidents if oldest <= incident["detected_at"] <= newest]


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def to_incident(alert: Mapping[str, Any]) -> dict[str, Any] | None:
    """One P1 alert as ``incident.v1``, or None when it cannot be one (an id, line or text the
    contract refuses). The id is P1's ``alert_id`` (Renfe's ``AVISO_…``), so a repeated alert maps
    to the same incident and the same workflow. P1 has no effect: it is ``UNKNOWN_EFFECT``. P1
    does not say the description's language; Renfe alerts reach it in ca or es and its replay is
    in ca, so it is tagged ``ca``."""
    try:
        row = _Alert.model_validate(alert)
        detected_at = _utc(row.active_start_ts)
    except (ValidationError, RodaliesUnavailable):
        return None
    text = row.description_text.strip()
    if not (_ID.match(row.alert_id) and re.match(_LINE, row.line_id) and text):
        return None
    incident: dict[str, Any] = {
        "incident_id": row.alert_id,
        "source": SOURCE,
        "detected_at": detected_at,
        "lines": [row.line_id],
        "cause": _CAUSES.get(row.cause, "UNKNOWN_CAUSE"),
        "effect": "UNKNOWN_EFFECT",
        "severity": row.severity if row.severity in _SEVERITIES else "UNKNOWN_SEVERITY",
        "description": {"ca": text[:_DESCRIPTION_CHARS]},
    }
    if row.stop_id and _STOP.match(row.stop_id):
        incident["stops"] = [row.stop_id]
    try:
        validate("incident.v1", incident)
    except ContractError:
        return None
    return incident


class RodaliesPulse:
    """A read-only client for P1: GETs only, no redirects, a timeout and a byte cap."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = _TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.query:
            raise ValueError(f"{RODALIES_URL_ENV} must be an http(s) URL without a query")
        if parts.username or parts.password or parts.fragment:
            raise ValueError(f"{RODALIES_URL_ENV} must not carry credentials or a fragment")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"Accept": "application/json"},
            transport=transport,
            event_hooks={"request": [inject_trace]},
        )

    def close(self) -> None:
        self._http.close()

    def _get[M: BaseModel](self, path: str, model: type[M]) -> M:
        try:
            with self._http.stream("GET", path) as response:
                if response.status_code == httpx.codes.SERVICE_UNAVAILABLE:
                    raise RodaliesUnavailable("gold_not_ready")
                if response.status_code == httpx.codes.NOT_FOUND:
                    raise RodaliesUnavailable("not_found")
                if response.status_code != httpx.codes.OK:
                    raise RodaliesUnavailable("unexpected_status")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > _MAX_BODY_BYTES:
                        raise RodaliesUnavailable("response_too_large")
        except httpx.HTTPError as error:
            raise RodaliesUnavailable("unreachable") from error
        try:
            return model.model_validate_json(bytes(body))
        except ValidationError as error:
            raise RodaliesUnavailable("malformed_response") from error

    def lines(self) -> list[_Line]:
        return self._get("/api/v1/lines/status", _Lines).lines

    def hours(self, line_id: str) -> list[_Hour]:
        return self._get(f"/api/v1/lines/{quote(line_id, safe='')}/punctuality", _Punctuality).hours

    def weather(self) -> list[_Attribution]:
        return self._get("/api/v1/weather-attribution", _Weather).attribution

    def alerts(self) -> list[_Alert]:
        return self._get("/api/v1/incidents", _Incidents).incidents

    def ingestion_mode(self) -> str:
        """``live`` or ``replay`` (synthetic), from ``/health``."""
        return self._get("/health", _Health).ingestion_mode

    def incidents(self) -> list[dict[str, Any]]:
        """Every alert P1 has that is a valid ``incident.v1``, newest first."""
        mapped = (to_incident(alert.model_dump()) for alert in self.alerts())
        return [incident for incident in mapped if incident is not None]


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class RodaliesPulseWorld:
    """The live ``WorldProvider`` of mesh-tools (structurally: adapters never import a deployable).
    Answers keep the recorded world's keys where P1 has the data; ``source`` names P1."""

    def __init__(
        self,
        client: RodaliesPulse,
        *,
        max_age: timedelta = DEFAULT_MAX_AGE,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._p1 = client
        self._max_age = max_age
        self._now = now

    def line_status(self, line_ids: Sequence[str]) -> dict[str, Any]:
        """From the line mart alone: it does not read P1's (unbounded) incident history."""
        known = {line.line_id: line for line in self._p1.lines()}
        answer = []
        for line_id in line_ids:
            line = known.get(line_id)
            entry: dict[str, Any] = {"line_id": line_id, "known": line is not None}
            if line is not None:
                entry |= {
                    "name": line.line_name,
                    "status": _STATUS[line.operational_status],
                    "window_hours": 3,  # mart_realtime_line_status is a rolling 3-hour window
                    "punctuality_pct": line.punctuality_pct,
                    "avg_delay_minutes": line.avg_delay_minutes,
                    "severe_events": line.severe_incidents,
                    "weather_explained_share_pct": line.weather_explained_share_pct,
                    "last_update": _utc(line.last_update_ts),
                    # The mart keeps each line's newest alert whatever its age: that one exists.
                    "alert_on_record": line.active_alert_text is not None,
                }
            answer.append(entry)
        return {"as_of": _now(), "source": SOURCE, "lines": answer}

    def line_punctuality(self, line_id: str, hours: int) -> dict[str, Any]:
        try:
            rows = self._p1.hours(line_id)
        except RodaliesUnavailable as error:
            if error.reason != "not_found":
                raise
            return {"as_of": _now(), "line_id": line_id, "known": False, "hours": []}
        recent = sorted(rows[:hours], key=lambda row: row.observation_hour)
        return {
            "as_of": _now(),
            "source": SOURCE,
            "line_id": line_id,
            "known": True,
            "hours": [
                {
                    "hour": _utc(row.observation_hour),
                    "punctuality_pct": row.punctuality_pct,
                    "avg_delay_minutes": row.avg_delay_minutes,
                    "severe_events": row.severe_incident_count,
                    "stop_events": row.stop_events_count,
                }
                for row in recent
            ],
        }

    def weather(self, line_ids: Sequence[str]) -> dict[str, Any]:
        wanted = set(line_ids)
        return {
            "as_of": _now(),
            "source": SOURCE,
            "lines": [
                {
                    "line_id": row.line_id,
                    "peak_precip_mm": row.peak_precip_mm,
                    "peak_wind_gust_kmh": row.peak_wind_gust_kmh,
                    "adverse_weather_observations": row.adverse_weather_obs,
                    "observations": row.total_observations,
                    "weather_attributed_delay_minutes": row.weather_attributed_delay_minutes,
                    "weather_explained_share_pct": row.weather_explained_share_pct,
                }
                for row in self._p1.weather()
                if row.line_id in wanted
            ],
        }

    def active_incidents(self, line_ids: Sequence[str] | None) -> dict[str, Any]:
        """P1's alerts have no end time: active means detected within ``max_age`` (an ended alert
        that recent still counts)."""
        wanted = set(line_ids) if line_ids else None
        matching = [
            incident
            for incident in recent(self._p1.incidents(), self._now(), self._max_age)
            if wanted is None or wanted & set(incident["lines"])
        ]
        matching.sort(key=lambda incident: incident["detected_at"], reverse=True)
        return {
            "as_of": _now(),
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
                    "summary": _cut(incident["description"]["ca"], _SUMMARY_CHARS),
                }
                for incident in matching[:MAX_INCIDENTS]
            ],
        }

    def similar_tickets(self, text: str, line_ids: Sequence[str]) -> dict[str, Any]:  # noqa: ARG002
        return {"tickets": [], "note": NO_TICKET_SEARCH}
