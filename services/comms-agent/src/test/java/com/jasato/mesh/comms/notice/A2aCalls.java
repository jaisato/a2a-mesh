package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.approval.TestApprovals;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

/** JSON-RPC calls to a running comms-agent and publish_notice inputs approved by the test key. */
final class A2aCalls {

  static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Path NOTICE =
      Path.of("..", "..", "contracts", "fixtures", "notice-draft.v1", "valid", "r2n-ca.json");
  private static final AtomicInteger IDS = new AtomicInteger();

  private final HttpClient http = HttpClient.newHttpClient();
  private final int port;

  A2aCalls(int port) {
    this.port = port;
  }

  /**
   * The r2n-ca fixture notice under a notice_id no other test uses, with a title that names its
   * line id: the fixture says "R2 Nord" only, which the draft policy refuses to publish.
   */
  static ObjectNode notice() {
    try {
      ObjectNode notice = (ObjectNode) JSON.readTree(Files.readAllBytes(NOTICE));
      return notice
          .put("notice_id", "ntc-r2n-ca-" + System.nanoTime() + "-" + IDS.incrementAndGet())
          .put("title", "R2N: retards de fins a 20 minuts");
    } catch (Exception e) {
      throw new IllegalStateException(e);
    }
  }

  /** A publish-notice-input.v1 for {@code notice} with {@code approval}. */
  static ObjectNode input(JsonNode notice, String approval) {
    ObjectNode input = JSON.createObjectNode();
    input.put(
        "action_id",
        notice.path("action_id").asString() + "-" + notice.path("language").asString());
    input.set("notice", notice);
    input.put("approval", approval);
    return input;
  }

  /** A publish-notice-input.v1 for {@code notice}, approved as is. */
  static ObjectNode approved(JsonNode notice) {
    return input(notice, TestApprovals.sign(claims(notice)));
  }

  /** Valid claims approving {@code notice} under its own action. */
  static Map<String, Object> claims(JsonNode notice) {
    return TestApprovals.publishNotice(
        notice, notice.path("action_id").asString() + "-" + notice.path("language").asString());
  }

  /** SendMessage with one data part, routed by {@code mesh.skill}; returns the task. */
  JsonNode send(JsonNode input, String skill) throws Exception {
    return sendParts(List.of(input), skill);
  }

  JsonNode sendParts(List<JsonNode> data, String skill) throws Exception {
    ObjectNode params = JSON.createObjectNode();
    ObjectNode message = params.putObject("message");
    message.put("messageId", "m-" + System.nanoTime() + "-" + IDS.incrementAndGet());
    message.put("role", "ROLE_USER");
    ArrayNode parts = message.putArray("parts");
    data.forEach(part -> parts.addObject().set("data", part));
    if (skill != null) {
      message.putObject("metadata").put("mesh.skill", skill);
    }
    JsonNode response = rpc("SendMessage", params);
    if (response.has("error")) {
      throw new IllegalStateException(response.toString());
    }
    return response.path("result").path("task");
  }

  JsonNode rpc(String method, JsonNode params) throws Exception {
    return JSON.readTree(rpcText(method, params));
  }

  String rpcText(String method, JsonNode params) throws Exception {
    ObjectNode envelope = JSON.createObjectNode();
    envelope.put("jsonrpc", "2.0").put("id", 7).put("method", method).set("params", params);
    HttpRequest request =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "application/json")
            .header("A2A-Version", "1.0")
            .POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(envelope)))
            .build();
    return http.send(request, HttpResponse.BodyHandlers.ofString()).body();
  }

  HttpResponse<String> get(String path) throws Exception {
    return http.send(
        HttpRequest.newBuilder(uri(path)).build(), HttpResponse.BodyHandlers.ofString());
  }

  HttpResponse<String> request(String method, String path) throws Exception {
    return http.send(
        HttpRequest.newBuilder(uri(path))
            .method(method, HttpRequest.BodyPublishers.noBody())
            .build(),
        HttpResponse.BodyHandlers.ofString());
  }

  static String state(JsonNode task) {
    return task.path("status").path("state").asString();
  }

  static String statusText(JsonNode task) {
    return task.path("status").path("message").path("parts").get(0).path("text").asString();
  }

  static String reason(JsonNode task) {
    return task.path("metadata").path("mesh.reason").asString(null);
  }

  private URI uri(String path) {
    return URI.create("http://127.0.0.1:" + port + path);
  }
}
