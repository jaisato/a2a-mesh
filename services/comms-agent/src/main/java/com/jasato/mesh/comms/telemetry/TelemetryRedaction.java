package com.jasato.mesh.comms.telemetry;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.common.AttributesBuilder;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.sdk.resources.Resource;
import io.opentelemetry.sdk.trace.data.DelegatingSpanData;
import io.opentelemetry.sdk.trace.data.EventData;
import io.opentelemetry.sdk.trace.data.LinkData;
import io.opentelemetry.sdk.trace.data.SpanData;
import io.opentelemetry.sdk.trace.data.StatusData;
import java.util.Collections;
import java.util.List;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * Strict allowlist applied to every span before export: prompts, completions, approval tokens and
 * incident text never reach traces (ADR-0010, equivalent to {@code a2a_mesh.telemetry.redaction}).
 */
public final class TelemetryRedaction {

  public static final String REDACTED = "redacted";

  public static final Set<String> RESOURCE_KEYS =
      Set.of(
          "deployment.environment.name",
          "service.name",
          "service.namespace",
          "service.version",
          "telemetry.sdk.language",
          "telemetry.sdk.name",
          "telemetry.sdk.version");

  public static final Set<String> SPAN_KEYS =
      Set.of(
          "a2a.method.name",
          "a2a.protocol.version",
          "a2a.task.id",
          "a2a.task.state",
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
          "jsonrpc.request.id",
          "mcp.method.name",
          "mcp.protocol.version",
          "rpc.response.status_code",
          "observatory.cost.usd",
          "observatory.feature",
          "observatory.route",
          "mesh.outcome",
          "mesh.result",
          "mesh.skill",
          "mesh.stage",
          "error.type",
          "server.address",
          "server.port",
          "temporalActivityID",
          "temporalRunID",
          "temporalUpdateID",
          "temporalWorkflowID");

  public static final Set<String> EVENT_KEYS = Set.of("exception.type");

  public static final Set<String> DROP_EVENT_NAMES =
      Set.of("gen_ai.content.prompt", "gen_ai.content.completion", "gen_ai.choice");

  public static final Set<String> METRIC_KEYS =
      Set.of(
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
          "observatory.feature");

  private static final Pattern VALUE = Pattern.compile("[A-Za-z0-9_.:/@+-]{0,128}");
  private static final Pattern NAME = Pattern.compile("[A-Za-z0-9_.:/@+ -]{1,128}");
  // Word-bounded NIF, NIE and Spanish IBAN shapes (same rule as Observatory and Python).
  private static final Pattern IDENTITY =
      Pattern.compile("\\b(?:\\d{8}[A-Z]|[XYZ]\\d{7}[A-Z]|ES\\d{22})\\b", Pattern.CASE_INSENSITIVE);

  private TelemetryRedaction() {}

  /**
   * Returns {@code name} when it looks like an operation/target identifier, else {@code redacted}.
   */
  public static String safeName(String name) {
    if (name == null || !NAME.matcher(name).matches() || IDENTITY.matcher(name).find()) {
      return REDACTED;
    }
    return name;
  }

  /** Returns {@code value} when it looks like a short code or identifier, else {@code redacted}. */
  public static String safeValue(String value) {
    if (value == null || !VALUE.matcher(value).matches() || IDENTITY.matcher(value).find()) {
      return REDACTED;
    }
    return value;
  }

  /** Keeps only keys in {@code allowed}, replacing free text and identity shapes with redacted. */
  public static Attributes redactAttributes(Attributes attributes, Set<String> allowed) {
    if (attributes == null || attributes.isEmpty()) {
      return Attributes.empty();
    }
    AttributesBuilder builder = Attributes.builder();
    attributes.forEach((key, value) -> copyIfAllowed(builder, key, value, allowed));
    return builder.build();
  }

  @SuppressWarnings("unchecked")
  private static void copyIfAllowed(
      AttributesBuilder builder, AttributeKey<?> key, Object value, Set<String> allowed) {
    String name = key.getKey();
    if (!allowed.contains(name)) {
      return;
    }
    switch (key.getType()) {
      case STRING -> builder.put(AttributeKey.stringKey(name), safeValue((String) value));
      case BOOLEAN -> builder.put(AttributeKey.booleanKey(name), (Boolean) value);
      case LONG -> builder.put(AttributeKey.longKey(name), (Long) value);
      case DOUBLE -> builder.put(AttributeKey.doubleKey(name), (Double) value);
      case STRING_ARRAY -> {
        List<String> items = (List<String>) value;
        builder.put(AttributeKey.stringArrayKey(name), Collections.nCopies(items.size(), REDACTED));
      }
      case BOOLEAN_ARRAY -> builder.put(AttributeKey.booleanArrayKey(name), (List<Boolean>) value);
      case LONG_ARRAY -> builder.put(AttributeKey.longArrayKey(name), (List<Long>) value);
      case DOUBLE_ARRAY -> builder.put(AttributeKey.doubleArrayKey(name), (List<Double>) value);
      default -> builder.put(AttributeKey.stringKey(name), REDACTED);
    }
  }

  /** Returns a copy of {@code span} with every allowlist and redaction rule applied. */
  public static SpanData redactSpan(SpanData span) {
    String name = safeName(span.getName());
    Attributes attributes = redactAttributes(span.getAttributes(), SPAN_KEYS);
    List<EventData> events =
        span.getEvents().stream()
            .filter(event -> !DROP_EVENT_NAMES.contains(event.getName()))
            .map(event ->
                EventData.create(
                    event.getEpochNanos(),
                    "exception".equals(event.getName()) ? "exception" : safeName(event.getName()),
                    redactAttributes(event.getAttributes(), EVENT_KEYS)))
            .toList();
    List<LinkData> links =
        span.getLinks().stream()
            .map(link ->
                LinkData.create(
                    link.getSpanContext(), redactAttributes(link.getAttributes(), SPAN_KEYS)))
            .toList();
    Resource resource =
        Resource.create(
            redactAttributes(span.getResource().getAttributes(), RESOURCE_KEYS),
            span.getResource().getSchemaUrl());
    StatusData status =
        span.getStatus().getStatusCode() == StatusCode.ERROR
            ? StatusData.error()
            : span.getStatus();
    return new RedactedSpanData(span, name, attributes, events, links, resource, status);
  }

  private static final class RedactedSpanData extends DelegatingSpanData {

    private final String name;
    private final Attributes attributes;
    private final List<EventData> events;
    private final List<LinkData> links;
    private final Resource resource;
    private final StatusData status;

    RedactedSpanData(
        SpanData delegate,
        String name,
        Attributes attributes,
        List<EventData> events,
        List<LinkData> links,
        Resource resource,
        StatusData status) {
      super(delegate);
      this.name = name;
      this.attributes = attributes;
      this.events = events;
      this.links = links;
      this.resource = resource;
      this.status = status;
    }

    @Override
    public String getName() {
      return name;
    }

    @Override
    public Attributes getAttributes() {
      return attributes;
    }

    @Override
    public int getTotalAttributeCount() {
      return attributes.size();
    }

    @Override
    public List<EventData> getEvents() {
      return events;
    }

    @Override
    public int getTotalRecordedEvents() {
      return events.size();
    }

    @Override
    public List<LinkData> getLinks() {
      return links;
    }

    @Override
    public int getTotalRecordedLinks() {
      return links.size();
    }

    @Override
    public Resource getResource() {
      return resource;
    }

    @Override
    public StatusData getStatus() {
      return status;
    }
  }
}
