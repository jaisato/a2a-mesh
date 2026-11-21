package com.jasato.mesh.comms.telemetry;

import com.jasato.mesh.comms.AgentProperties;
import io.opentelemetry.api.OpenTelemetry;
import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.trace.propagation.W3CTraceContextPropagator;
import io.opentelemetry.context.propagation.ContextPropagators;
import io.opentelemetry.exporter.otlp.http.metrics.OtlpHttpMetricExporter;
import io.opentelemetry.exporter.otlp.http.trace.OtlpHttpSpanExporter;
import io.opentelemetry.sdk.OpenTelemetrySdk;
import io.opentelemetry.sdk.metrics.InstrumentSelector;
import io.opentelemetry.sdk.metrics.SdkMeterProvider;
import io.opentelemetry.sdk.metrics.SdkMeterProviderBuilder;
import io.opentelemetry.sdk.metrics.View;
import io.opentelemetry.sdk.metrics.export.MetricReader;
import io.opentelemetry.sdk.metrics.export.PeriodicMetricReader;
import io.opentelemetry.sdk.resources.Resource;
import io.opentelemetry.sdk.trace.SdkTracerProvider;
import io.opentelemetry.sdk.trace.SdkTracerProviderBuilder;
import io.opentelemetry.sdk.trace.export.SpanExporter;
import io.opentelemetry.sdk.trace.samplers.Sampler;
import java.util.Map;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * Configures OpenTelemetry for {@code comms-agent}: {@code service.name} = {@code mesh-comms-agent}
 * (unless {@code OTEL_SERVICE_NAME} overrides it), {@code deployment.environment.name} from {@code
 * MESH_ENV}, parent-based sampling from {@code OTEL_TRACES_SAMPLER*}, and OTLP/HTTP exporters only
 * when an {@code OTEL_EXPORTER_OTLP_*ENDPOINT} is set (ADR-0010). Every exported span passes
 * through {@link RedactingSpanProcessor}.
 */
@Configuration(proxyBeanMethods = false)
public class TelemetryConfig {

  public static final String DEFAULT_SERVICE_NAME = "mesh-comms-agent";

  /** Optional test hook to capture redacted spans and metrics in memory. */
  public interface TelemetrySink {
    SpanExporter spanExporter();

    MetricReader metricReader();
  }

  @Bean(destroyMethod = "close")
  OpenTelemetrySdk openTelemetrySdk(
      AgentProperties agent, ObjectProvider<TelemetrySink> sinkProvider) {
    TelemetrySink sink = sinkProvider.getIfAvailable();
    return buildSdk(
        DEFAULT_SERVICE_NAME,
        agent.version(),
        System.getenv(),
        sink == null ? null : sink.spanExporter(),
        sink == null ? null : sink.metricReader());
  }

  @Bean
  CommsTelemetry commsTelemetry(OpenTelemetry openTelemetry) {
    return new CommsTelemetry(openTelemetry);
  }

  /** Whether {@code signal} ({@code TRACES} or {@code METRICS}) should export over OTLP. */
  public static boolean exports(String signal, Map<String, String> env) {
    String endpoint = signalEndpoint(signal, "", env);
    String mode = env.getOrDefault("OTEL_" + signal + "_EXPORTER", "otlp");
    return !endpoint.isBlank() && !"none".equals(mode);
  }

  /**
   * Signal-specific OTLP/HTTP URL, appending {@code defaultPath} to the base endpoint if needed.
   */
  public static String signalEndpoint(String signal, String defaultPath, Map<String, String> env) {
    String specific = env.get("OTEL_EXPORTER_OTLP_" + signal + "_ENDPOINT");
    if (specific != null && !specific.isBlank()) {
      return specific.trim();
    }
    String base = env.get("OTEL_EXPORTER_OTLP_ENDPOINT");
    if (base == null || base.isBlank()) {
      return "";
    }
    String trimmed = base.trim();
    while (trimmed.endsWith("/")) {
      trimmed = trimmed.substring(0, trimmed.length() - 1);
    }
    return trimmed + defaultPath;
  }

  /**
   * Builds a sampler from standard {@code OTEL_TRACES_SAMPLER} / {@code OTEL_TRACES_SAMPLER_ARG}.
   */
  public static Sampler sampler(Map<String, String> env) {
    String name = env.getOrDefault("OTEL_TRACES_SAMPLER", "parentbased_always_on").trim();
    String arg = env.getOrDefault("OTEL_TRACES_SAMPLER_ARG", "1.0").trim();
    return switch (name) {
      case "always_on" -> Sampler.alwaysOn();
      case "always_off" -> Sampler.alwaysOff();
      case "traceidratio" -> Sampler.traceIdRatioBased(parseRatio(arg));
      case "parentbased_always_off" -> Sampler.parentBased(Sampler.alwaysOff());
      case "parentbased_traceidratio" ->
          Sampler.parentBased(Sampler.traceIdRatioBased(parseRatio(arg)));
      default -> Sampler.parentBased(Sampler.alwaysOn());
    };
  }

  private static double parseRatio(String raw) {
    try {
      double parsed = Double.parseDouble(raw);
      if (!Double.isFinite(parsed)) {
        return 1.0;
      }
      return Math.max(0.0, Math.min(1.0, parsed));
    } catch (NumberFormatException e) {
      return 1.0;
    }
  }

  /** Builds the SDK from {@code env} plus optional in-memory test sinks. */
  public static OpenTelemetrySdk buildSdk(
      String defaultServiceName,
      String version,
      Map<String, String> env,
      SpanExporter extraSpanExporter,
      MetricReader extraMetricReader) {
    String serviceName = env.get("OTEL_SERVICE_NAME");
    if (serviceName == null || serviceName.isBlank()) {
      serviceName = defaultServiceName;
    }
    String environment = env.get("MESH_ENV");
    if (environment == null || environment.isBlank()) {
      environment = "production";
    }
    Resource resource =
        Resource.create(
            Attributes.of(
                AttributeKey.stringKey("service.name"),
                serviceName,
                AttributeKey.stringKey("service.version"),
                version == null || version.isBlank() ? "0.0.0" : version,
                AttributeKey.stringKey("deployment.environment.name"),
                environment));

    SdkTracerProviderBuilder tracerBuilder =
        SdkTracerProvider.builder().setResource(resource).setSampler(sampler(env));
    if (exports("TRACES", env)) {
      OtlpHttpSpanExporter otlp =
          OtlpHttpSpanExporter.builder()
              .setEndpoint(signalEndpoint("TRACES", "/v1/traces", env))
              .build();
      tracerBuilder.addSpanProcessor(RedactingSpanProcessor.batch(otlp));
    }
    if (extraSpanExporter != null) {
      tracerBuilder.addSpanProcessor(RedactingSpanProcessor.simple(extraSpanExporter));
    }

    SdkMeterProviderBuilder meterBuilder =
        SdkMeterProvider.builder()
            .setResource(resource)
            .registerView(
                InstrumentSelector.builder().setName("*").build(),
                View.builder().setAttributeFilter(TelemetryRedaction.METRIC_KEYS).build());
    if (exports("METRICS", env)) {
      OtlpHttpMetricExporter otlp =
          OtlpHttpMetricExporter.builder()
              .setEndpoint(signalEndpoint("METRICS", "/v1/metrics", env))
              .build();
      meterBuilder.registerMetricReader(PeriodicMetricReader.builder(otlp).build());
    }
    if (extraMetricReader != null) {
      meterBuilder.registerMetricReader(extraMetricReader);
    }

    return OpenTelemetrySdk.builder()
        .setTracerProvider(tracerBuilder.build())
        .setMeterProvider(meterBuilder.build())
        .setPropagators(ContextPropagators.create(W3CTraceContextPropagator.getInstance()))
        .build();
  }
}
