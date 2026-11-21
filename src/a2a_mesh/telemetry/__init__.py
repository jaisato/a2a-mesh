"""OpenTelemetry wiring for the Python side (ADR-0010, docs/observability.md).

``configure(service_name)`` installs the process's tracer and meter providers once, at startup:
``service.name`` (``OTEL_SERVICE_NAME`` wins), ``service.version`` and
``deployment.environment.name`` from ``MESH_ENV``; parent-based sampling from the standard
``OTEL_TRACES_SAMPLER``/``OTEL_TRACES_SAMPLER_ARG``; and OTLP/HTTP exporters only when an
``OTEL_EXPORTER_OTLP_*ENDPOINT`` is set, so ``make up`` without the observability overlay exports
nothing (spans are still recorded, so the W3C context and the incident's ``trace_id`` exist).
Every exported span passes the allowlist of ``telemetry.redaction`` first.
"""

import os
from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import set_meter_provider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from a2a_mesh import __version__
from a2a_mesh.telemetry.redaction import METRIC_KEYS, RedactingSpanExporter

__all__ = ["build_providers", "configure", "exports"]


def exports(signal: str, env: Mapping[str, str]) -> bool:
    """Whether ``signal`` (``TRACES`` or ``METRICS``) has an OTLP endpoint and is not ``none``."""
    endpoint = (
        env.get(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT")
        or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or ""
    ).strip()
    mode = env.get(f"OTEL_{signal}_EXPORTER", "otlp").strip()
    return bool(endpoint) and mode != "none"


def build_providers(
    service_name: str, env: Mapping[str, str] | None = None
) -> tuple[TracerProvider, MeterProvider]:
    values = os.environ if env is None else env
    resource = Resource.create(
        {
            "service.name": values.get("OTEL_SERVICE_NAME") or service_name,
            "service.version": __version__,
            "deployment.environment.name": values.get("MESH_ENV") or "production",
        }
    )
    tracer_provider = TracerProvider(resource=resource)  # sampler from OTEL_TRACES_SAMPLER*
    if exports("TRACES", values):
        tracer_provider.add_span_processor(
            BatchSpanProcessor(RedactingSpanExporter(OTLPSpanExporter()))
        )
    readers: list[MetricReader] = []
    if exports("METRICS", values):
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter()))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=readers,
        # Metric attributes obey an allowlist too: unknown keys are dropped.
        views=[View(instrument_name="*", attribute_keys=set(METRIC_KEYS))],
    )
    return tracer_provider, meter_provider


def configure(service_name: str) -> None:  # pragma: no cover - process entry points only
    """Install the providers for this process; a second call (or a test's provider) wins."""
    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return
    tracer_provider, meter_provider = build_providers(service_name)
    trace.set_tracer_provider(tracer_provider)
    set_meter_provider(meter_provider)
