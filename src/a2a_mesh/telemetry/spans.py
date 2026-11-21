"""The span shapes the Python side emits (docs/observability.md), with fixed-code errors.

GenAI conventions (semantic-conventions-genai, Development): ``invoke_agent <agent>`` around an
agent's request handling, ``execute_tool <tool>`` around an MCP tool call and ``chat <model>``
around a model call, which also carries the Observatory (P3) contract (``observatory.cost.usd``,
``observatory.feature``). A2A calls are ``a2a.client`` spans named after the method. A failure is
recorded as ``error.type`` (the exception's class name) with an error status and no description:
an exception message may echo untrusted text, so it never reaches a span.
"""

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Final

import httpx
from opentelemetry import propagate, trace
from opentelemetry.trace import Span, SpanKind, StatusCode
from opentelemetry.util.types import AttributeValue

from a2a_mesh import __version__
from a2a_mesh.telemetry.metrics import A2A_ERRORS, LLM_COST, SIDE_EFFECTS, TOKEN_USAGE

__all__ = [
    "TRACER",
    "a2a_client",
    "ainject_trace",
    "chat",
    "current_trace_id",
    "execute_tool",
    "fail",
    "inject_trace",
    "invoke_agent",
    "record_side_effect",
    "record_usage",
    "side_effect",
    "span",
]

TRACER: Final = "a2a_mesh"


def fail(current: Span, code: str) -> None:
    """Mark ``current`` failed with a fixed code; the status gets no description."""
    current.set_attribute("error.type", code)
    current.set_status(StatusCode.ERROR)


@contextmanager
def span(
    name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Mapping[str, AttributeValue] | None = None,
) -> Iterator[Span]:
    """A current span that records a failure as ``error.type`` and never its message."""
    tracer = trace.get_tracer(TRACER, __version__)
    with tracer.start_as_current_span(
        name,
        kind=kind,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except BaseException as error:
            fail(current, type(error).__name__)
            raise


def invoke_agent(agent: str, version: str) -> AbstractContextManager[Span]:
    """``invoke_agent <agent>``: one agent's handling of one request."""
    return span(
        f"invoke_agent {agent}",
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": agent,
            "gen_ai.agent.version": version,
        },
    )


def execute_tool(tool: str, *, kind: SpanKind = SpanKind.INTERNAL) -> AbstractContextManager[Span]:
    """``execute_tool <tool>``: one MCP tool call, on the client or the server side."""
    return span(
        f"execute_tool {tool}",
        kind=kind,
        attributes={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool},
    )


def chat(model: str, feature: str, provider: str) -> AbstractContextManager[Span]:
    """``chat <model>`` for one model call; ``record_usage`` adds what the answer cost."""
    return span(
        f"chat {model}",
        kind=SpanKind.CLIENT,
        attributes={
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "observatory.feature": feature,
        },
    )


def record_usage(
    current: Span,
    *,
    request_model: str,
    response_model: str,
    feature: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
) -> None:
    """The answer's model, tokens and cost on the chat span and in the LLM metrics."""
    current.set_attributes(
        {
            "gen_ai.response.model": response_model,
            "gen_ai.usage.input_tokens": input_tokens,
            "gen_ai.usage.output_tokens": output_tokens,
            "observatory.cost.usd": cost_usd,
        }
    )
    labels = {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": request_model,
        "gen_ai.response.model": response_model,
        "observatory.feature": feature,
    }
    TOKEN_USAGE.record(input_tokens, {**labels, "gen_ai.token.type": "input"})
    TOKEN_USAGE.record(output_tokens, {**labels, "gen_ai.token.type": "output"})
    LLM_COST.add(cost_usd, labels)


def side_effect(skill: str) -> AbstractContextManager[Span]:
    """A span for one approved side effect (``publish_notice`` or ``open_ticket``)."""
    return span(skill, attributes={"mesh.skill": skill})


def record_side_effect(current: Span, skill: str, result: str, *, failed: bool = False) -> None:
    """Record a fixed ``mesh.result`` code on a side-effect span and in ``mesh.side_effects``."""
    current.set_attribute("mesh.result", result)
    if failed:
        fail(current, result)
    SIDE_EFFECTS.add(1, {"mesh.skill": skill, "mesh.result": result})


@contextmanager
def a2a_client(method: str, agent: str) -> Iterator[Span]:
    """An ``a2a.client`` span named after the A2A method; a failure also counts in A2A errors."""
    attributes = {
        "a2a.method.name": method,
        "a2a.protocol.version": "1.0",
        "gen_ai.agent.name": agent,
    }
    with span(method, kind=SpanKind.CLIENT, attributes=attributes) as current:
        try:
            yield current
        except BaseException as error:
            A2A_ERRORS.add(1, {"a2a.method.name": method, "error.type": type(error).__name__})
            raise


def current_trace_id() -> str | None:
    """The current trace id as 32 hex digits, or None outside a recorded trace."""
    context = trace.get_current_span().get_span_context()
    return trace.format_trace_id(context.trace_id) if context.is_valid else None


def inject_trace(request: httpx.Request) -> None:
    """An httpx request hook: the current W3C ``traceparent`` (and ``tracestate``) go along."""
    propagate.inject(request.headers)


async def ainject_trace(request: httpx.Request) -> None:
    """``inject_trace`` for an ``httpx.AsyncClient``, whose hooks must be coroutines."""
    inject_trace(request)
