package com.jasato.mesh.comms.telemetry;

import io.opentelemetry.api.OpenTelemetry;
import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.metrics.DoubleCounter;
import io.opentelemetry.api.metrics.LongCounter;
import io.opentelemetry.api.metrics.LongHistogram;
import io.opentelemetry.api.metrics.Meter;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.SpanKind;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.api.trace.Tracer;
import io.opentelemetry.context.Context;
import io.opentelemetry.context.propagation.TextMapGetter;
import java.util.Deque;
import java.util.List;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ConcurrentLinkedDeque;
import org.springframework.http.HttpHeaders;

/**
 * Spans, W3C propagation and OTel metrics for {@code comms-agent} (ADR-0010). Errors are recorded
 * as fixed codes in {@code error.type} with an empty status description so exception messages never
 * reach traces.
 */
public final class CommsTelemetry {

  public static final String SCOPE = "a2a_mesh.comms";

  public static final AttributeKey<String> A2A_METHOD = AttributeKey.stringKey("a2a.method.name");
  public static final AttributeKey<String> A2A_VERSION =
      AttributeKey.stringKey("a2a.protocol.version");
  public static final AttributeKey<String> A2A_TASK_ID = AttributeKey.stringKey("a2a.task.id");
  public static final AttributeKey<String> A2A_TASK_STATE =
      AttributeKey.stringKey("a2a.task.state");
  public static final AttributeKey<String> GEN_AI_OPERATION =
      AttributeKey.stringKey("gen_ai.operation.name");
  public static final AttributeKey<String> GEN_AI_AGENT_NAME =
      AttributeKey.stringKey("gen_ai.agent.name");
  public static final AttributeKey<String> GEN_AI_AGENT_VERSION =
      AttributeKey.stringKey("gen_ai.agent.version");
  public static final AttributeKey<String> GEN_AI_PROVIDER =
      AttributeKey.stringKey("gen_ai.provider.name");
  public static final AttributeKey<String> GEN_AI_REQUEST_MODEL =
      AttributeKey.stringKey("gen_ai.request.model");
  public static final AttributeKey<String> GEN_AI_RESPONSE_MODEL =
      AttributeKey.stringKey("gen_ai.response.model");
  public static final AttributeKey<Long> GEN_AI_INPUT_TOKENS =
      AttributeKey.longKey("gen_ai.usage.input_tokens");
  public static final AttributeKey<Long> GEN_AI_OUTPUT_TOKENS =
      AttributeKey.longKey("gen_ai.usage.output_tokens");
  public static final AttributeKey<String> GEN_AI_TOKEN_TYPE =
      AttributeKey.stringKey("gen_ai.token.type");
  public static final AttributeKey<Double> OBSERVATORY_COST_USD =
      AttributeKey.doubleKey("observatory.cost.usd");
  public static final AttributeKey<String> OBSERVATORY_FEATURE =
      AttributeKey.stringKey("observatory.feature");
  public static final AttributeKey<String> MESH_SKILL = AttributeKey.stringKey("mesh.skill");
  public static final AttributeKey<String> MESH_RESULT = AttributeKey.stringKey("mesh.result");
  public static final AttributeKey<String> ERROR_TYPE = AttributeKey.stringKey("error.type");

  private static final TextMapGetter<HttpHeaders> HEADERS_GETTER =
      new TextMapGetter<>() {
        @Override
        public Iterable<String> keys(HttpHeaders carrier) {
          return carrier == null ? List.of() : carrier.headerNames();
        }

        @Override
        public String get(HttpHeaders carrier, String key) {
          return carrier == null ? null : carrier.getFirst(key);
        }
      };

  private static final CommsTelemetry NOOP = new CommsTelemetry(OpenTelemetry.noop());
  private static final int MAX_ACTIVE_MESSAGES = 4096;

  private final OpenTelemetry openTelemetry;
  private final Tracer tracer;
  private final LongHistogram tokenUsage;
  private final DoubleCounter llmCost;
  private final LongCounter sideEffects;
  private final LongCounter a2aErrors;
  // Bridges the controller's A2A server span context onto a2a-java's async executor thread.
  // A per-messageId deque avoids clobbering when concurrent retries share the same messageId.
  private final ConcurrentHashMap<String, Deque<Context>> activeMessages =
      new ConcurrentHashMap<>();

  public CommsTelemetry(OpenTelemetry openTelemetry) {
    this.openTelemetry = openTelemetry;
    this.tracer = openTelemetry.getTracer(SCOPE);
    Meter meter = openTelemetry.getMeter(SCOPE);
    this.tokenUsage =
        meter
            .histogramBuilder("gen_ai.client.token.usage")
            .ofLongs()
            .setUnit("{token}")
            .setDescription("Tokens per model call, by token type, model and feature.")
            .build();
    this.llmCost =
        meter
            .counterBuilder("mesh.llm.cost")
            .ofDoubles()
            .setUnit("USD")
            .setDescription("Model cost, by model and observatory.feature.")
            .build();
    this.sideEffects =
        meter
            .counterBuilder("mesh.side_effects")
            .setUnit("{effect}")
            .setDescription("Approved side effects attempted, by mesh.skill and mesh.result.")
            .build();
    this.a2aErrors =
        meter
            .counterBuilder("mesh.a2a.errors")
            .setUnit("{error}")
            .setDescription("A2A calls that failed, by a2a.method.name and error.type.")
            .build();
  }

  public static CommsTelemetry noop() {
    return NOOP;
  }

  /** Extracts the caller's W3C trace context from incoming HTTP headers. */
  public Context extract(HttpHeaders headers) {
    return openTelemetry
        .getPropagators()
        .getTextMapPropagator()
        .extract(Context.root(), headers, HEADERS_GETTER);
  }

  public void bindMessage(String messageId, Context context) {
    if (messageId == null || messageId.isBlank() || context == null) {
      return;
    }
    if (activeMessages.size() >= MAX_ACTIVE_MESSAGES && !activeMessages.containsKey(messageId)) {
      return;
    }
    activeMessages.compute(
        messageId,
        (key, existing) -> {
          Deque<Context> queue = existing == null ? new ConcurrentLinkedDeque<>() : existing;
          queue.addFirst(context);
          return queue;
        });
  }

  public void unbindMessage(String messageId, Context context) {
    if (messageId == null || messageId.isBlank() || context == null) {
      return;
    }
    activeMessages.computeIfPresent(
        messageId,
        (key, existing) -> {
          existing.removeFirstOccurrence(context);
          return existing.isEmpty() ? null : existing;
        });
  }

  /**
   * Returns the current OTel context when a span is already active on this thread, otherwise the
   * controller's context bound to {@code messageId}.
   */
  public Context parentForMessage(String messageId) {
    if (Span.current().getSpanContext().isValid()) {
      return Context.current();
    }
    if (messageId != null) {
      Deque<Context> queue = activeMessages.get(messageId);
      if (queue != null) {
        Context bound = queue.peekFirst();
        if (bound != null) {
          return bound;
        }
      }
    }
    return Context.current();
  }

  public Span startA2aServer(Context parent, String method) {
    return tracer
        .spanBuilder(method)
        .setParent(parent)
        .setSpanKind(SpanKind.SERVER)
        .setAttribute(A2A_METHOD, method)
        .setAttribute(A2A_VERSION, "1.0")
        .startSpan();
  }

  public Span startInvokeAgent(Context parent, String agentName, String agentVersion) {
    return tracer
        .spanBuilder("invoke_agent " + agentName)
        .setParent(parent)
        .setSpanKind(SpanKind.INTERNAL)
        .setAttribute(GEN_AI_OPERATION, "invoke_agent")
        .setAttribute(GEN_AI_AGENT_NAME, agentName)
        .setAttribute(GEN_AI_AGENT_VERSION, agentVersion)
        .startSpan();
  }

  public Span startChat(String model, String feature, String provider) {
    return tracer
        .spanBuilder("chat " + model)
        .setSpanKind(SpanKind.CLIENT)
        .setAttribute(GEN_AI_OPERATION, "chat")
        .setAttribute(GEN_AI_PROVIDER, provider)
        .setAttribute(GEN_AI_REQUEST_MODEL, model)
        .setAttribute(OBSERVATORY_FEATURE, feature)
        .startSpan();
  }

  public void recordUsage(
      Span span,
      String requestModel,
      String responseModel,
      String feature,
      long inputTokens,
      long outputTokens,
      double costUsd) {
    String safeRequest = TelemetryRedaction.safeValue(requestModel);
    String safeResponse = TelemetryRedaction.safeValue(responseModel);
    span.setAttribute(GEN_AI_RESPONSE_MODEL, safeResponse);
    span.setAttribute(GEN_AI_INPUT_TOKENS, inputTokens);
    span.setAttribute(GEN_AI_OUTPUT_TOKENS, outputTokens);
    span.setAttribute(OBSERVATORY_COST_USD, costUsd);
    Attributes base =
        Attributes.builder()
            .put(GEN_AI_OPERATION, "chat")
            .put(GEN_AI_REQUEST_MODEL, safeRequest)
            .put(GEN_AI_RESPONSE_MODEL, safeResponse)
            .put(OBSERVATORY_FEATURE, feature)
            .build();
    tokenUsage.record(inputTokens, base.toBuilder().put(GEN_AI_TOKEN_TYPE, "input").build());
    tokenUsage.record(outputTokens, base.toBuilder().put(GEN_AI_TOKEN_TYPE, "output").build());
    llmCost.add(costUsd, base);
  }

  public Span startSideEffect(String skill) {
    return tracer
        .spanBuilder(skill)
        .setSpanKind(SpanKind.INTERNAL)
        .setAttribute(MESH_SKILL, skill)
        .startSpan();
  }

  public void recordSideEffect(Span span, String skill, String result, boolean failed) {
    span.setAttribute(MESH_RESULT, result);
    if (failed) {
      fail(span, result);
    }
    sideEffects.add(1, Attributes.of(MESH_SKILL, skill, MESH_RESULT, result));
  }

  public void recordA2aError(Span span, String method, String errorType) {
    if (span != null) {
      fail(span, errorType);
    }
    a2aErrors.add(1, Attributes.of(A2A_METHOD, method, ERROR_TYPE, errorType));
  }

  /** Marks {@code span} failed with a fixed code and no status description. */
  public static void fail(Span span, String code) {
    span.setAttribute(ERROR_TYPE, code);
    span.setStatus(StatusCode.ERROR);
  }
}
