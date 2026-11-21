package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

/** A repeat of a delivery that hangs in the LLM fails after the repeat timeout, not with it. */
@SpringBootTest(
    webEnvironment = WebEnvironment.RANDOM_PORT,
    properties = {
      "mesh.llm.fake-mode=slow",
      "mesh.notice.llm-timeout=3s",
      "mesh.a2a.repeat-timeout=200ms"
    })
class HungFirstDeliveryTest {

  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Path INPUT =
      Path.of(
          "..",
          "..",
          "contracts",
          "fixtures",
          "draft-notice-input.v1",
          "valid",
          "r4-strike-es-web-no-budget.json");

  private final HttpClient http = HttpClient.newHttpClient();

  @Value("${local.server.port}")
  private int port;

  @Test
  void theRepeatFailsClearlyWhileTheFirstDeliveryIsStillDrafting() throws Exception {
    String body = sendMessage("m-hung-" + System.nanoTime());
    CompletableFuture<HttpResponse<String>> first =
        http.sendAsync(request(body), HttpResponse.BodyHandlers.ofString());
    // The first delivery waits 3 s for the fake LLM before it drafts from the template.
    Thread.sleep(500);

    JsonNode repeat =
        JSON.readTree(http.send(request(body), HttpResponse.BodyHandlers.ofString()).body());
    JsonNode original = JSON.readTree(first.get(30, TimeUnit.SECONDS).body());

    // Whichever reached the agent first drafts; the other one fails once its wait is over.
    List<JsonNode> tasks =
        List.of(original.path("result").path("task"), repeat.path("result").path("task"));
    assertThat(tasks)
        .extracting(task -> task.path("status").path("state").asString())
        .containsExactlyInAnyOrder("TASK_STATE_COMPLETED", "TASK_STATE_FAILED");
    JsonNode failed =
        tasks.stream()
            .filter(task -> task.path("status").path("state").asString().endsWith("FAILED"))
            .findFirst()
            .orElseThrow();
    assertThat(failed.path("status").path("message").path("parts").get(0).path("text").asString())
        .contains("still running after 200 ms");
  }

  private static String sendMessage(String messageId) throws Exception {
    ObjectNode envelope = JSON.createObjectNode();
    envelope.put("jsonrpc", "2.0").put("id", 1).put("method", "SendMessage");
    ObjectNode message = envelope.putObject("params").putObject("message");
    message.put("messageId", messageId).put("role", "ROLE_USER");
    message.putArray("parts").addObject().set("data", JSON.readTree(Files.readAllBytes(INPUT)));
    return JSON.writeValueAsString(envelope);
  }

  private HttpRequest request(String body) {
    return HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/"))
        .header("Content-Type", "application/json")
        .header("A2A-Version", "1.0")
        .POST(HttpRequest.BodyPublishers.ofString(body))
        .build();
  }
}
