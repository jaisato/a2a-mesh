package com.jasato.mesh.comms.telemetry;

import static org.assertj.core.api.Assertions.assertThat;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.SpanContext;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.api.trace.TraceFlags;
import io.opentelemetry.api.trace.TraceState;
import io.opentelemetry.api.trace.Tracer;
import io.opentelemetry.sdk.resources.Resource;
import io.opentelemetry.sdk.testing.exporter.InMemorySpanExporter;
import io.opentelemetry.sdk.trace.SdkTracerProvider;
import io.opentelemetry.sdk.trace.data.EventData;
import io.opentelemetry.sdk.trace.data.LinkData;
import io.opentelemetry.sdk.trace.data.SpanData;
import java.util.List;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;

class TelemetryRedactionTest {

  private static final String TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736";
  private static final String SPAN_ID = "00f067aa0ba902b7";

  @Test
  void dropsDisallowedKeysAndScrubsFreeTextAndSpanishIds() {
    InMemorySpanExporter memory = InMemorySpanExporter.create();
    Resource resource =
        Resource.create(
            Attributes.builder()
                .put("service.name", "mesh-comms-agent")
                .put("deployment.environment.name", "test")
                .put("secret.token", "eyJ-secret")
                .build());
    List<SpanData> finished;
    try (SdkTracerProvider provider =
        SdkTracerProvider.builder()
            .setResource(resource)
            .addSpanProcessor(RedactingSpanProcessor.simple(memory))
            .build()) {
      Tracer tracer = provider.get("test");
      SpanContext linkCtx =
          SpanContext.create(TRACE_ID, SPAN_ID, TraceFlags.getSampled(), TraceState.getDefault());
      Span span =
          tracer
              .spanBuilder("SendMessage")
              .addLink(
                  linkCtx,
                  Attributes.builder()
                      .put("a2a.method.name", "SendMessage")
                      .put("gen_ai.prompt", "secret prompt in link")
                      .build())
              .startSpan();
      span.setAttribute("a2a.method.name", "SendMessage");
      span.setAttribute("a2a.task.id", "2859eab8-8458-4a3e-972e-f52588672d68");
      span.setAttribute("gen_ai.usage.input_tokens", 42L);
      span.setAttribute("observatory.cost.usd", 0.0012);
      span.setAttribute("mesh.result", "12345678Z");
      span.setAttribute("mesh.skill", "free text with spaces");
      span.setAttribute("gen_ai.prompt", "system prompt secret");
      span.setAttribute("gen_ai.completion", "completion secret");
      span.setAttribute(AttributeKey.booleanKey("mesh.stage"), true);
      span.setAttribute(AttributeKey.stringArrayKey("mesh.outcome"), List.of("a", "b"));
      span.setAttribute(AttributeKey.booleanArrayKey("observatory.route"), List.of(true));
      span.setAttribute(AttributeKey.longArrayKey("gen_ai.tool.type"), List.of(1L, 2L));
      span.setAttribute(AttributeKey.doubleArrayKey("gen_ai.tool.name"), List.of(1.5));
      span.addEvent(
          "exception",
          Attributes.builder()
              .put("exception.type", "IllegalStateException")
              .put("exception.message", "prompt leaked here")
              .put("exception.stacktrace", "stack")
              .build());
      span.addEvent(
          "gen_ai.content.prompt",
          Attributes.builder().put("gen_ai.prompt", "dropped content event").build());
      span.addEvent(
          "custom event with spaces and 12345678Z",
          Attributes.builder().put("exception.type", "CustomError").build());
      span.setStatus(StatusCode.ERROR, "secret failure message");
      span.end();
      finished = List.copyOf(memory.getFinishedSpanItems());
    }

    assertThat(finished).hasSize(1);
    SpanData exported = finished.getFirst();
    assertThat(exported.getName()).isEqualTo("SendMessage");
    assertThat(exported.getStatus().getStatusCode()).isEqualTo(StatusCode.ERROR);
    assertThat(exported.getStatus().getDescription()).isEmpty();

    Attributes attrs = exported.getAttributes();
    assertThat(attrs.get(AttributeKey.stringKey("a2a.method.name"))).isEqualTo("SendMessage");
    // UUID containing 8 digits + letter inside a hex segment must NOT trigger the NIF regex.
    assertThat(attrs.get(AttributeKey.stringKey("a2a.task.id")))
        .isEqualTo("2859eab8-8458-4a3e-972e-f52588672d68");
    assertThat(attrs.get(AttributeKey.longKey("gen_ai.usage.input_tokens"))).isEqualTo(42L);
    assertThat(attrs.get(AttributeKey.doubleKey("observatory.cost.usd"))).isEqualTo(0.0012);
    assertThat(attrs.get(AttributeKey.stringKey("mesh.result")))
        .isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(attrs.get(AttributeKey.stringKey("mesh.skill")))
        .isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(attrs.get(AttributeKey.stringKey("gen_ai.prompt"))).isNull();
    assertThat(attrs.get(AttributeKey.stringKey("gen_ai.completion"))).isNull();
    assertThat(attrs.get(AttributeKey.booleanKey("mesh.stage"))).isTrue();
    assertThat(attrs.get(AttributeKey.stringArrayKey("mesh.outcome")))
        .containsExactly(TelemetryRedaction.REDACTED, TelemetryRedaction.REDACTED);
    assertThat(attrs.get(AttributeKey.booleanArrayKey("observatory.route"))).containsExactly(true);
    assertThat(attrs.get(AttributeKey.longArrayKey("gen_ai.tool.type"))).containsExactly(1L, 2L);
    assertThat(attrs.get(AttributeKey.doubleArrayKey("gen_ai.tool.name"))).containsExactly(1.5);
    assertThat(exported.getTotalAttributeCount()).isEqualTo(attrs.size());

    assertThat(exported.getEvents()).hasSize(2);
    EventData exEvent = exported.getEvents().get(0);
    assertThat(exEvent.getName()).isEqualTo("exception");
    assertThat(exEvent.getAttributes().asMap())
        .containsOnlyKeys(AttributeKey.stringKey("exception.type"));
    assertThat(exported.getEvents().get(1).getName()).isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(exported.getTotalRecordedEvents()).isEqualTo(2);

    assertThat(exported.getLinks()).hasSize(1);
    LinkData link = exported.getLinks().getFirst();
    assertThat(link.getAttributes().asMap())
        .containsOnlyKeys(AttributeKey.stringKey("a2a.method.name"));
    assertThat(exported.getTotalRecordedLinks()).isEqualTo(1);

    assertThat(exported.getResource().getAttributes().asMap())
        .containsKeys(
            AttributeKey.stringKey("service.name"),
            AttributeKey.stringKey("deployment.environment.name"))
        .doesNotContainKey(AttributeKey.stringKey("secret.token"));
  }

  @Test
  void redactsUnsafeSpanNamesAndIdentities() {
    assertThat(TelemetryRedaction.safeName("invoke_agent comms-agent"))
        .isEqualTo("invoke_agent comms-agent");
    assertThat(TelemetryRedaction.safeName(null)).isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(TelemetryRedaction.safeName("line\nbreak")).isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(TelemetryRedaction.safeName("user X1234567A"))
        .isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(TelemetryRedaction.safeValue(null)).isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(TelemetryRedaction.safeValue("ES7921000813610123456789"))
        .isEqualTo(TelemetryRedaction.REDACTED);
    assertThat(TelemetryRedaction.redactAttributes(null, TelemetryRedaction.SPAN_KEYS).isEmpty())
        .isTrue();
    assertThat(
            TelemetryRedaction.redactAttributes(Attributes.empty(), TelemetryRedaction.SPAN_KEYS)
                .isEmpty())
        .isTrue();
  }

  @Test
  void batchProcessorRedactsAndFlushesCleanly() {
    InMemorySpanExporter memory = InMemorySpanExporter.create();
    RedactingSpanProcessor processor = RedactingSpanProcessor.batch(memory);
    List<SpanData> finished;
    try (SdkTracerProvider provider =
        SdkTracerProvider.builder().addSpanProcessor(processor).build()) {
      Span span = provider.get("test").spanBuilder("publish_notice").startSpan();
      span.setAttribute("mesh.skill", "publish_notice");
      span.setAttribute("approval.token", "eyJ-never");
      span.end();
      assertThat(processor.forceFlush().join(5, TimeUnit.SECONDS).isSuccess()).isTrue();
      finished = List.copyOf(memory.getFinishedSpanItems());
    }
    assertThat(finished).hasSize(1);
    assertThat(finished.getFirst().getAttributes().get(AttributeKey.stringKey("approval.token")))
        .isNull();
  }
}
