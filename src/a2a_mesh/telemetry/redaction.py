"""The allowlist every exported span obeys: prompts and completions never reach a trace.

Observatory's ``redact.py`` deletes the content keys it knows (``gen_ai.prompt``,
``gen_ai.input.messages``...). Here it is the other way round: a span keeps only the attribute keys
listed below, so a library that starts recording bodies, arguments or messages cannot leak them.
On top of that, string values must look like an identifier or a code (no spaces, bounded length)
and are scrubbed of NIF, NIE and IBAN shapes as Observatory does; events keep only their name and
``exception.type``; status descriptions are cleared, because an exception message may echo
untrusted text (errors travel as ``error.type``, a fixed code). The same rules apply to resource
and link attributes and, with a View, to metric attributes.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Final

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Link, Status, StatusCode
from opentelemetry.util.types import AttributeValue

__all__ = [
    "DROP_EVENT_NAMES",
    "EVENT_KEYS",
    "METRIC_KEYS",
    "REDACTED",
    "RESOURCE_KEYS",
    "SPAN_KEYS",
    "RedactingSpanExporter",
    "redact_attributes",
    "redact_span",
    "safe_name",
    "safe_value",
]

REDACTED: Final = "redacted"

RESOURCE_KEYS: Final = frozenset(
    {
        "deployment.environment.name",
        "service.name",
        "service.namespace",
        "service.version",
        "telemetry.sdk.language",
        "telemetry.sdk.name",
        "telemetry.sdk.version",
    }
)

# Every key a span of this repository may carry, in Python, Java and Go (docs/observability.md).
SPAN_KEYS: Final = frozenset(
    {
        # A2A semantic conventions (semantic-conventions-genai, Development).
        "a2a.method.name",
        "a2a.protocol.version",
        "a2a.task.id",
        "a2a.task.state",
        # GenAI semantic conventions (Development): agents, workflows, tools and model calls.
        "gen_ai.agent.id",
        "gen_ai.agent.name",
        "gen_ai.agent.version",
        "gen_ai.operation.name",
        "gen_ai.provider.name",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.tool.name",
        "gen_ai.tool.type",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        # MCP semantic conventions, as the mcp SDK records them.
        "jsonrpc.request.id",
        "mcp.method.name",
        "mcp.protocol.version",
        "rpc.response.status_code",
        # The portfolio's Observatory (P3) contract.
        "observatory.cost.usd",
        "observatory.feature",
        "observatory.route",
        # Side effects and incident outcomes: fixed codes only.
        "mesh.outcome",
        "mesh.result",
        "mesh.skill",
        "mesh.stage",
        # Transport and errors.
        "error.type",
        "server.address",
        "server.port",
        # Temporal's tracing interceptor: ids, never payloads.
        "temporalActivityID",
        "temporalRunID",
        "temporalUpdateID",
        "temporalWorkflowID",
    }
)

EVENT_KEYS: Final = frozenset({"exception.type"})
DROP_EVENT_NAMES: Final = frozenset(
    {"gen_ai.content.prompt", "gen_ai.content.completion", "gen_ai.choice"}
)

# The attributes the mesh's own instruments use (telemetry.metrics); a View keeps only these.
METRIC_KEYS: Final = frozenset(
    {
        "a2a.method.name",
        "error.type",
        "gen_ai.operation.name",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.token.type",
        "mesh.outcome",
        "mesh.reason",
        "mesh.result",
        "mesh.skill",
        "mesh.stage",
        "observatory.feature",
    }
)

# An identifier or a code: model and tool names, task and workflow ids, states, error classes.
_VALUE: Final = re.compile(r"[A-Za-z0-9_.:/@+-]{0,128}")
# Span names add spaces ("chat fake-scripted", "tools/call get_weather") and nothing else.
_NAME: Final = re.compile(r"[A-Za-z0-9_.:/@+ -]{1,128}")
# The identity shapes Observatory scrubs (redact.py): NIF, NIE and Spanish IBAN (word-bounded so
# random hex UUIDs like f52588672d68 do not collide with 8 digits + [a-f]).
_IDENTITY: Final = re.compile(r"\b(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z]|ES\d{22})\b", re.IGNORECASE)


def safe_value(value: str) -> str:
    """A short identifier or code without free text or Spanish identity shapes, or ``redacted``."""
    return value if _VALUE.fullmatch(value) and not _IDENTITY.search(value) else REDACTED


def _value(value: AttributeValue) -> AttributeValue:
    if isinstance(value, str):
        return safe_value(value)
    if isinstance(value, bool | int | float):
        return value
    if isinstance(value, list | tuple):
        return tuple(REDACTED if isinstance(item, str) else item for item in value)
    return REDACTED


def redact_attributes(
    attributes: Mapping[str, AttributeValue] | None, allowed: frozenset[str] = SPAN_KEYS
) -> dict[str, AttributeValue]:
    """Only the allowed keys, each with a value that cannot carry text."""
    return {key: _value(value) for key, value in (attributes or {}).items() if key in allowed}


def safe_name(name: str) -> str:
    """A span name that reads as an operation and a target, or ``redacted``."""
    return name if _NAME.fullmatch(name) and not _IDENTITY.search(name) else REDACTED


def _event(event: Event) -> Event:
    return Event(
        event.name if event.name == "exception" else safe_name(event.name),
        redact_attributes(event.attributes, EVENT_KEYS),
        event.timestamp,
    )


def _link(link: Link) -> Link:
    return Link(link.context, redact_attributes(link.attributes))


def _resource(resource: Resource) -> Resource:
    return Resource(redact_attributes(resource.attributes, RESOURCE_KEYS), resource.schema_url)


def redact_span(span: ReadableSpan) -> ReadableSpan:
    """A copy of ``span`` with every rule of the allowlist applied."""
    status = span.status
    return ReadableSpan(
        name=safe_name(span.name),
        context=span.context,
        parent=span.parent,
        resource=_resource(span.resource),
        attributes=redact_attributes(span.attributes),
        events=[_event(event) for event in span.events if event.name not in DROP_EVENT_NAMES],
        links=[_link(link) for link in span.links],
        kind=span.kind,
        status=Status(status.status_code) if status.status_code is StatusCode.ERROR else status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingSpanExporter(SpanExporter):
    """Applies the allowlist to every span before ``inner`` sees it (OTLP or in-memory)."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([redact_span(span) for span in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)
