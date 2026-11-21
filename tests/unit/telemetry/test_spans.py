"""Span helpers, metrics and provider wiring of ``a2a_mesh.telemetry``."""

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

from a2a_mesh.telemetry import build_providers, exports
from a2a_mesh.telemetry.spans import (
    a2a_client,
    chat,
    current_trace_id,
    execute_tool,
    inject_trace,
    invoke_agent,
    record_usage,
    span,
)
from tests.support.telemetry import Telemetry


def test_a_failure_is_its_class_name_and_never_its_message(telemetry: Telemetry) -> None:
    with pytest.raises(ValueError, match="secret"), span("work"):
        raise ValueError("secret incident text")
    (recorded,) = telemetry.raw.get_finished_spans()
    assert recorded.attributes == {"error.type": "ValueError"}
    assert recorded.status.status_code is StatusCode.ERROR
    assert recorded.status.description is None
    assert recorded.events == ()  # no exception event with the message


def test_agent_and_tool_spans_follow_the_genai_conventions(telemetry: Telemetry) -> None:
    with invoke_agent("diagnosis-agent", "0.1.0"), execute_tool("get_weather"):
        pass
    tool, agent = telemetry.raw.get_finished_spans()
    assert (agent.name, dict(agent.attributes or {})) == (
        "invoke_agent diagnosis-agent",
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "diagnosis-agent",
            "gen_ai.agent.version": "0.1.0",
        },
    )
    assert (tool.name, dict(tool.attributes or {})) == (
        "execute_tool get_weather",
        {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_weather"},
    )
    assert tool.parent is not None
    assert tool.parent.span_id == agent.context.span_id


def test_a_chat_span_carries_usage_cost_and_feature(telemetry: Telemetry) -> None:
    with chat("fake-llm", "diagnose", "fake") as current:
        record_usage(
            current,
            request_model="fake-llm",
            response_model="fake-scripted",
            feature="diagnose",
            input_tokens=120,
            output_tokens=40,
            cost_usd=0.0004,
        )
    (recorded,) = telemetry.raw.get_finished_spans()
    assert recorded.name == "chat fake-llm"
    assert recorded.kind is SpanKind.CLIENT
    assert dict(recorded.attributes or {}) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "fake",
        "gen_ai.request.model": "fake-llm",
        "gen_ai.response.model": "fake-scripted",
        "gen_ai.usage.input_tokens": 120,
        "gen_ai.usage.output_tokens": 40,
        "observatory.cost.usd": 0.0004,
        "observatory.feature": "diagnose",
    }
    points = telemetry.points()
    labels = {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": "fake-llm",
        "gen_ai.response.model": "fake-scripted",
        "observatory.feature": "diagnose",
    }
    assert sorted(points["gen_ai.client.token.usage"], key=str) == sorted(
        [
            ({**labels, "gen_ai.token.type": "input"}, 120),
            ({**labels, "gen_ai.token.type": "output"}, 40),
        ],
        key=str,
    )
    assert points["mesh.llm.cost"] == [(labels, 0.0004)]


def test_a_failed_a2a_call_counts_by_method_and_error_class(telemetry: Telemetry) -> None:
    with pytest.raises(TimeoutError), a2a_client("SendMessage", "comms-agent"):
        raise TimeoutError
    (recorded,) = telemetry.raw.get_finished_spans()
    assert (recorded.name, recorded.kind) == ("SendMessage", SpanKind.CLIENT)
    assert dict(recorded.attributes or {}) == {
        "a2a.method.name": "SendMessage",
        "a2a.protocol.version": "1.0",
        "gen_ai.agent.name": "comms-agent",
        "error.type": "TimeoutError",
    }
    assert telemetry.points()["mesh.a2a.errors"] == [
        ({"a2a.method.name": "SendMessage", "error.type": "TimeoutError"}, 1)
    ]


def test_the_trace_id_is_known_inside_a_span_only() -> None:
    assert current_trace_id() is None
    with span("run") as current:
        trace_id = current_trace_id()
    assert trace_id == trace.format_trace_id(current.get_span_context().trace_id)
    assert trace_id is not None
    assert len(trace_id) == 32


def test_requests_carry_the_w3c_traceparent() -> None:
    request = httpx.Request("POST", "http://comms-agent:8080/")
    with span("call") as current:
        inject_trace(request)
    context = current.get_span_context()
    assert request.headers["traceparent"] == (
        f"00-{trace.format_trace_id(context.trace_id)}-{trace.format_span_id(context.span_id)}"
        f"-{context.trace_flags:02x}"
    )


@pytest.mark.parametrize(
    ("env", "traces", "metrics"),
    [
        ({}, False, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": ""}, False, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318"}, True, True),
        (
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318",
                "OTEL_METRICS_EXPORTER": "none",
            },
            True,
            False,
        ),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True, False),
    ],
)
def test_exporters_exist_only_with_an_endpoint(
    env: dict[str, str], traces: bool, metrics: bool
) -> None:
    assert exports("TRACES", env) is traces
    assert exports("METRICS", env) is metrics
    tracer_provider, meter_provider = build_providers("mesh-tools", env)
    processors = tracer_provider._active_span_processor._span_processors
    assert any(isinstance(p, BatchSpanProcessor) for p in processors) is traces
    readers = meter_provider._metric_readers
    assert any(isinstance(r, PeriodicExportingMetricReader) for r in readers) is metrics
    tracer_provider.shutdown()
    meter_provider.shutdown()


def test_the_resource_names_the_process_and_its_environment() -> None:
    tracer_provider, meter_provider = build_providers("mesh-tools", {"MESH_ENV": "local"})
    attributes = tracer_provider.resource.attributes
    assert attributes["service.name"] == "mesh-tools"
    assert attributes["deployment.environment.name"] == "local"
    renamed, _ = build_providers("mesh-tools", {"OTEL_SERVICE_NAME": "mesh-tools-2"})
    assert renamed.resource.attributes["service.name"] == "mesh-tools-2"
    production, _ = build_providers("mesh-tools", {})
    assert production.resource.attributes["deployment.environment.name"] == "production"
    for provider in (tracer_provider, meter_provider, renamed, production):
        provider.shutdown()
