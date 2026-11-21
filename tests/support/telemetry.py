"""The suite's OpenTelemetry SDK (installed by ``tests/conftest.py``) and span helpers.

Every span goes to two in-memory exporters: ``raw`` (what the instrumentation recorded) and
``exported`` (after the allowlist, what would leave the process); metrics use delta temporality,
so ``points()`` returns what was recorded since the previous read.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from a2a_mesh.telemetry.redaction import METRIC_KEYS, RedactingSpanExporter


@dataclass(frozen=True, slots=True)
class Telemetry:
    raw: InMemorySpanExporter
    exported: InMemorySpanExporter
    metrics: InMemoryMetricReader

    def clear(self) -> None:
        self.raw.clear()
        self.exported.clear()
        self.metrics.get_metrics_data()  # delta temporality: a read drops what came before

    def points(self) -> dict[str, list[tuple[dict[str, Any], Any]]]:
        """Every metric recorded since the last read: name -> [(attributes, sum or count)]."""
        found: dict[str, list[tuple[dict[str, Any], Any]]] = {}
        data = self.metrics.get_metrics_data()
        for resource in data.resource_metrics if data else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        value = getattr(point, "value", None)
                        value = getattr(point, "sum", None) if value is None else value
                        found.setdefault(metric.name, []).append(
                            (dict(point.attributes or {}), value)
                        )
        return found


def install() -> Telemetry:
    """Set the global providers; OpenTelemetry allows this once per process."""
    raw, exported = InMemorySpanExporter(), InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(raw))
    tracer_provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(exported)))
    trace.set_tracer_provider(tracer_provider)
    delta = AggregationTemporality.DELTA
    reader = InMemoryMetricReader(preferred_temporality={Counter: delta, Histogram: delta})
    metrics.set_meter_provider(
        MeterProvider(
            metric_readers=[reader],
            views=[View(instrument_name="*", attribute_keys=set(METRIC_KEYS))],
        )
    )
    return Telemetry(raw, exported, reader)


def named(spans: Iterable[ReadableSpan], name: str) -> list[ReadableSpan]:
    return [span for span in spans if span.name == name]


def dump(spans: Iterable[ReadableSpan]) -> str:
    """Everything a span could leak, as text: names, attributes, events, status, resource."""
    return "\n".join(span.to_json() for span in spans)


def keys(spans: Iterable[ReadableSpan]) -> set[str]:
    """Every attribute key of the spans, their events and links."""
    found: set[str] = set()
    for span in spans:
        found.update(span.attributes or {})
        for event in span.events:
            found.update(event.attributes or {})
        for link in span.links:
            found.update(link.attributes or {})
    return found


__all__ = ["Telemetry", "dump", "install", "keys", "named"]
