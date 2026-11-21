package com.jasato.mesh.comms.a2a;

import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.card.AgentCardInteropTest;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.jwk.JWKSet;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

/** The A2A v1.0 server over real HTTP, with the fake LLM. */
@SpringBootTest(webEnvironment = WebEnvironment.RANDOM_PORT)
class A2aServerTest {

  static final Path FIXTURES = Path.of("..", "..", "contracts", "fixtures");
  private static final JsonMapper JSON = JsonMapper.builder().build();

  private final HttpClient http = HttpClient.newHttpClient();
  private final ContractValidator validator = new ContractValidator();

  @Value("${local.server.port}")
  private int port;

  @Test
  void servesACardSignedWithTheKeyOfItsJwks() throws Exception {
    HttpResponse<byte[]> card = get(A2aServerConfig.AGENT_CARD_PATH);
    HttpResponse<byte[]> jwks = get(A2aServerConfig.JWKS_PATH);

    List<ECKey> keys =
        JWKSet.parse(new String(jwks.body())).getKeys().stream().map(ECKey.class::cast).toList();
    assertThat(jwks.headers().firstValue("Content-Type")).hasValue("application/jwk-set+json");
    assertThat(keys).singleElement().satisfies(key -> assertThat(key.isPrivate()).isFalse());
    assertThat(AgentCardInteropTest.verifies(card.body(), keys)).isTrue();
    assertThat(AgentCardInteropTest.verifies(card.body(), AgentCardInteropTest.testKeys()))
        .isTrue();
    assertThat(get("/card").body()).isEqualTo(card.body());
  }

  @Test
  void theCardAdvertisesOneJsonRpcInterfaceTwoSkillsAndOAuth2Security() throws Exception {
    JsonNode card = JSON.readTree(get(A2aServerConfig.AGENT_CARD_PATH).body());

    assertThat(card.path("name").asString()).isEqualTo("comms-agent");
    assertThat(card.path("supportedInterfaces")).hasSize(1);
    JsonNode jsonRpc = card.path("supportedInterfaces").get(0);
    assertThat(jsonRpc.path("url").asString()).isEqualTo("http://localhost:18301");
    assertThat(jsonRpc.path("protocolBinding").asString()).isEqualTo("JSONRPC");
    assertThat(jsonRpc.path("protocolVersion").asString()).isEqualTo("1.0");
    assertThat(card.path("skills")).hasSize(2);
    assertThat(card.path("skills").get(0).path("id").asString()).isEqualTo("draft_notice");
    JsonNode publish = card.path("skills").get(1);
    assertThat(publish.path("id").asString()).isEqualTo("publish_notice");
    assertThat(publish.path("description").asString())
        .startsWith("Side effect:")
        .contains("publish-notice-input.v1", "published-notice.v1", "human approval token");
    assertThat(card.path("skills").get(0).path("inputModes").get(0).asString())
        .isEqualTo("application/json");
    assertThat(card.path("capabilities").path("streaming").asBoolean(true)).isFalse();
    assertThat(card.path("capabilities").path("pushNotifications").asBoolean(true)).isFalse();
    JsonNode oauth2 = card.path("securitySchemes").path("oauth2").path("oauth2SecurityScheme");
    JsonNode scopes = oauth2.path("flows").path("clientCredentials").path("scopes");
    assertThat(scopes.has("a2a:draft_notice")).isTrue();
    assertThat(scopes.has("a2a:publish_notice")).isTrue();
    assertThat(card.path("securityRequirements")).hasSize(2);
    assertThat(card.has("url")).as("no v0.3 field").isFalse();
    JsonNode signature = card.path("signatures").get(0);
    JsonNode header =
        JSON.readTree(
            java.util.Base64.getUrlDecoder().decode(signature.path("protected").asString()));
    assertThat(header.path("jku").asString())
        .isEqualTo("http://localhost:18301" + A2aServerConfig.JWKS_PATH);
  }

  @Test
  void closesOtherMethodsAndTheUndeclaredRestPaths() throws Exception {
    var post =
        HttpRequest.newBuilder(uri(A2aServerConfig.AGENT_CARD_PATH))
            .POST(HttpRequest.BodyPublishers.noBody())
            .build();

    var notAllowed = http.send(post, HttpResponse.BodyHandlers.ofByteArray());

    assertProblem(notAllowed, 405, "Method Not Allowed");
    assertThat(notAllowed.headers().firstValue("Allow")).hasValue("GET");
    assertProblem(get("/tasks/any-task"), 404, "Not Found");
  }

  @Test
  void everyOtherErrorIsAProblemThatEchoesNothing() throws Exception {
    assertProblem(get("/no-such-path/secret-token"), 404, "Not Found");
    assertProblem(get("/actuator/env"), 404, "Not Found");
    var delete =
        http.send(
            HttpRequest.newBuilder(uri("/")).DELETE().header("A2A-Version", "1.0").build(),
            HttpResponse.BodyHandlers.ofByteArray());
    assertProblem(delete, 405, "Method Not Allowed");
  }

  @Test
  void capsTheRequestBodyWhetherDeclaredOrStreamed() throws Exception {
    String big =
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"GetTask\",\"params\":{\"id\":\""
            + "x".repeat(300 * 1024)
            + "\"}}";
    var declared =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "application/json")
            .header("A2A-Version", "1.0")
            .POST(HttpRequest.BodyPublishers.ofString(big))
            .build();
    var streamed =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "application/json")
            .header("A2A-Version", "1.0")
            .POST(
                HttpRequest.BodyPublishers.ofInputStream(() ->
                    new java.io.ByteArrayInputStream(
                        big.getBytes(java.nio.charset.StandardCharsets.UTF_8))))
            .build();

    assertProblem(
        http.send(declared, HttpResponse.BodyHandlers.ofByteArray()), 413, "Content Too Large");
    assertProblem(
        http.send(streamed, HttpResponse.BodyHandlers.ofByteArray()), 413, "Content Too Large");
  }

  private static void assertProblem(HttpResponse<byte[]> response, int status, String title) {
    assertThat(response.statusCode()).isEqualTo(status);
    assertThat(response.headers().firstValue("Content-Type")).hasValue("application/problem+json");
    JsonNode problem = JSON.readTree(response.body());
    assertThat(problem.propertyNames()).containsExactlyInAnyOrder("type", "title", "status");
    assertThat(problem.path("title").asString()).isEqualTo(title);
    assertThat(problem.path("status").asInt()).isEqualTo(status);
  }

  @Test
  void rejectsAnotherContentTypeAtTheHttpLevelWithProblemDetails() throws Exception {
    var request =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "text/plain")
            .header("A2A-Version", "1.0")
            .POST(HttpRequest.BodyPublishers.ofString("{\"jsonrpc\":\"2.0\",\"id\":1}"))
            .build();

    var response = http.send(request, HttpResponse.BodyHandlers.ofString());

    assertThat(response.statusCode()).isEqualTo(415);
    assertThat(JSON.readTree(response.body()).has("error")).isFalse();
    assertThat(response.headers().firstValue("Content-Type")).hasValue("application/problem+json");
  }

  @Test
  void answersAStreamingRequestWithAJsonUnsupportedOperationError() throws Exception {
    var request =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "application/json")
            .header("Accept", "text/event-stream")
            .header("A2A-Version", "1.0")
            .POST(
                HttpRequest.BodyPublishers.ofString(
                    "{\"jsonrpc\":\"2.0\",\"id\":3,\"method\":\"SendStreamingMessage\",\"params\":"
                        + "{\"message\":{\"messageId\":\"m-s\",\"role\":\"ROLE_USER\","
                        + "\"parts\":[{\"text\":\"hi\"}]}}}"))
            .build();

    var response = http.send(request, HttpResponse.BodyHandlers.ofString());

    assertThat(response.statusCode()).isEqualTo(200);
    assertThat(response.headers().firstValue("Content-Type"))
        .hasValueSatisfying(type -> assertThat(type).startsWith("application/json"));
    assertThat(JSON.readTree(response.body()).path("error").path("code").asInt()).isEqualTo(-32004);
  }

  @Test
  void answersVersionNotSupportedWithoutA2aVersion10() throws Exception {
    for (String version : new String[] {null, "0.3", "2.0", "1.1"}) {
      JsonNode response = rpc(version, "GetTask", "{\"id\":\"t-1\"}");

      assertThat(response.path("id").asInt()).isEqualTo(7);
      assertThat(response.path("error").path("code").asInt()).as(version).isEqualTo(-32009);
    }
  }

  @Test
  void keepsTheRequestIdOfARejectedVersionWhenItHasOne() throws Exception {
    assertThat(
            raw(null, "{\"jsonrpc\":\"2.0\",\"id\":\"abc\",\"method\":\"GetTask\"}")
                .path("id")
                .asString())
        .isEqualTo("abc");
    assertThat(noId(raw("0.3", "not json"))).isTrue();
    assertThat(noId(raw("0.3", "{\"id\":{\"x\":1}}"))).isTrue();
  }

  @Test
  void acceptsAPatchVersionOf10() throws Exception {
    JsonNode response = rpc("1.0.1", "GetTask", "{\"id\":\"no-such-task\"}");

    assertThat(response.path("error").path("code").asInt()).isEqualTo(-32001);
  }

  @Test
  void draftsOneValidatedArtifactPerLanguage() throws Exception {
    JsonNode task = send(fixture("draft-notice-input.v1/valid/r2n-ca-es-all-channels.json"));

    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    JsonNode artifacts = task.path("artifacts");
    assertThat(artifacts).hasSize(2);
    for (JsonNode artifact : artifacts) {
      JsonNode draft = artifact.path("parts").get(0).path("data");
      validator.validate("notice-draft.v1", draft);
      assertThat(draft.path("ai_disclosure").path("generated").asBoolean()).isTrue();
      assertThat(draft.path("generated_by").path("model").asString()).isEqualTo("fake-llm");
      assertThat(draft.path("notice_id").asString())
          .isEqualTo("ntc-r2n-notice-" + draft.path("language").asString());
      JsonNode metadata = artifact.path("metadata");
      assertThat(metadata.path("mesh.path").asString()).isEqualTo("llm");
      assertThat(metadata.path("mesh.contract").asString()).isEqualTo("notice-draft.v1");
      validator.validate("usage.v1", integral(metadata.path("mesh.usage")));
    }
    assertThat(artifacts.get(0).path("parts").get(0).path("data").path("language").asString())
        .isEqualTo("ca");
    JsonNode total = integral(task.path("metadata").path("mesh.usage"));
    validator.validate("usage.v1", total);
    assertThat(total.path("model").asString()).isEqualTo("fake-llm");
    assertThat(total.path("input_tokens").asLong())
        .isPositive()
        .isEqualTo(
            artifacts.get(0).path("metadata").path("mesh.usage").path("input_tokens").asLong()
                + artifacts
                    .get(1)
                    .path("metadata")
                    .path("mesh.usage")
                    .path("input_tokens")
                    .asLong());
  }

  @Test
  void selectsTheSkillFromMeshSkillAndFailsAnyOther() throws Exception {
    JsonNode input = fixture("draft-notice-input.v1/valid/r4-strike-es-web-no-budget.json");

    JsonNode named = send(input, "draft_notice");
    JsonNode other = send(input, "open_ticket");

    assertThat(named.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(other.path("status").path("state").asString()).isEqualTo("TASK_STATE_FAILED");
    assertThat(statusText(other)).contains("mesh.skill must be draft_notice");
    assertThat(other.path("metadata").path("mesh.usage").path("model").asString())
        .isEqualTo("template");
  }

  @Test
  void fallsBackToTemplatesWhenTheBudgetIsBelowTheFloor() throws Exception {
    JsonNode task =
        send(fixture("draft-notice-input.v1/valid/prompt-injection-three-languages.json"));

    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(task.path("artifacts")).hasSize(3);
    for (JsonNode artifact : task.path("artifacts")) {
      JsonNode draft = artifact.path("parts").get(0).path("data");
      validator.validate("notice-draft.v1", draft);
      assertThat(draft.path("generated_by").path("model").asString()).isEqualTo("template");
      assertThat(draft.path("body").asString())
          .contains("R11")
          .doesNotContainIgnoringCase("ignore");
      assertThat(artifact.path("metadata").path("mesh.fallback_reason").asString())
          .isEqualTo("budget");
    }
  }

  @Test
  void failsTheTaskOnInputThatBreaksTheContract() throws Exception {
    ObjectNode input =
        (ObjectNode) fixture("draft-notice-input.v1/valid/r2n-ca-es-all-channels.json");
    input.putArray("languages").add("fr");

    JsonNode task = send(input);

    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_FAILED");
    assertThat(statusText(task)).contains("/languages/0 enum").doesNotContain("fr");
    assertThat(task.path("artifacts")).isEmpty();
  }

  @Test
  void failsTheTaskWhenTheDiagnosisBelongsToAnotherIncident() throws Exception {
    ObjectNode input =
        (ObjectNode) fixture("draft-notice-input.v1/valid/r4-strike-es-web-no-budget.json");
    ((ObjectNode) input.path("diagnosis")).put("incident_id", "rp-other");

    JsonNode task = send(input);

    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_FAILED");
    assertThat(statusText(task)).contains("another incident");
  }

  @Test
  void failsTheTaskWhenTheMessageIsNotOneDataPart() throws Exception {
    JsonNode response =
        rpc(
            "1.0",
            "SendMessage",
            "{\"message\":{\"messageId\":\"m-text\",\"role\":\"ROLE_USER\","
                + "\"parts\":[{\"text\":\"draft a notice\"}]}}");

    JsonNode task = response.path("result").path("task");
    assertThat(task.path("status").path("state").asString()).isEqualTo("TASK_STATE_FAILED");
    assertThat(statusText(task)).contains("exactly one data part");
  }

  @Test
  void getTaskReturnsTheCompletedTaskAndCancelTaskRefusesIt() throws Exception {
    JsonNode task = send(fixture("draft-notice-input.v1/valid/r4-strike-es-web-no-budget.json"));
    String id = task.path("id").asString();

    JsonNode fetched = rpc("1.0", "GetTask", "{\"id\":\"" + id + "\"}").path("result");
    JsonNode cancel = rpc("1.0", "CancelTask", "{\"id\":\"" + id + "\"}");

    assertThat(fetched.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(fetched.path("artifacts")).hasSize(1);
    assertThat(cancel.path("error").path("code").asInt()).isEqualTo(-32002);
  }

  private static boolean noId(JsonNode response) {
    return response.path("error").path("code").asInt() == -32009
        && (response.path("id").isNull() || response.path("id").isMissingNode());
  }

  private static String statusText(JsonNode task) {
    return task.path("status").path("message").path("parts").get(0).path("text").asString();
  }

  // Struct numbers travel as doubles; usage.v1 counts tokens as integers.
  private static JsonNode integral(JsonNode usage) {
    ObjectNode copy = (ObjectNode) usage.deepCopy();
    copy.put("input_tokens", usage.path("input_tokens").asLong());
    copy.put("output_tokens", usage.path("output_tokens").asLong());
    return copy;
  }

  private static JsonNode fixture(String path) throws IOException {
    return JSON.readTree(Files.readAllBytes(FIXTURES.resolve(path)));
  }

  private JsonNode send(JsonNode input) throws Exception {
    return send(input, null);
  }

  private JsonNode send(JsonNode input, String skill) throws Exception {
    ObjectNode params = JSON.createObjectNode();
    ObjectNode message = params.putObject("message");
    message.put("messageId", "m-" + System.nanoTime());
    message.put("role", "ROLE_USER");
    message.putArray("parts").addObject().set("data", input);
    if (skill != null) {
      message.putObject("metadata").put("mesh.skill", skill);
    }
    JsonNode response = rpc("1.0", "SendMessage", JSON.writeValueAsString(params));
    assertThat(response.has("error")).as(response.toString()).isFalse();
    return response.path("result").path("task");
  }

  private JsonNode rpc(String version, String method, String params) throws Exception {
    return raw(
        version,
        "{\"jsonrpc\":\"2.0\",\"id\":7,\"method\":\"" + method + "\",\"params\":" + params + "}");
  }

  private JsonNode raw(String version, String body) throws Exception {
    var request =
        HttpRequest.newBuilder(uri("/"))
            .header("Content-Type", "application/json")
            .POST(HttpRequest.BodyPublishers.ofString(body));
    if (version != null) {
      request.header("A2A-Version", version);
    }
    return JSON.readTree(http.send(request.build(), HttpResponse.BodyHandlers.ofString()).body());
  }

  private HttpResponse<byte[]> get(String path) throws Exception {
    return http.send(
        HttpRequest.newBuilder(uri(path)).build(), HttpResponse.BodyHandlers.ofByteArray());
  }

  private URI uri(String path) {
    return URI.create("http://127.0.0.1:" + port + path);
  }
}
