package com.jasato.mesh.comms.telemetry;

import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.approval.TestApprovals;
import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.trace.SpanKind;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.sdk.metrics.data.MetricData;
import io.opentelemetry.sdk.metrics.export.MetricReader;
import io.opentelemetry.sdk.testing.exporter.InMemoryMetricReader;
import io.opentelemetry.sdk.testing.exporter.InMemorySpanExporter;
import io.opentelemetry.sdk.trace.data.EventData;
import io.opentelemetry.sdk.trace.data.SpanData;
import io.opentelemetry.sdk.trace.export.SpanExporter;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Collection;
import java.util.List;
import java.util.Set;
import java.util.stream.Collectors;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

/**
 * End-to-end OTel wiring and privacy check for comms-agent over real HTTP: W3C traceparent
 * continuity across a2a-java and virtual threads, strict attribute allowlist, and zero leakage of
 * prompts, completions, notices, PII or approval tokens.
 */
@SpringBootTest(webEnvironment = WebEnvironment.RANDOM_PORT)
@Import(CommsTelemetryIntegrationTest.SinkConfig.class)
class CommsTelemetryIntegrationTest {

  private static final String TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736";
  private static final String PARENT_SPAN_ID = "00f067aa0ba902b7";
  private static final String TRACEPARENT = "00-" + TRACE_ID + "-" + PARENT_SPAN_ID + "-01";
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Path DRAFT_FIXTURE =
      Path.of(
          "..",
          "..",
          "contracts",
          "fixtures",
          "draft-notice-input.v1",
          "valid",
          "r2n-ca-es-all-channels.json");
  private static final Path NOTICE_FIXTURE =
      Path.of("..", "..", "contracts", "fixtures", "notice-draft.v1", "valid", "r2n-ca.json");

  @TestConfiguration(proxyBeanMethods = false)
  static class SinkConfig {

    @Bean
    InMemorySpanExporter spanExporter() {
      return InMemorySpanExporter.create();
    }

    @Bean
    InMemoryMetricReader metricReader() {
      return InMemoryMetricReader.create();
    }

    @Bean
    TelemetryConfig.TelemetrySink telemetrySink(
        InMemorySpanExporter spanExporter, InMemoryMetricReader metricReader) {
      return new TelemetryConfig.TelemetrySink() {
        @Override
        public SpanExporter spanExporter() {
          return spanExporter;
        }

        @Override
        public MetricReader metricReader() {
          return metricReader;
        }
      };
    }
  }

  @Value("${local.server.port}")
  private int port;

  @Autowired private InMemorySpanExporter spanExporter;
  @Autowired private InMemoryMetricReader metricReader;

  private final HttpClient http = HttpClient.newHttpClient();

  @BeforeEach
  void clearSpans() {
    spanExporter.reset();
  }

  @Test
  void propagatesW3cContextAndLeaksNoPromptsTokensOrPii() throws Exception {
    String promptCanary = "CANARY-INCIDENT-TEXT-991";
    String nifCanary = "12345678Z";
    String ibanCanary = "ES7921000813610123456789";

    // 1. draft_notice with planted canaries in the incident description
    ObjectNode draftInput = (ObjectNode) JSON.readTree(Files.readAllBytes(DRAFT_FIXTURE));
    ((ObjectNode) draftInput.path("incident").path("description"))
        .put("es", "Averia " + promptCanary + " titular " + nifCanary + " " + ibanCanary);
    JsonNode draftResp = sendSkill("draft_notice", draftInput, "1.0");
    String draftTaskId = draftResp.path("result").path("task").path("id").asString();
    assertThat(draftResp.path("result").path("task").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_COMPLETED");

    // 2. GetTask under the same W3C traceparent
    JsonNode getTaskResp =
        rpc("GetTask", JSON.createObjectNode().put("id", draftTaskId), "1.0", TRACEPARENT);
    assertThat(getTaskResp.path("result").path("id").asString()).isEqualTo(draftTaskId);

    // 3. publish_notice approved (completed) + tampered (rejected)
    ObjectNode notice = (ObjectNode) JSON.readTree(Files.readAllBytes(NOTICE_FIXTURE));
    notice
        .put("notice_id", "ntc-r2n-ca-otel-" + System.nanoTime())
        .put("title", "R2N: retards de fins a 20 minuts")
        .put("body", "R2N: CANARY-NOTICE-BODY-772 amb NIF " + nifCanary);
    String actionId =
        notice.path("action_id").asString() + "-" + notice.path("language").asString();
    String approvalToken = TestApprovals.sign(TestApprovals.publishNotice(notice, actionId));
    ObjectNode publishInput = JSON.createObjectNode();
    publishInput.put("action_id", actionId);
    publishInput.set("notice", notice);
    publishInput.put("approval", approvalToken);

    JsonNode publishResp = sendSkill("publish_notice", publishInput, "1.0");
    assertThat(publishResp.path("result").path("task").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_COMPLETED");

    ObjectNode tamperedInput = publishInput.deepCopy();
    ((ObjectNode) tamperedInput.path("notice")).put("body", "R2N: CANARY-TAMPERED-883");
    JsonNode rejectedResp = sendSkill("publish_notice", tamperedInput, "1.0");
    assertThat(rejectedResp.path("result").path("task").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_REJECTED");

    // 4. Unsupported A2A-Version -> VersionNotSupportedError
    JsonNode badVersionResp =
        rpc("GetTask", JSON.createObjectNode().put("id", draftTaskId), "0.3", TRACEPARENT);
    assertThat(badVersionResp.path("error").path("code").asInt()).isEqualTo(-32009);

    List<SpanData> spans = spanExporter.getFinishedSpanItems();
    assertThat(spans).isNotEmpty();

    // Every span belongs to the caller's W3C trace.
    assertThat(spans).allSatisfy(span -> assertThat(span.getTraceId()).isEqualTo(TRACE_ID));

    List<SpanData> serverSpans =
        spans.stream().filter(s -> s.getKind() == SpanKind.SERVER).toList();
    assertThat(serverSpans).extracting(SpanData::getName).contains("SendMessage", "GetTask");
    assertThat(serverSpans)
        .allSatisfy(s -> assertThat(s.getParentSpanId()).isEqualTo(PARENT_SPAN_ID));
    Set<String> serverIds =
        serverSpans.stream().map(SpanData::getSpanId).collect(Collectors.toSet());

    List<SpanData> agentSpans =
        spans.stream().filter(s -> "invoke_agent comms-agent".equals(s.getName())).toList();
    assertThat(agentSpans).hasSize(3);
    assertThat(agentSpans).allSatisfy(s -> assertThat(serverIds).contains(s.getParentSpanId()));
    Set<String> agentIds = agentSpans.stream().map(SpanData::getSpanId).collect(Collectors.toSet());

    List<SpanData> chatSpans = spans.stream().filter(s -> s.getName().startsWith("chat ")).toList();
    assertThat(chatSpans).hasSizeGreaterThanOrEqualTo(2);
    assertThat(chatSpans)
        .allSatisfy(
            s -> {
              assertThat(agentIds).contains(s.getParentSpanId());
              assertThat(s.getAttributes().get(CommsTelemetry.GEN_AI_INPUT_TOKENS)).isNotNull();
              assertThat(s.getAttributes().get(CommsTelemetry.GEN_AI_OUTPUT_TOKENS)).isNotNull();
              assertThat(s.getAttributes().get(CommsTelemetry.OBSERVATORY_COST_USD)).isNotNull();
              assertThat(s.getAttributes().get(CommsTelemetry.OBSERVATORY_FEATURE))
                  .isEqualTo("draft_notice");
            });

    List<SpanData> publishSpans =
        spans.stream().filter(s -> "publish_notice".equals(s.getName())).toList();
    assertThat(publishSpans).hasSize(2);
    assertThat(publishSpans).allSatisfy(s -> assertThat(agentIds).contains(s.getParentSpanId()));
    assertThat(publishSpans)
        .extracting(s -> s.getAttributes().get(CommsTelemetry.MESH_RESULT))
        .containsExactlyInAnyOrder("published", "approval_payload");
    assertThat(publishSpans)
        .filteredOn(
            s -> "approval_payload".equals(s.getAttributes().get(CommsTelemetry.MESH_RESULT)))
        .singleElement()
        .satisfies(
            s -> {
              assertThat(s.getStatus().getStatusCode()).isEqualTo(StatusCode.ERROR);
              assertThat(s.getStatus().getDescription()).isEmpty();
            });

    // Strict allowlist + zero secret/PII/prompt/completion/token leakage across every span.
    String tokenSignature = approvalToken.split("\\.")[2];
    List<String> forbidden =
        List.of(
            promptCanary,
            "CANARY-NOTICE-BODY-772",
            "CANARY-TAMPERED-883",
            nifCanary,
            ibanCanary,
            approvalToken,
            tokenSignature);
    StringBuilder dump = new StringBuilder();
    for (SpanData span : spans) {
      dump.append(span.getName()).append(' ').append(span.getStatus().getDescription()).append(' ');
      span.getAttributes()
          .forEach(
              (key, value) -> {
                assertThat(TelemetryRedaction.SPAN_KEYS).contains(key.getKey());
                dump.append(key.getKey()).append('=').append(value).append(' ');
              });
      span.getResource()
          .getAttributes()
          .forEach(
              (key, value) -> {
                assertThat(TelemetryRedaction.RESOURCE_KEYS).contains(key.getKey());
                dump.append(key.getKey()).append('=').append(value).append(' ');
              });
      for (EventData event : span.getEvents()) {
        dump.append(event.getName()).append(' ');
        event
            .getAttributes()
            .forEach(
                (key, value) -> {
                  assertThat(TelemetryRedaction.EVENT_KEYS).contains(key.getKey());
                  dump.append(key.getKey()).append('=').append(value).append(' ');
                });
      }
    }
    String dumped = dump.toString();
    for (String secret : forbidden) {
      assertThat(dumped).doesNotContain(secret);
    }

    // Metrics recorded with allowlisted keys only.
    Collection<MetricData> metrics = metricReader.collectAllMetrics();
    assertThat(metrics)
        .extracting(MetricData::getName)
        .contains(
            "gen_ai.client.token.usage",
            "mesh.llm.cost",
            "mesh.side_effects",
            "mesh.a2a.errors");
    for (MetricData metric : metrics) {
      for (var point : metric.getData().getPoints()) {
        for (AttributeKey<?> key : point.getAttributes().asMap().keySet()) {
          assertThat(TelemetryRedaction.METRIC_KEYS).contains(key.getKey());
        }
      }
    }
  }

  private JsonNode sendSkill(String skill, JsonNode data, String version) throws Exception {
    ObjectNode params = JSON.createObjectNode();
    ObjectNode message = params.putObject("message");
    message.put("messageId", "m-otel-" + System.nanoTime());
    message.put("role", "ROLE_USER");
    message.putArray("parts").addObject().set("data", data);
    message.putObject("metadata").put("mesh.skill", skill);
    return rpc("SendMessage", params, version, TRACEPARENT);
  }

  private JsonNode rpc(String method, JsonNode params, String version, String traceparent)
      throws Exception {
    ObjectNode envelope = JSON.createObjectNode();
    envelope.put("jsonrpc", "2.0").put("id", 7).put("method", method).set("params", params);
    HttpRequest request =
        HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/"))
            .header("Content-Type", "application/json")
            .header("A2A-Version", version)
            .header("traceparent", traceparent)
            .POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(envelope)))
            .build();
    HttpResponse<String> response = http.send(request, HttpResponse.BodyHandlers.ofString());
    return JSON.readTree(response.body());
  }
}
