"""mesh-intake against a fake rodalies-pulse and a recording sender."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from a2a_mesh.adapters.a2a_client import A2AClient, AgentUnavailable, InvalidAgentOutput
from a2a_mesh.adapters.rodalies import RodaliesPulse
from a2a_mesh.contracts import validate
from a2a_mesh.intake import (
    MAX_PER_POLL,
    SEEN_LIMIT,
    Intake,
    IntakeSettings,
    a2a_sender,
    diagnosis_registry,
    settings_from_env,
)
from a2a_mesh.registry import AgentEndpoint, AgentRegistry, RegistryConfigError
from tests.support.siblings import ALERTS, fake_p1

NOW = datetime(2026, 11, 13, 20, 0, tzinfo=UTC)


def settings(**changes: Any) -> IntakeSettings:
    base = IntakeSettings(
        rodalies_url="http://p1.test",
        diagnosis_url="http://diagnosis-agent:8080",
        interval_seconds=5,
        max_age=timedelta(hours=12),
        production=False,
    )
    return replace(base, **changes)


class Recorder:
    def __init__(self, fail: int = 0, error: Exception | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail
        self.error = error or AgentUnavailable("diagnosis-agent unavailable")

    async def __call__(self, incident: dict[str, Any]) -> str:
        if self.fail:
            self.fail -= 1
            raise self.error
        validate("incident.v1", incident)
        self.sent.append(incident)
        return f"task-{len(self.sent)}"


def intake(recorder: Recorder, **fake: Any) -> Intake:
    p1 = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(**fake)))
    return Intake(p1, recorder, settings(), now=lambda: NOW)


@pytest.mark.anyio
async def test_new_incidents_are_sent_once_oldest_first() -> None:
    recorder = Recorder()
    loop = intake(recorder)
    assert await loop.poll_once() == 2
    assert [i["incident_id"] for i in recorder.sent] == ["SYN-R1-STORM", "AVISO_525910"]
    assert recorder.sent[1]["source"] == "rodalies-pulse"
    assert await loop.poll_once() == 0  # the seen-set: no re-send every poll
    assert len(recorder.sent) == 2


@pytest.mark.anyio
async def test_old_incidents_are_not_sent() -> None:
    recorder = Recorder()
    old = dict(ALERTS[0], alert_id="AVISO_OLD", active_start_ts="2026-11-01 08:00:00+00")
    loop = intake(recorder, alerts=[old, ALERTS[0]])
    assert await loop.poll_once() == 1
    assert recorder.sent[0]["incident_id"] == "AVISO_525910"


@pytest.mark.anyio
async def test_a_poll_is_capped_and_the_seen_set_is_bounded() -> None:
    many = [
        dict(ALERTS[0], alert_id=f"AVISO_{n}", active_start_ts=f"2026-11-13 18:{n % 60:02d}:00+00")
        for n in range(MAX_PER_POLL + 5)
    ]
    recorder = Recorder()
    loop = intake(recorder, alerts=many)
    assert await loop.poll_once() == MAX_PER_POLL
    assert await loop.poll_once() == 5
    for n in range(SEEN_LIMIT + 10):
        loop._remember(f"x-{n}")
    assert len(loop._seen) == SEEN_LIMIT


@pytest.mark.anyio
async def test_future_dated_alerts_are_not_sent() -> None:
    def at(minutes: int, alert_id: str) -> dict[str, Any]:
        stamp = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S+00")
        return dict(ALERTS[0], alert_id=alert_id, active_start_ts=stamp)

    recorder = Recorder()
    loop = intake(recorder, alerts=[at(3, "SKEW"), at(10, "FUTURE"), at(-5, "NOW")])
    assert await loop.poll_once() == 2
    assert [incident["incident_id"] for incident in recorder.sent] == ["NOW", "SKEW"]


@pytest.mark.anyio
async def test_the_hourly_cap_holds_back_the_rest() -> None:
    many = [
        dict(ALERTS[0], alert_id=f"AVISO_{n}", active_start_ts=f"2026-11-13 19:{n:02d}:00+00")
        for n in range(5)
    ]
    clock = [NOW]
    recorder = Recorder()
    p1 = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(alerts=many)))
    loop = Intake(p1, recorder, settings(max_per_hour=3), now=lambda: clock[0])
    assert await loop.poll_once() == 3
    assert await loop.poll_once() == 0  # the hour is not over: the other two wait
    clock[0] = NOW + timedelta(minutes=61)
    assert await loop.poll_once() == 2
    assert [i["incident_id"] for i in recorder.sent] == [f"AVISO_{n}" for n in range(5)]


@pytest.mark.anyio
async def test_a_failed_send_is_retried_on_the_next_poll() -> None:
    recorder = Recorder(fail=1)
    loop = intake(recorder)
    with pytest.raises(AgentUnavailable):
        await loop.poll_once()
    assert await loop.poll_once() == 2


@pytest.mark.anyio
async def test_production_only_forwards_a_live_p1() -> None:
    recorder = Recorder()
    p1 = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(mode="replay")))
    replay = Intake(p1, recorder, settings(production=True), now=lambda: NOW)
    assert await replay.poll_once() == 0
    p1 = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(fake_p1(mode="live")))
    live = Intake(p1, recorder, settings(production=True), now=lambda: NOW)
    assert await live.poll_once() == 2


@pytest.mark.anyio
async def test_a_malformed_agent_answer_does_not_stop_the_loop() -> None:
    recorder = Recorder(fail=1, error=InvalidAgentOutput("diagnosis-agent answered without a task"))
    loop = intake(recorder)
    loop._settings = settings(interval_seconds=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(loop.run(stop))
    for _ in range(200):
        if len(recorder.sent) == 2:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert len(recorder.sent) == 2  # the next poll sent both after the failure


@pytest.mark.anyio
async def test_run_backs_off_and_stops() -> None:
    recorder = Recorder()
    calls: list[str] = []
    loop = intake(recorder, status=503)
    original = loop.poll_once

    async def counted() -> int:
        calls.append("poll")
        if len(calls) == 2:
            stop.set()
        return await original()

    loop.poll_once = counted  # type: ignore[method-assign]
    loop._settings = settings(interval_seconds=0.01)
    stop = asyncio.Event()
    await asyncio.wait_for(loop.run(stop), 5)
    assert calls == ["poll", "poll"]
    ok = intake(Recorder())
    ok._settings = settings(interval_seconds=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(ok.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 5)


def test_settings_from_env() -> None:
    prod_oauth = {
        "MESH_OIDC_TOKEN_URL": "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "MESH_OAUTH_CLIENT_SECRET": "intake-secret",
    }
    parsed = settings_from_env(
        {"MESH_RODALIES_URL": "http://host.docker.internal:18085", **prod_oauth}
    )
    assert parsed.interval_seconds == 60
    assert parsed.max_age == timedelta(minutes=720)
    assert parsed.production is True
    assert parsed.diagnosis_url == "http://diagnosis-agent:8080"
    assert parsed.oauth_client_id == "mesh-intake"
    local = settings_from_env(
        {
            "MESH_RODALIES_URL": "http://p1",
            "MESH_ENV": "local",
            "MESH_INTAKE_INTERVAL_SECONDS": "30",
            "MESH_RODALIES_MAX_AGE_MINUTES": "60",
            "MESH_INTAKE_MAX_PER_HOUR": "10",
        }
    )
    assert (local.production, local.interval_seconds, local.max_age, local.max_per_hour) == (
        False,
        30,
        timedelta(hours=1),
        10,
    )
    assert parsed.max_per_hour == 60
    for broken in (
        {},
        {"MESH_RODALIES_URL": "http://p1"},  # missing OAuth credentials in production
        {"MESH_RODALIES_URL": "http://p1", "MESH_ENV": "local", "MESH_OAUTH_CLIENT_SECRET": "s"},
        {"MESH_RODALIES_URL": "http://p1", **prod_oauth, "MESH_INTAKE_INTERVAL_SECONDS": "1"},
        {"MESH_RODALIES_URL": "http://p1", **prod_oauth, "MESH_INTAKE_INTERVAL_SECONDS": "soon"},
        {"MESH_RODALIES_URL": "http://p1", **prod_oauth, "MESH_RODALIES_MAX_AGE_MINUTES": "0"},
        {"MESH_RODALIES_URL": "http://p1", **prod_oauth, "MESH_INTAKE_MAX_PER_HOUR": "0"},
    ):
        with pytest.raises(ValueError, match="MESH_"):
            settings_from_env(broken)


@pytest.mark.anyio
async def test_the_sender_submits_diagnose_incident_input() -> None:
    submitted: list[dict[str, Any]] = []
    endpoint = cast("AgentEndpoint", object())

    class Registry:
        async def resolve(self, skill: str) -> AgentEndpoint:
            assert skill == "diagnose_incident"
            return endpoint

    class Client:
        async def submit(
            self, target: AgentEndpoint, skill: str, payload: dict[str, Any], **kwargs: str
        ) -> str:
            assert target is endpoint
            submitted.append({"skill": skill, "payload": payload, **kwargs})
            return "task-1"

    send = a2a_sender(cast("AgentRegistry", Registry()), cast("A2AClient", Client()))
    incident = intake(Recorder())._p1.incidents()[0]
    assert await send(incident) == "task-1"
    (call,) = submitted
    assert call["payload"] == {"incident": incident, "requested_by": "mesh-intake"}
    assert call["input_contract"] == "diagnose-incident-input.v1"
    assert call["message_id"].startswith("intake-")
    validate("diagnose-incident-input.v1", call["payload"])


@pytest.mark.anyio
async def test_the_registry_pins_the_diagnosis_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MESH_TRUST_FILE", raising=False)
    async with httpx.AsyncClient() as http:
        with pytest.raises(RegistryConfigError):
            diagnosis_registry("http://diagnosis-agent:8080/", http)
        trust = tmp_path / "trust.json"
        trust.write_text(json.dumps({"diagnosis-agent": ["A" * 43]}), encoding="utf-8")
        monkeypatch.setenv("MESH_TRUST_FILE", str(trust))
        assert isinstance(diagnosis_registry("http://diagnosis-agent:8080/", http), AgentRegistry)


@pytest.mark.anyio
async def test_intake_propagates_traceparent_to_p1_and_separates_incident_traces() -> None:
    p1_headers: list[str] = []
    handler = fake_p1()

    def spy_p1(request: httpx.Request) -> httpx.Response:
        if "traceparent" in request.headers:
            p1_headers.append(request.headers["traceparent"])
        return handler(request)

    from a2a_mesh.telemetry.spans import current_trace_id

    submit_traces: list[str | None] = []

    async def send(incident: dict[str, Any]) -> str:
        submit_traces.append(current_trace_id())
        return f"task-{incident['incident_id']}"

    p1 = RodaliesPulse("http://p1.test", transport=httpx.MockTransport(spy_p1))
    loop = Intake(p1, send, settings(), now=lambda: NOW)
    assert await loop.poll_once() == 2
    assert len(p1_headers) == 1
    assert p1_headers[0].startswith("00-")
    assert len(submit_traces) == 2
    assert all(tid is not None and len(tid) == 32 for tid in submit_traces)
    # Each incident submitted gets its own root trace id, distinct from the poll and each other.
    poll_trace_id = p1_headers[0].split("-")[1]
    assert submit_traces[0] != submit_traces[1]
    assert poll_trace_id not in submit_traces
