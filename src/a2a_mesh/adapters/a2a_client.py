"""Typed A2A v1.0 client over ``a2a-sdk``'s JSON-RPC transport, for delegating one skill call.

The client always sends ``A2A-Version: 1.0`` (without it a server silently falls back to 0.3), so
it builds the transport itself instead of letting ``ClientFactory`` pick the 0.3 compat transport
for a card that advertises it; the registry only hands out 1.x interfaces anyway. When configured
with an OAuth2 ``ClientCredentialsTokenSource``, every ``SendMessage`` and ``GetTask`` attaches a
per-call ``Authorization: Bearer <token>`` scoped to ``a2a:<skill>`` via ``ClientCallContext``
without mutating shared HTTP client headers across concurrent calls.

One call sends one ``DataPart`` validated against the skill's input contract, waits for a terminal
task state within a timeout, validates every returned artifact against the output contract and reads
the agent's ``mesh.usage`` (``usage.v1``) from the task metadata. A caller that recorded the remote
task id (a retried Temporal activity) passes it back: the client then follows that task with
``GetTask`` and only sends the message again if the agent does not know it.
"""

import asyncio
import functools
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import httpx
from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.types import (
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, VERSION_HEADER
from a2a.utils.errors import A2AError, TaskNotFoundError
from google.protobuf import json_format, struct_pb2

from a2a_mesh.contracts import ContractError, validate
from a2a_mesh.registry import AgentEndpoint
from a2a_mesh.security import ClientCredentialsTokenSource, OAuth2TokenError
from a2a_mesh.telemetry.spans import a2a_client, ainject_trace

__all__ = [
    "REASON_METADATA_KEY",
    "SKILL_METADATA_KEY",
    "USAGE_METADATA_KEY",
    "A2AClient",
    "AgentRejected",
    "AgentUnavailable",
    "Delegation",
    "InvalidAgentOutput",
    "from_struct",
    "to_value",
]

SKILL_METADATA_KEY: Final = "mesh.skill"
USAGE_METADATA_KEY: Final = "mesh.usage"
REASON_METADATA_KEY: Final = "mesh.reason"
_REASON: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")  # a code, never free text the agent echoes
_JSON: Final = "application/json"
_TERMINAL: Final = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
        TaskState.TASK_STATE_INPUT_REQUIRED,
        TaskState.TASK_STATE_AUTH_REQUIRED,
    }
)


class AgentUnavailable(Exception):  # noqa: N818 - the delegation error names of the design
    """The agent could not be reached or did not finish in time."""


class AgentRejected(Exception):  # noqa: N818 - the delegation error names of the design
    """The agent answered with an A2A error, HTTP 401/403 or ended the task non-completed.

    ``reason`` is the agent's fixed reason code (task metadata ``mesh.reason``) when it sent one.
    """

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class InvalidAgentOutput(Exception):  # noqa: N818 - the delegation error names of the design
    """The agent's artifacts or usage broke their contracts (the values are never echoed)."""


@dataclass(frozen=True, slots=True)
class Delegation:
    task_id: str
    outputs: tuple[dict[str, Any], ...]
    usage: dict[str, Any] | None


def _integral(value: Any) -> Any:
    # protobuf Struct numbers are doubles: give integers back their JSON form (20, not 20.0).
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _integral(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_integral(item) for item in value]
    return value


def to_value(payload: Mapping[str, Any]) -> struct_pb2.Value:
    return json_format.ParseDict(dict(payload), struct_pb2.Value())


def from_struct(message: struct_pb2.Value | struct_pb2.Struct) -> Any:
    return _integral(json_format.MessageToDict(message))


async def _known(
    transport: JsonRpcTransport,
    task_id: str,
    context: ClientCallContext | None,
) -> Task | None:
    """The remote task, or None when the agent does not know it (it never received the message)."""
    try:
        return await transport.get_task(GetTaskRequest(id=task_id), context=context)
    except TaskNotFoundError:
        return None


class A2AClient:
    """One ``httpx`` client with the version header pinned, shared by every delegation."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        token_source: ClientCredentialsTokenSource | None = None,
        timeout_seconds: float = 60.0,
        poll_seconds: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = httpx.AsyncClient(
            headers={VERSION_HEADER: PROTOCOL_VERSION_1_0},
            transport=transport,
            timeout=timeout_seconds,
            event_hooks={"request": [ainject_trace]},  # W3C traceparent on every call
        )
        self._token_source = token_source
        self._timeout = timeout_seconds
        self._poll = poll_seconds
        self._clock = clock

    async def aclose(self) -> None:
        await self._http.aclose()
        if self._token_source is not None:
            await self._token_source.aclose()

    async def _call_context(self, endpoint: AgentEndpoint, skill: str) -> ClientCallContext | None:
        if self._token_source is None:
            return None
        try:
            bearer = await self._token_source.token(scope=f"a2a:{skill}")
        except OAuth2TokenError as error:
            raise AgentUnavailable(f"{endpoint.name} token unavailable: {error.code}") from None
        return ClientCallContext(service_parameters={"Authorization": f"Bearer {bearer}"})

    async def call(
        self,
        endpoint: AgentEndpoint,
        skill: str,
        payload: Mapping[str, Any],
        *,
        input_contract: str,
        output_contract: str,
        message_id: str,
        task_id: str | None = None,
        on_task: Callable[[str], Awaitable[None]] | None = None,
    ) -> Delegation:
        """Send (or resume ``task_id``) and wait; ``on_task`` hears the remote task id first."""
        transport, request = self._request(
            endpoint, skill, payload, input_contract=input_contract, message_id=message_id
        )
        deadline = self._clock() + self._timeout
        task = None
        if task_id is not None:
            ctx = await self._call_context(endpoint, skill)
            task = await self._guard(
                endpoint, lambda: _known(transport, task_id, ctx), deadline, "GetTask"
            )
        if task is None:
            ctx = await self._call_context(endpoint, skill)
            response = await self._guard(
                endpoint,
                lambda: transport.send_message(request, context=ctx),
                deadline,
                "SendMessage",
            )
            if not response.HasField("task"):
                raise InvalidAgentOutput(f"{endpoint.name} answered without a task")
            task = response.task
        if on_task is not None:
            await on_task(task.id)
        while task.status.state not in _TERMINAL:
            if self._clock() >= deadline:
                raise AgentUnavailable(f"{endpoint.name} did not finish {skill} in time")
            await asyncio.sleep(self._poll)
            ctx = await self._call_context(endpoint, skill)
            poll = functools.partial(transport.get_task, GetTaskRequest(id=task.id), context=ctx)
            task = await self._guard(endpoint, poll, deadline, "GetTask")
        if task.status.state != TaskState.TASK_STATE_COMPLETED:
            reason = self._reason(task)
            raise AgentRejected(
                f"{endpoint.name} ended {skill} as {TaskState.Name(task.status.state)}"
                + (f": {reason}" if reason else ""),
                reason,
            )
        return Delegation(
            task.id, self._outputs(endpoint, task, output_contract), self._usage(task)
        )

    async def submit(
        self,
        endpoint: AgentEndpoint,
        skill: str,
        payload: Mapping[str, Any],
        *,
        input_contract: str,
        message_id: str,
    ) -> str:
        """Hand off work without waiting for it (an incident the agent runs durably): send once
        and return the task id, or raise if the agent refused it at once."""
        transport, request = self._request(
            endpoint, skill, payload, input_contract=input_contract, message_id=message_id
        )
        deadline = self._clock() + self._timeout
        ctx = await self._call_context(endpoint, skill)
        response = await self._guard(
            endpoint,
            lambda: transport.send_message(request, context=ctx),
            deadline,
            "SendMessage",
        )
        if not response.HasField("task"):
            raise InvalidAgentOutput(f"{endpoint.name} answered without a task")
        state = response.task.status.state
        if state in _TERMINAL and state != TaskState.TASK_STATE_COMPLETED:
            raise AgentRejected(f"{endpoint.name} ended {skill} as {TaskState.Name(state)}")
        return str(response.task.id)

    def _request(
        self,
        endpoint: AgentEndpoint,
        skill: str,
        payload: Mapping[str, Any],
        *,
        input_contract: str,
        message_id: str,
    ) -> tuple[JsonRpcTransport, SendMessageRequest]:
        validate(input_contract, payload)  # our own input: a violation here is a bug, not the agent
        transport = JsonRpcTransport(self._http, endpoint.card, endpoint.url, is_shared_httpx=True)
        request = SendMessageRequest(
            message=Message(
                message_id=message_id,
                role=Role.ROLE_USER,
                parts=[Part(data=to_value(payload), media_type=_JSON)],
                metadata=json_format.ParseDict({SKILL_METADATA_KEY: skill}, struct_pb2.Struct()),
            ),
            configuration=SendMessageConfiguration(accepted_output_modes=[_JSON]),
        )
        return transport, request

    async def _guard[T](
        self,
        endpoint: AgentEndpoint,
        call: Callable[[], Awaitable[T]],
        deadline: float,
        method: str,
    ) -> T:
        """One SDK call (A2A ``method``) within what is left of the deadline, every failure typed
        and the call an ``a2a.client`` span."""
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise AgentUnavailable(f"{endpoint.name} did not answer in time")
        with a2a_client(method, endpoint.name) as span:
            result = await self._typed(endpoint, call, remaining)
            task = result if isinstance(result, Task) else getattr(result, "task", None)
            if isinstance(task, Task) and task.id:
                span.set_attributes(
                    {"a2a.task.id": task.id, "a2a.task.state": TaskState.Name(task.status.state)}
                )
            return result

    @staticmethod
    async def _typed[T](
        endpoint: AgentEndpoint, call: Callable[[], Awaitable[T]], remaining: float
    ) -> T:
        try:
            result: T = await asyncio.wait_for(call(), remaining)
        except json_format.Error as error:
            # A JSON-RPC result that is not a SendMessageResponse/Task (a string, a list, wrong
            # field types) fails in the SDK's protobuf parsing.
            raise InvalidAgentOutput(f"{endpoint.name} sent a malformed result") from error
        except A2AClientError as error:
            cause = error.__cause__
            if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in {
                401,
                403,
            }:
                code = cause.response.status_code
                raise AgentRejected(
                    f"{endpoint.name} rejected authentication ({code})",
                    reason=f"http_{code}",
                ) from None
            raise AgentUnavailable(f"{endpoint.name} unavailable: {type(error).__name__}") from None
        except TimeoutError as error:
            raise AgentUnavailable(
                f"{endpoint.name} unavailable: {type(error).__name__}"
            ) from error
        except A2AError as error:
            raise AgentRejected(
                f"{endpoint.name} rejected the call: {type(error).__name__}"
            ) from error
        return result

    @staticmethod
    def _outputs(endpoint: AgentEndpoint, task: Task, contract: str) -> tuple[dict[str, Any], ...]:
        outputs: list[dict[str, Any]] = []
        for artifact in task.artifacts:
            for part in artifact.parts:
                if not part.HasField("data"):
                    raise InvalidAgentOutput(f"{endpoint.name} returned a non-data part")
                value = from_struct(part.data)
                try:
                    validate(contract, value)
                except ContractError as error:
                    raise InvalidAgentOutput(f"{endpoint.name} broke {contract}: {error}") from None
                outputs.append(value)
        if not outputs:
            raise InvalidAgentOutput(f"{endpoint.name} returned no artifacts")
        return tuple(outputs)

    @staticmethod
    def _reason(task: Task) -> str | None:
        metadata = from_struct(task.metadata) if task.HasField("metadata") else {}
        reason = metadata.get(REASON_METADATA_KEY)
        return reason if isinstance(reason, str) and _REASON.fullmatch(reason) else None

    @staticmethod
    def _usage(task: Task) -> dict[str, Any] | None:
        metadata = from_struct(task.metadata) if task.HasField("metadata") else {}
        usage = metadata.get(USAGE_METADATA_KEY)
        if usage is None:
            return None
        try:
            validate("usage.v1", usage)
        except ContractError as error:
            raise InvalidAgentOutput(f"usage broke usage.v1: {error}") from None
        return dict(usage)
