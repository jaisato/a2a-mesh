"""mesh-intake: polls rodalies-pulse (P1) for incidents and hands each new one to diagnosis-agent.

Every ``MESH_INTAKE_INTERVAL_SECONDS`` it reads P1's ``/api/v1/incidents``, maps the alerts to
``incident.v1`` (``a2a_mesh.adapters.rodalies.to_incident``), keeps those detected within
``MESH_RODALIES_MAX_AGE_MINUTES`` (and none dated more than five minutes ahead) that it has not
sent yet, oldest first, at most 20 per poll and ``MESH_INTAKE_MAX_PER_HOUR`` per hour, and sends
each as ``diagnose-incident-input.v1`` over A2A to the diagnosis agent, whose signed
card must verify against the key pinned for ``diagnosis-agent`` in ``$MESH_TRUST_FILE``. The
send returns as soon as the agent took the task: the incident runs as a durable workflow there.

Deduplication is the workflow's (the workflow id is ``incident-<id>``, so a repeated incident
attaches to its run); the bounded local seen-set only avoids re-sending every poll. A failed poll
or send backs off exponentially up to five minutes. ``MESH_ENV`` unset means production, which
only forwards when P1 reports ``ingestion_mode`` ``live``: its replay is synthetic and must not
start real incident workflows.
"""

import asyncio
import contextlib
import logging
import os
import signal
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx

from a2a_mesh.adapters.a2a_client import (
    A2AClient,
    AgentRejected,
    AgentUnavailable,
    InvalidAgentOutput,
)
from a2a_mesh.adapters.rodalies import (
    RODALIES_URL_ENV,
    RodaliesPulse,
    RodaliesUnavailable,
    max_age_from_env,
    recent,
)
from a2a_mesh.registry import (
    AgentConfig,
    AgentRegistry,
    RegistryConfig,
    UntrustedAgentError,
    load_trust,
)
from a2a_mesh.security import TEST_ENVIRONMENTS, ClientCredentialsTokenSource, mesh_env
from a2a_mesh.telemetry import configure
from a2a_mesh.telemetry.spans import ainject_trace, span

__all__ = [
    "Intake",
    "IntakeSettings",
    "a2a_sender",
    "diagnosis_registry",
    "main",
    "settings_from_env",
]

SKILL: Final = "diagnose_incident"
REQUESTED_BY: Final = "mesh-intake"
MAX_PER_POLL: Final = 20
SEEN_LIMIT: Final = 1000
MAX_BACKOFF_SECONDS: Final = 300.0
_LOG = logging.getLogger("a2a_mesh.intake")


@dataclass(frozen=True, slots=True)
class IntakeSettings:
    rodalies_url: str
    diagnosis_url: str
    interval_seconds: float
    max_age: timedelta
    production: bool
    max_per_hour: int = 60
    oauth_token_url: str | None = None
    oauth_client_id: str = "mesh-intake"
    oauth_client_secret: str | None = None


def _bounded(values: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = values.get(name) or str(default)
    try:
        value = int(raw)
    except ValueError:
        value = low - 1
    if not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def settings_from_env(values: Mapping[str, str]) -> IntakeSettings:
    url = values.get(RODALIES_URL_ENV)
    if not url:
        raise ValueError(f"{RODALIES_URL_ENV} is required")
    production = mesh_env(values) not in TEST_ENVIRONMENTS
    token_url = (values.get("MESH_OIDC_TOKEN_URL") or "").strip() or None
    client_id = (values.get("MESH_OAUTH_CLIENT_ID") or "mesh-intake").strip()
    client_secret = (values.get("MESH_OAUTH_CLIENT_SECRET") or "").strip() or None
    if bool(token_url) != bool(client_secret):
        raise ValueError(
            "MESH_OIDC_TOKEN_URL and MESH_OAUTH_CLIENT_SECRET must be configured together"
        )
    if production and token_url is None:
        raise ValueError(
            "MESH_OIDC_TOKEN_URL and MESH_OAUTH_CLIENT_SECRET are required outside local or test"
        )
    return IntakeSettings(
        rodalies_url=url,
        diagnosis_url=(values.get("MESH_DIAGNOSIS_URL") or "http://diagnosis-agent:8080"),
        interval_seconds=_bounded(values, "MESH_INTAKE_INTERVAL_SECONDS", 60, 5, 3600),
        max_age=max_age_from_env(values),
        production=production,
        max_per_hour=_bounded(values, "MESH_INTAKE_MAX_PER_HOUR", 60, 1, 1000),
        oauth_token_url=token_url,
        oauth_client_id=client_id,
        oauth_client_secret=client_secret,
    )


type Send = Callable[[dict[str, Any]], Awaitable[str]]


class Intake:
    """One poll loop; ``send`` hands one incident to the diagnosis agent and returns its task id."""

    def __init__(
        self,
        p1: RodaliesPulse,
        send: Send,
        settings: IntakeSettings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._p1 = p1
        self._send = send
        self._settings = settings
        self._now = now
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._sent_at: deque[datetime] = deque()  # the sends of the last hour, for the hourly cap

    def _remember(self, incident_id: str) -> None:
        self._seen[incident_id] = None
        self._seen.move_to_end(incident_id)
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)

    async def poll_once(self) -> int:
        """Send the new incidents; returns how many were sent. P1 or agent failures raise."""
        with span("intake.poll"):
            if self._settings.production:
                mode = await asyncio.to_thread(self._p1.ingestion_mode)
                if mode != "live":
                    _LOG.warning(
                        "rodalies-pulse is not live (ingestion_mode %s): nothing sent", mode
                    )
                    return 0
            incidents = await asyncio.to_thread(self._p1.incidents)
        now = self._now()
        fresh = sorted(
            (
                incident
                for incident in recent(incidents, now, self._settings.max_age)
                if incident["incident_id"] not in self._seen
            ),
            key=lambda incident: incident["detected_at"],
        )[:MAX_PER_POLL]
        while self._sent_at and self._sent_at[0] <= now - timedelta(hours=1):
            self._sent_at.popleft()
        budget = self._settings.max_per_hour - len(self._sent_at)
        if len(fresh) > budget:
            _LOG.warning(
                "hourly cap of %d reached: %d incidents wait",
                self._settings.max_per_hour,
                len(fresh) - max(budget, 0),
            )
            fresh = fresh[: max(budget, 0)]
        for incident in fresh:
            with span("intake.submit"):
                task_id = await self._send(incident)
            self._remember(incident["incident_id"])
            self._sent_at.append(now)
            _LOG.info(
                "incident %s sent to diagnosis-agent (task %s)", incident["incident_id"], task_id
            )
        return len(fresh)

    async def run(self, stop: asyncio.Event) -> None:
        failures = 0
        while not stop.is_set():
            try:
                await self.poll_once()
                failures, wait = 0, self._settings.interval_seconds
            except (
                RodaliesUnavailable,
                AgentUnavailable,
                AgentRejected,
                InvalidAgentOutput,
                UntrustedAgentError,
            ) as error:
                failures += 1
                wait = min(self._settings.interval_seconds * 2**failures, MAX_BACKOFF_SECONDS)
                _LOG.warning("poll failed (%s); next try in %.0f s", type(error).__name__, wait)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), wait)


def a2a_sender(registry: AgentRegistry, client: A2AClient) -> Send:
    """Sends ``diagnose-incident-input.v1`` to the verified diagnosis agent."""

    async def send(incident: dict[str, Any]) -> str:
        endpoint = await registry.resolve(SKILL)
        return await client.submit(
            endpoint,
            SKILL,
            {"incident": incident, "requested_by": REQUESTED_BY},
            input_contract="diagnose-incident-input.v1",
            message_id=f"intake-{uuid.uuid4()}",
        )

    return send


def diagnosis_registry(url: str, http: httpx.AsyncClient) -> AgentRegistry:
    base = url.rstrip("/")
    agent = AgentConfig(
        "diagnosis-agent", base, f"{base}/.well-known/jwks.json", frozenset({SKILL})
    )
    return AgentRegistry(RegistryConfig((agent,), 300), load_trust(), http)


async def _serve(settings: IntakeSettings) -> None:  # pragma: no cover - wired in compose
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(stop_signal, stop.set)
    p1 = RodaliesPulse(settings.rodalies_url)
    async with httpx.AsyncClient(
        timeout=5.0, follow_redirects=False, event_hooks={"request": [ainject_trace]}
    ) as http:
        token_source: ClientCredentialsTokenSource | None = None
        if settings.oauth_token_url and settings.oauth_client_secret:
            token_source = ClientCredentialsTokenSource(
                settings.oauth_token_url,
                settings.oauth_client_id,
                settings.oauth_client_secret,
                default_scope="a2a:diagnose_incident",
            )
        client = A2AClient(timeout_seconds=30.0, token_source=token_source)
        try:
            intake = Intake(
                p1, a2a_sender(diagnosis_registry(settings.diagnosis_url, http), client), settings
            )
            _LOG.info(
                "mesh-intake polling %s every %.0f s",
                settings.rodalies_url,
                settings.interval_seconds,
            )
            await intake.run(stop)
        finally:
            await client.aclose()
            p1.close()


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per poll and send otherwise
    configure("mesh-intake")
    asyncio.run(_serve(settings_from_env(os.environ)))
