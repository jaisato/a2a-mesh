import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from a2a_mesh.adapters.a2a_client import (
    A2AClient,
    AgentRejected,
    AgentUnavailable,
    InvalidAgentOutput,
)
from a2a_mesh.contracts import ContractError
from a2a_mesh.registry import AgentEndpoint
from tests.support.agents import comms_endpoint
from tests.support.cards import build_card
from tests.support.fake_comms import BASE, FakeComms

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "contracts/fixtures/draft-notice-input.v1/valid/r2n-ca-es-all-channels.json"
)


@pytest.fixture
def payload() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return loaded


async def _call(client: A2AClient, endpoint: AgentEndpoint, payload: dict[str, Any]) -> Any:
    return await client.call(
        endpoint,
        "draft_notice",
        payload,
        input_contract="draft-notice-input.v1",
        output_contract="notice-draft.v1",
        message_id=f"msg-{payload['action_id']}",
    )


@pytest.mark.anyio
async def test_delegation_returns_validated_drafts_and_usage(payload: dict[str, Any]) -> None:
    fake = FakeComms()
    transport = fake.transport()
    client = A2AClient(transport=transport)
    result = await _call(client, await comms_endpoint(fake, transport), payload)
    await client.aclose()

    assert [draft["language"] for draft in result.outputs] == payload["languages"]
    assert all(draft["action_id"] == payload["action_id"] for draft in result.outputs)
    assert result.outputs[0]["lines"] == payload["incident"]["lines"]
    assert result.usage == {
        "model": "fake-comms",
        "input_tokens": 300,
        "output_tokens": 240,
        "cost_usd": 0,
    }
    assert fake.requests == [payload]
    assert fake.headers[0]["a2a-version"] == "1.0"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "error", "match"),
    [
        ("fail", AgentRejected, "TASK_STATE_FAILED"),
        ("invalid", InvalidAgentOutput, r"notice-draft\.v1"),
        ("no-artifacts", InvalidAgentOutput, "no artifacts"),
        ("bad-usage", InvalidAgentOutput, r"usage\.v1"),
        ("non-data", InvalidAgentOutput, "non-data part"),
    ],
)
async def test_bad_agent_behaviour_is_typed(
    payload: dict[str, Any], mode: str, error: type[Exception], match: str
) -> None:
    fake = FakeComms(mode=mode)
    transport = fake.transport()
    client = A2AClient(transport=transport)
    with pytest.raises(error, match=match):
        await _call(client, await comms_endpoint(fake, transport), payload)


@pytest.mark.anyio
async def test_invalid_input_is_refused_before_sending(payload: dict[str, Any]) -> None:
    fake = FakeComms()
    transport = fake.transport()
    client = A2AClient(transport=transport)
    endpoint = await comms_endpoint(fake, transport)
    with pytest.raises(ContractError):
        await _call(client, endpoint, {**payload, "languages": ["fr"]})
    assert fake.requests == []


def _endpoint() -> AgentEndpoint:
    card = build_card("comms-agent", f"{BASE}/", ["draft_notice"])
    return AgentEndpoint("comms-agent", f"{BASE}/", frozenset({"draft_notice"}), card)


def _scripted(results: list[Any], seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], **result})

    return httpx.MockTransport(handler)


def _task(state: str, **extra: Any) -> dict[str, Any]:
    return {"id": "t-1", "contextId": "c-1", "status": {"state": state}, **extra}


DRAFT = json.loads(
    (FIXTURE.parents[2] / "notice-draft.v1/valid/r2n-ca.json").read_text(encoding="utf-8")
)


@pytest.mark.anyio
async def test_working_tasks_are_polled_with_the_version_header(payload: dict[str, Any]) -> None:
    seen: list[httpx.Request] = []
    artifact = {"artifactId": "a-1", "parts": [{"data": DRAFT}]}
    results: list[Any] = [
        {"result": {"task": _task("TASK_STATE_WORKING")}},
        {"result": _task("TASK_STATE_WORKING")},
        {"result": _task("TASK_STATE_COMPLETED", artifacts=[artifact])},
    ]
    client = A2AClient(transport=_scripted(results, seen), poll_seconds=0)
    result = await _call(client, _endpoint(), payload)
    assert result.outputs == (DRAFT,)
    assert result.usage is None
    assert [json.loads(r.content)["method"] for r in seen] == ["SendMessage", "GetTask", "GetTask"]
    assert all(r.headers["A2A-Version"] == "1.0" for r in seen)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("results", "error", "match"),
    [
        ([{"error": {"code": -32602, "message": "bad params"}}], AgentRejected, "rejected"),
        ([httpx.ConnectError("refused")], AgentUnavailable, "unavailable"),
        (
            [{"result": {"message": {"messageId": "m", "role": "ROLE_AGENT"}}}],
            InvalidAgentOutput,
            "without a task",
        ),
        (
            [{"result": {"task": _task("TASK_STATE_INPUT_REQUIRED")}}],
            AgentRejected,
            "INPUT_REQUIRED",
        ),
    ],
)
async def test_protocol_failures_are_typed(
    payload: dict[str, Any], results: list[Any], error: type[Exception], match: str
) -> None:
    client = A2AClient(transport=_scripted(results, []))
    with pytest.raises(error, match=match):
        await _call(client, _endpoint(), payload)


@pytest.mark.anyio
async def test_a_task_that_never_finishes_times_out(payload: dict[str, Any]) -> None:
    working: Callable[[], dict[str, Any]] = lambda: {"result": _task("TASK_STATE_WORKING")}  # noqa: E731
    results: list[Any] = [{"result": {"task": _task("TASK_STATE_WORKING")}}] + [
        working() for _ in range(50)
    ]
    client = A2AClient(transport=_scripted(results, []), timeout_seconds=0.05, poll_seconds=0.01)
    with pytest.raises(AgentUnavailable, match="in time"):
        await _call(client, _endpoint(), payload)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "result",
    [
        "not a task",
        [1, 2],
        {"task": {"id": 5, "status": {"state": "TASK_STATE_COMPLETED"}}},
    ],
    ids=["string", "list", "id-wrong-type"],
)
async def test_malformed_results_are_invalid_output(payload: dict[str, Any], result: Any) -> None:
    client = A2AClient(transport=_scripted([{"result": result}], []))
    with pytest.raises(InvalidAgentOutput, match="malformed result"):
        await _call(client, _endpoint(), payload)


class _SlowGetTask(httpx.AsyncBaseTransport):
    """SendMessage answers WORKING at once; GetTask answers COMPLETED only after a second."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        if body["method"] == "SendMessage":
            result: dict[str, Any] = {"task": _task("TASK_STATE_WORKING")}
        else:
            await asyncio.sleep(1.0)
            artifact = {"artifactId": "a-1", "parts": [{"data": DRAFT}]}
            result = _task("TASK_STATE_COMPLETED", artifacts=[artifact])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})


@pytest.mark.anyio
async def test_each_call_only_gets_the_time_left_before_the_deadline(
    payload: dict[str, Any],
) -> None:
    ticks = iter([0.0, 0.0, 9.0, 9.95])  # deadline set, send, poll check, get_task

    client = A2AClient(
        transport=_SlowGetTask(), timeout_seconds=10, poll_seconds=0, clock=lambda: next(ticks)
    )
    with pytest.raises(AgentUnavailable, match="unavailable: TimeoutError"):
        await _call(client, _endpoint(), payload)


@pytest.mark.anyio
async def test_no_call_starts_after_the_deadline(payload: dict[str, Any]) -> None:
    seen: list[httpx.Request] = []
    client = A2AClient(
        transport=_scripted([], seen), timeout_seconds=1, clock=iter([0.0, 5.0]).__next__
    )
    with pytest.raises(AgentUnavailable, match="in time"):
        await _call(client, _endpoint(), payload)
    assert seen == []


@pytest.mark.anyio
async def test_a_recorded_task_is_followed_instead_of_sending_again(
    payload: dict[str, Any],
) -> None:
    fake = FakeComms()
    transport = fake.transport()
    client = A2AClient(transport=transport, poll_seconds=0)
    endpoint = await comms_endpoint(fake, transport)
    heard: list[str] = []

    async def record(task_id: str) -> None:
        heard.append(task_id)

    first = await client.call(
        endpoint,
        "draft_notice",
        payload,
        input_contract="draft-notice-input.v1",
        output_contract="notice-draft.v1",
        message_id="msg-1",
        on_task=record,
    )
    again = await client.call(
        endpoint,
        "draft_notice",
        payload,
        input_contract="draft-notice-input.v1",
        output_contract="notice-draft.v1",
        message_id="msg-1",
        task_id=heard[0],
        on_task=record,
    )
    await client.aclose()

    assert len(fake.requests) == 1  # the retry found the task: nothing was sent twice
    assert heard == [first.task_id, first.task_id]
    assert again.outputs == first.outputs


@pytest.mark.anyio
async def test_an_unknown_recorded_task_is_sent_again(payload: dict[str, Any]) -> None:
    fake = FakeComms()
    transport = fake.transport()
    client = A2AClient(transport=transport, poll_seconds=0)
    result = await client.call(
        await comms_endpoint(fake, transport),
        "draft_notice",
        payload,
        input_contract="draft-notice-input.v1",
        output_contract="notice-draft.v1",
        message_id="msg-1",
        task_id="never-received",
    )
    await client.aclose()

    assert len(fake.requests) == 1
    assert result.task_id != "never-received"


async def _submit(client: A2AClient, endpoint: AgentEndpoint, payload: dict[str, Any]) -> str:
    return await client.submit(
        endpoint,
        "draft_notice",
        payload,
        input_contract="draft-notice-input.v1",
        message_id=f"msg-{payload['action_id']}",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["TASK_STATE_WORKING", "TASK_STATE_SUBMITTED"])
async def test_submit_hands_off_without_waiting(payload: dict[str, Any], state: str) -> None:
    sent: list[httpx.Request] = []
    client = A2AClient(transport=_scripted([{"result": {"task": _task(state)}}], sent))
    assert await _submit(client, _endpoint(), payload)
    assert len(sent) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("result", "error", "match"),
    [
        (
            {"message": {"messageId": "m", "role": "ROLE_AGENT"}},
            InvalidAgentOutput,
            "without a task",
        ),
        ({"task": _task("TASK_STATE_REJECTED")}, AgentRejected, "REJECTED"),
        ({"task": _task("TASK_STATE_FAILED")}, AgentRejected, "FAILED"),
    ],
)
async def test_submit_reports_an_immediate_refusal(
    payload: dict[str, Any], result: dict[str, Any], error: type[Exception], match: str
) -> None:
    client = A2AClient(transport=_scripted([{"result": result}], []))
    with pytest.raises(error, match=match):
        await _submit(client, _endpoint(), payload)


@pytest.mark.anyio
async def test_submit_against_a_real_sdk_server(payload: dict[str, Any]) -> None:
    fake = FakeComms()
    transport = fake.transport()
    client = A2AClient(transport=transport)
    assert await _submit(client, await comms_endpoint(fake, transport), payload)
    await client.aclose()
    assert fake.requests == [payload]
    with pytest.raises(ContractError):
        await _submit(client, await comms_endpoint(fake, transport), {"action_id": "x"})


@pytest.mark.anyio
async def test_client_attaches_per_skill_bearer_without_mutating_shared_headers(
    payload: dict[str, Any],
) -> None:
    from urllib.parse import parse_qs

    from a2a_mesh.security import ClientCredentialsTokenSource

    token_scopes: list[str] = []

    def token_handler(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        scope = form["scope"]
        token_scopes.append(scope)
        return httpx.Response(
            200, json={"access_token": f"jwt-for-{scope.replace(':', '_')}", "expires_in": 300}
        )

    seen_auth: dict[str, str] = {}

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        skill = body["params"]["message"]["metadata"]["mesh.skill"]
        seen_auth[skill] = request.headers.get("authorization", "")
        artifact = {"artifactId": "a-1", "parts": [{"data": DRAFT}]}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"task": _task("TASK_STATE_COMPLETED", artifacts=[artifact])},
            },
        )

    source = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "diagnosis-worker",
        "worker-secret",
        transport=httpx.MockTransport(token_handler),
    )
    client = A2AClient(transport=httpx.MockTransport(rpc_handler), token_source=source)
    try:
        await asyncio.gather(
            client.call(
                _endpoint(),
                "draft_notice",
                payload,
                input_contract="draft-notice-input.v1",
                output_contract="notice-draft.v1",
                message_id="m-1",
            ),
            client.call(
                _endpoint(),
                "publish_notice",
                payload,
                input_contract="draft-notice-input.v1",
                output_contract="notice-draft.v1",
                message_id="m-2",
            ),
        )
        assert seen_auth == {
            "draft_notice": "Bearer jwt-for-a2a_draft_notice",
            "publish_notice": "Bearer jwt-for-a2a_publish_notice",
        }
        assert "authorization" not in {k.lower() for k in client._http.headers}
        assert sorted(token_scopes) == ["a2a:draft_notice", "a2a:publish_notice"]
    finally:
        await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403])
async def test_http_auth_failures_map_to_agent_rejected_not_unavailable(
    payload: dict[str, Any], status: int
) -> None:
    from a2a_mesh.security import ClientCredentialsTokenSource

    secret_token = "super-secret-jwt-token-value"
    source = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "diagnosis-worker",
        "worker-secret",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"access_token": secret_token, "expires_in": 300})
        ),
    )
    client = A2AClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(status, json={"title": "Denied", "code": "invalid_audience"})
        ),
        token_source=source,
    )
    try:
        with pytest.raises(AgentRejected, match=str(status)) as exc:
            await _call(client, _endpoint(), payload)
        assert exc.value.reason == f"http_{status}"
        assert secret_token not in str(exc.value)
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_oauth_token_failure_maps_to_agent_unavailable(payload: dict[str, Any]) -> None:
    from a2a_mesh.security import ClientCredentialsTokenSource

    source = ClientCredentialsTokenSource(
        "http://keycloak:8080/realms/mesh/protocol/openid-connect/token",
        "diagnosis-worker",
        "worker-secret",
        transport=httpx.MockTransport(lambda _: httpx.Response(503, text="keycloak down")),
    )
    client = A2AClient(transport=_scripted([], []), token_source=source)
    try:
        with pytest.raises(AgentUnavailable, match="token unavailable: token_request_failed"):
            await _call(client, _endpoint(), payload)
    finally:
        await client.aclose()
