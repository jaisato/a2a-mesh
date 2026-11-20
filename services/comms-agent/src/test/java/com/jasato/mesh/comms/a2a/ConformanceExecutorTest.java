package com.jasato.mesh.comms.a2a;

import static org.assertj.core.api.Assertions.assertThat;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/** The TCK scenarios, wired only with mesh.a2a.conformance-scenarios=true. */
@SpringBootTest(
    webEnvironment = WebEnvironment.RANDOM_PORT,
    properties = "mesh.a2a.conformance-scenarios=true")
class ConformanceExecutorTest {

  private static final JsonMapper JSON = JsonMapper.builder().build();
  private final HttpClient http = HttpClient.newHttpClient();

  @Value("${local.server.port}")
  private int port;

  @Test
  void completesWithTheScenarioMessageAndArtifacts() throws Exception {
    assertThat(
            task("tck-complete-task-1")
                .path("status")
                .path("message")
                .path("parts")
                .get(0)
                .path("text")
                .asString())
        .isEqualTo("Hello from TCK");
    assertThat(artifactPart("tck-artifact-text-1").path("text").asString())
        .isEqualTo("Generated text content");
    assertThat(artifactPart("tck-artifact-file-1").path("raw").asString()).isEqualTo("dGNr");
    assertThat(artifactPart("tck-artifact-file-url-1").path("url").asString())
        .isEqualTo("https://example.com/output.txt");
    assertThat(artifactPart("tck-artifact-data-1").path("data").path("key").asString())
        .isEqualTo("value");
  }

  @Test
  void returnsAMessageWaitsForInputCancelsAndRejects() throws Exception {
    assertThat(
            send("tck-message-response-1")
                .path("result")
                .path("message")
                .path("parts")
                .get(0)
                .path("text")
                .asString())
        .isEqualTo("Direct message response");
    JsonNode waiting = task("tck-input-required-1");
    assertThat(waiting.path("status").path("state").asString())
        .isEqualTo("TASK_STATE_INPUT_REQUIRED");
    JsonNode canceled = rpc("CancelTask", "{\"id\":\"" + waiting.path("id").asString() + "\"}");
    assertThat(canceled.path("result").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_CANCELED");
    assertThat(send("tck-reject-task-1").path("error").path("message").asString())
        .isEqualTo("rejected");
  }

  @Test
  void anyOtherMessageReachesTheSkill() throws Exception {
    assertThat(task("tck-unknown-1").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_FAILED");
    assertThat(
            task("m-1").path("status").path("message").path("parts").get(0).path("text").asString())
        .contains("exactly one data part");
  }

  private JsonNode artifactPart(String messageId) throws Exception {
    JsonNode task = task(messageId);
    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    return task.path("artifacts").get(0).path("parts").get(0);
  }

  private JsonNode task(String messageId) throws Exception {
    return send(messageId).path("result").path("task");
  }

  private JsonNode send(String messageId) throws Exception {
    return rpc(
        "SendMessage",
        "{\"message\":{\"messageId\":\""
            + messageId
            + "\",\"role\":\"ROLE_USER\",\"parts\":[{\"text\":\"hi\"}]}}");
  }

  private JsonNode rpc(String method, String params) throws Exception {
    var request =
        HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/"))
            .header("Content-Type", "application/json")
            .header("A2A-Version", "1.0")
            .POST(
                HttpRequest.BodyPublishers.ofString(
                    "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\""
                        + method
                        + "\",\"params\":"
                        + params
                        + "}"))
            .build();
    return JSON.readTree(http.send(request, HttpResponse.BodyHandlers.ofString()).body());
  }
}
