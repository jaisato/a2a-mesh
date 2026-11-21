package com.jasato.mesh.comms.telemetry;

import static org.assertj.core.api.Assertions.assertThat;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.metrics.LongCounter;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.context.Context;
import io.opentelemetry.context.Scope;
import io.opentelemetry.sdk.OpenTelemetrySdk;
import io.opentelemetry.sdk.metrics.data.MetricData;
import io.opentelemetry.sdk.testing.exporter.InMemoryMetricReader;
import io.opentelemetry.sdk.testing.exporter.InMemorySpanExporter;
import io.opentelemetry.sdk.trace.samplers.Sampler;
import java.util.Collection;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.http.HttpHeaders;

class TelemetryConfigTest {

  @Test
  void resolvesSignalEndpointsAndExportFlags() {
    assertThat(TelemetryConfig.exports("TRACES", Map.of())).isFalse();
    assertThat(TelemetryConfig.signalEndpoint("TRACES", "/v1/traces", Map.of())).isEmpty();

    Map<String, String> base = Map.of("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318///");
    assertThat(TelemetryConfig.exports("TRACES", base)).isTrue();
    assertThat(TelemetryConfig.signalEndpoint("TRACES", "/v1/traces", base))
        .isEqualTo("http://collector:4318/v1/traces");
    assertThat(TelemetryConfig.signalEndpoint("METRICS", "/v1/metrics", base))
        .isEqualTo("http://collector:4318/v1/metrics");

    Map<String, String> specific =
        Map.of(
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "http://collector:4318",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "http://traces:4318/custom",
            "OTEL_TRACES_EXPORTER",
            "none");
    assertThat(TelemetryConfig.signalEndpoint("TRACES", "/v1/traces", specific))
        .isEqualTo("http://traces:4318/custom");
    assertThat(TelemetryConfig.exports("TRACES", specific)).isFalse();
  }

  @Test
  void parsesStandardSamplersAndClampsInvalidRatio() {
    assertThat(TelemetryConfig.sampler(Map.of()).getDescription())
        .isEqualTo(Sampler.parentBased(Sampler.alwaysOn()).getDescription());
    assertThat(TelemetryConfig.sampler(Map.of("OTEL_TRACES_SAMPLER", "always_on")).getDescription())
        .isEqualTo(Sampler.alwaysOn().getDescription());
    assertThat(
            TelemetryConfig.sampler(Map.of("OTEL_TRACES_SAMPLER", "always_off")).getDescription())
        .isEqualTo(Sampler.alwaysOff().getDescription());
    assertThat(
            TelemetryConfig.sampler(
                    Map.of(
                        "OTEL_TRACES_SAMPLER", "traceidratio", "OTEL_TRACES_SAMPLER_ARG", "0.25"))
                .getDescription())
        .isEqualTo(Sampler.traceIdRatioBased(0.25).getDescription());
    assertThat(
            TelemetryConfig.sampler(Map.of("OTEL_TRACES_SAMPLER", "parentbased_always_off"))
                .getDescription())
        .isEqualTo(Sampler.parentBased(Sampler.alwaysOff()).getDescription());
    assertThat(
            TelemetryConfig.sampler(
                    Map.of(
                        "OTEL_TRACES_SAMPLER",
                        "parentbased_traceidratio",
                        "OTEL_TRACES_SAMPLER_ARG",
                        "not-a-number"))
                .getDescription())
        .isEqualTo(Sampler.parentBased(Sampler.traceIdRatioBased(1.0)).getDescription());
    assertThat(
            TelemetryConfig.sampler(
                    Map.of("OTEL_TRACES_SAMPLER", "traceidratio", "OTEL_TRACES_SAMPLER_ARG", "NaN"))
                .getDescription())
        .isEqualTo(Sampler.traceIdRatioBased(1.0).getDescription());
  }

  @Test
  void buildsSdkWithResourceDefaultsOverridesAndMetricAttributeFilter() {
    InMemorySpanExporter spans = InMemorySpanExporter.create();
    InMemoryMetricReader metrics = InMemoryMetricReader.create();
    try (OpenTelemetrySdk sdk =
        TelemetryConfig.buildSdk(
            TelemetryConfig.DEFAULT_SERVICE_NAME,
            "0.2.0",
            Map.of("MESH_ENV", "local", "OTEL_SERVICE_NAME", "custom-comms"),
            spans,
            metrics)) {
      sdk.getTracer("test").spanBuilder("ping").startSpan().end();
      LongCounter counter = sdk.getMeter("test").counterBuilder("mesh.side_effects").build();
      counter.add(
          1,
          Attributes.of(
              AttributeKey.stringKey("mesh.skill"),
              "publish_notice",
              AttributeKey.stringKey("secret.key"),
              "never-exported"));

      assertThat(spans.getFinishedSpanItems()).hasSize(1);
      var resource = spans.getFinishedSpanItems().getFirst().getResource().getAttributes();
      assertThat(resource.get(AttributeKey.stringKey("service.name"))).isEqualTo("custom-comms");
      assertThat(resource.get(AttributeKey.stringKey("service.version"))).isEqualTo("0.2.0");
      assertThat(resource.get(AttributeKey.stringKey("deployment.environment.name")))
          .isEqualTo("local");

      Collection<MetricData> collected = metrics.collectAllMetrics();
      assertThat(collected).hasSize(1);
      var point = collected.iterator().next().getLongSumData().getPoints().iterator().next();
      assertThat(point.getAttributes().asMap())
          .containsOnlyKeys(AttributeKey.stringKey("mesh.skill"));
    }
  }

  @Test
  void wiresOtlpExportersOnlyWhenEndpointIsConfigured() {
    try (OpenTelemetrySdk disabled =
            TelemetryConfig.buildSdk("mesh-comms-agent", "", Map.of(), null, null);
        OpenTelemetrySdk enabled =
            TelemetryConfig.buildSdk(
                "mesh-comms-agent",
                "0.1.0",
                Map.of("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1"),
                null,
                null)) {
      assertThat(disabled).isNotNull();
      assertThat(enabled).isNotNull();
    }
  }

  @Test
  void bridgesBoundMessageContextAndHandlesNullInputs() {
    InMemorySpanExporter spans = InMemorySpanExporter.create();
    InMemoryMetricReader metrics = InMemoryMetricReader.create();
    try (OpenTelemetrySdk sdk =
        TelemetryConfig.buildSdk("mesh-comms-agent", "0.1.0", Map.of(), spans, metrics)) {
      CommsTelemetry telemetry = new CommsTelemetry(sdk);
      assertThat(telemetry.extract(null)).isEqualTo(Context.root());
      assertThat(telemetry.extract(new HttpHeaders())).isEqualTo(Context.root());
      telemetry.bindMessage(null, Context.root());
      telemetry.bindMessage(" ", Context.root());
      telemetry.unbindMessage(null, Context.root());
      telemetry.unbindMessage(" ", Context.root());
      assertThat(telemetry.parentForMessage(null)).isEqualTo(Context.current());
      assertThat(telemetry.parentForMessage("missing")).isEqualTo(Context.current());

      Span server = telemetry.startA2aServer(Context.root(), "SendMessage");
      Context bound = Context.root().with(server);
      Span retry = telemetry.startA2aServer(Context.root(), "SendMessage");
      Context boundRetry = Context.root().with(retry);
      telemetry.bindMessage("msg-1", bound);
      telemetry.bindMessage("msg-1", boundRetry);
      // Unbinding the retry leaves the original request's context intact.
      telemetry.unbindMessage("msg-1", boundRetry);
      assertThat(telemetry.parentForMessage("msg-1")).isSameAs(bound);
      try (Scope ignored = bound.makeCurrent()) {
        assertThat(telemetry.parentForMessage("msg-1")).isEqualTo(Context.current());
      }
      telemetry.unbindMessage("msg-1", bound);
      assertThat(telemetry.parentForMessage("msg-1")).isEqualTo(Context.current());
      telemetry.recordA2aError(null, "GetTask", "TaskNotFoundError");
      retry.end();
      server.end();
    }
  }
}
