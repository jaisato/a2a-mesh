"""A2A server spans for ``a2a-sdk``: ``a2a.server`` named after the method, then ``invoke_agent``.

The SDK's own instrumentation names spans after its functions and is switched off
(``OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false``, set by ``a2a_mesh.telemetry``). This handler
continues the caller's W3C trace from the request headers the JSON-RPC dispatcher keeps in the call
context, opens ``SendMessage`` or ``GetTask`` (``a2a.method.name``, the task id and its state) and,
for a message, ``invoke_agent <agent>`` around the agent's executor. A failure is its error class in
``error.type`` and in the A2A errors metric.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import TaskStore
from a2a.types import AgentCard, GetTaskRequest, Message, SendMessageRequest, Task, TaskState
from opentelemetry import context as otel_context
from opentelemetry import propagate
from opentelemetry.trace import Span, SpanKind

from a2a_mesh.telemetry.metrics import A2A_ERRORS
from a2a_mesh.telemetry.spans import invoke_agent, span

__all__ = ["TracedRequestHandler"]


@contextmanager
def _server_span(method: str, call: ServerCallContext) -> Iterator[Span]:
    headers = call.state.get("headers")
    token = otel_context.attach(propagate.extract(headers if isinstance(headers, dict) else {}))
    try:
        with span(
            method,
            kind=SpanKind.SERVER,
            attributes={"a2a.method.name": method, "a2a.protocol.version": "1.0"},
        ) as current:
            try:
                yield current
            except BaseException as error:
                A2A_ERRORS.add(1, {"a2a.method.name": method, "error.type": type(error).__name__})
                raise
    finally:
        otel_context.detach(token)


def _task(current: Span, result: Task | Message | None) -> None:
    if isinstance(result, Task):
        current.set_attributes(
            {"a2a.task.id": result.id, "a2a.task.state": TaskState.Name(result.status.state)}
        )


class TracedRequestHandler(DefaultRequestHandler):
    """``DefaultRequestHandler`` with the mesh's A2A server and ``invoke_agent`` spans."""

    def __init__(
        self, *, agent_executor: AgentExecutor, task_store: TaskStore, agent_card: AgentCard
    ) -> None:
        super().__init__(
            agent_executor=agent_executor, task_store=task_store, agent_card=agent_card
        )
        self._agent = (agent_card.name, agent_card.version)

    async def on_message_send(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        with _server_span("SendMessage", context) as current, invoke_agent(*self._agent):
            result: Message | Task = await self._dispatch_message(params, context)
            _task(current, result)
            return result

    async def _dispatch_message(
        self, params: SendMessageRequest, context: ServerCallContext
    ) -> Message | Task:
        result: Message | Task = await super().on_message_send(params, context)
        return result

    async def on_get_task(self, params: GetTaskRequest, context: ServerCallContext) -> Task | None:
        with _server_span("GetTask", context) as current:
            result: Task | None = await super().on_get_task(params, context)
            _task(current, result)
            return result
