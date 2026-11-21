"""The span allowlist: unknown keys, free text, identity shapes and error messages never leave."""

from collections.abc import Sequence

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode

from a2a_mesh.telemetry.redaction import (
    REDACTED,
    RESOURCE_KEYS,
    SPAN_KEYS,
    RedactingSpanExporter,
    redact_attributes,
    redact_span,
    safe_name,
)

# Observatory's redact.py DROP_KEYS and the content attributes its collector deletes.
OBSERVATORY_CONTENT = {
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.prompt",
    "gen_ai.completion",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "input.value",
    "output.value",
    "prompt",
    "response",
    "llm.input",
    "llm.output",
}
CONTEXT = SpanContext(trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736, span_id=0x1, is_remote=False)


def _span(**overrides: object) -> ReadableSpan:
    fields: dict[str, object] = {
        "name": "chat fake-scripted",
        "context": CONTEXT,
        "attributes": {
            "gen_ai.request.model": "fake-scripted",
            "gen_ai.usage.input_tokens": 120,
            "observatory.cost.usd": 0.0004,
            "gen_ai.prompt": "El cliente tiene NIF 12345678Z.",
            "http.url": "http://comms-agent:8080/?token=secret",
        },
        "events": [
            Event(
                "exception",
                {"exception.type": "ValueError", "exception.message": "secret incident text"},
                1,
            ),
            Event("gen_ai.content.prompt", {"prompt": "NIF 12345678Z"}, 2),
            Event("mesh.checkpoint", {"detail": "free text"}, 3),
        ],
        "links": [Link(CONTEXT, {"temporalWorkflowID": "incident-1", "note": "free text"})],
        "kind": SpanKind.CLIENT,
        "status": Status(StatusCode.ERROR, "ValueError: secret incident text"),
        "resource": Resource(
            {"service.name": "mesh-diagnosis-worker", "host.name": "laptop", "user": "jairo"}
        ),
        "start_time": 1,
        "end_time": 2,
    }
    fields.update(overrides)
    return ReadableSpan(**fields)  # type: ignore[arg-type]


def test_no_content_attribute_of_observatory_is_ever_allowed() -> None:
    assert not OBSERVATORY_CONTENT & SPAN_KEYS
    assert not any(key.endswith((".prompt", ".completion", ".messages")) for key in SPAN_KEYS)


def test_only_allowlisted_keys_survive_with_identifier_values() -> None:
    redacted = redact_span(_span())
    assert dict(redacted.attributes or {}) == {
        "gen_ai.request.model": "fake-scripted",
        "gen_ai.usage.input_tokens": 120,
        "observatory.cost.usd": 0.0004,
    }
    assert dict(redacted.resource.attributes) == {"service.name": "mesh-diagnosis-worker"}
    assert set(redacted.resource.attributes) <= RESOURCE_KEYS
    assert [dict(link.attributes or {}) for link in redacted.links] == [
        {"temporalWorkflowID": "incident-1"}
    ]


def test_events_keep_their_name_and_exception_type_only() -> None:
    events = redact_span(_span()).events
    assert [(e.name, dict(e.attributes or {})) for e in events] == [
        ("exception", {"exception.type": "ValueError"}),
        ("mesh.checkpoint", {}),
    ]


def test_an_error_keeps_its_status_but_never_its_description() -> None:
    redacted = redact_span(_span())
    assert redacted.status.status_code is StatusCode.ERROR
    assert redacted.status.description is None
    ok = redact_span(_span(status=Status(StatusCode.OK)))
    assert ok.status.status_code is StatusCode.OK


def test_identity_and_kept_fields_are_preserved() -> None:
    original = _span()
    redacted = redact_span(original)
    assert (redacted.context, redacted.kind, redacted.start_time, redacted.end_time) == (
        original.context,
        original.kind,
        original.start_time,
        original.end_time,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("incident-3f2a9c01b2d4e5f6", "incident-3f2a9c01b2d4e5f6"),
        ("2859eab8-8458-4a3e-972e-f52588672d68", "2859eab8-8458-4a3e-972e-f52588672d68"),
        ("TASK_STATE_COMPLETED", "TASK_STATE_COMPLETED"),
        ("openai/gpt-4o-mini", "openai/gpt-4o-mini"),
        ("free text with spaces", REDACTED),
        ("12345678Z", REDACTED),  # a NIF
        ("X1234567L", REDACTED),  # a NIE
        ("ES9121000418450200051332", REDACTED),  # an IBAN
        ("x" * 129, REDACTED),
        (7, 7),
        (True, True),
        (("a", 1), (REDACTED, 1)),
    ],
)
def test_attribute_values_are_codes_or_numbers(value: object, expected: object) -> None:
    assert redact_attributes({"gen_ai.agent.id": value}) == {"gen_ai.agent.id": expected}  # type: ignore[dict-item]


def test_unknown_value_types_are_redacted() -> None:
    assert redact_attributes({"gen_ai.agent.id": {"a": 1}}) == {"gen_ai.agent.id": REDACTED}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("tools/call get_weather", "tools/call get_weather"),
        ("RunActivity:gather_context", "RunActivity:gather_context"),
        ("tools/call <script>alert(1)</script>", REDACTED),
        ("invoke_agent 12345678Z", REDACTED),
        ("", REDACTED),
    ],
)
def test_span_names_read_as_operation_and_target(name: str, expected: str) -> None:
    assert safe_name(name) == expected


class _Recording(SpanExporter):
    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []
        self.calls: list[str] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        self.calls.append(f"flush {timeout_millis}")
        return True


def test_the_exporter_hands_on_only_redacted_spans() -> None:
    inner = _Recording()
    exporter = RedactingSpanExporter(inner)
    assert exporter.export([_span()]) is SpanExportResult.SUCCESS
    assert "gen_ai.prompt" not in (inner.spans[0].attributes or {})
    assert exporter.force_flush(5) is True
    exporter.shutdown()
    assert inner.calls == ["flush 5", "shutdown"]
