package com.jasato.mesh.comms.security;

import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.a2a.A2aServerConfig;
import com.jasato.mesh.comms.approval.TestApprovals;
import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.crypto.RSASSASigner;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.KeyUse;
import com.nimbusds.jose.jwk.RSAKey;
import com.nimbusds.jose.jwk.gen.RSAKeyGenerator;
import com.nimbusds.jwt.JWTClaimsSet;
import com.nimbusds.jwt.PlainJWT;
import com.nimbusds.jwt.SignedJWT;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.Date;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

/**
 * Full-stack HTTP security matrix for {@code comms-agent} with OAuth2 Bearer verification enabled:
 * negative attack cases, per-skill scopes, cross-caller task isolation and two-credential
 * side-effect enforcement.
 */
@SpringBootTest(
    webEnvironment = WebEnvironment.RANDOM_PORT,
    properties = {"mesh.auth.disabled=false"})
class BearerAuthMatrixTest {

  private static final String ISSUER = "https://auth.mesh.jasato.com/realms/mesh";
  private static final Path FIXTURES = Path.of("..", "..", "contracts", "fixtures");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final AtomicInteger IDS = new AtomicInteger();

  private static HttpServer jwksServer;
  private static RSAKey idpKey;
  private static RSAKey strangerKey;

  private final HttpClient http = HttpClient.newHttpClient();

  @Value("${local.server.port}")
  private int port;

  @DynamicPropertySource
  static void registerAuthProperties(DynamicPropertyRegistry registry) throws Exception {
    idpKey =
        new RSAKeyGenerator(2048)
            .keyID("kc-rsa-1")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    strangerKey =
        new RSAKeyGenerator(2048)
            .keyID("kc-rsa-1")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    byte[] jwks = new JWKSet(idpKey.toPublicJWK()).toString(true).getBytes(StandardCharsets.UTF_8);
    jwksServer = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    jwksServer.createContext(
        "/certs",
        exchange -> {
          exchange.getResponseHeaders().set("Content-Type", "application/json");
          exchange.sendResponseHeaders(200, jwks.length);
          exchange.getResponseBody().write(jwks);
          exchange.close();
        });
    jwksServer.start();
    String jwksUrl = "http://127.0.0.1:" + jwksServer.getAddress().getPort() + "/certs";
    registry.add("mesh.auth.issuer", () -> ISSUER);
    registry.add("mesh.auth.jwks-url", () -> jwksUrl);
    registry.add("mesh.auth.audience", () -> "comms-agent");
  }

  @AfterAll
  static void stopJwksServer() {
    if (jwksServer != null) {
      jwksServer.stop(0);
    }
  }

  @Test
  void publicEndpointsStayOpenWithoutBearerToken() throws Exception {
    for (String path :
        List.of(
            A2aServerConfig.AGENT_CARD_PATH,
            A2aServerConfig.JWKS_PATH,
            "/actuator/health",
            "/public/notices")) {
      HttpResponse<String> response = get(path);
      assertThat(response.statusCode()).as(path).isEqualTo(200);
    }
  }

  @Test
  void rejectsMissingForgedWrongAudienceExpiredAndAlgNoneTokensWith401() throws Exception {
    String body = sendBody("draft_notice", draftFixture());

    HttpResponse<String> missing = post(body, null);
    assertProblem(missing, 401, "missing_bearer", "Bearer realm=\"a2a-mesh\"");

    String wrongAud = mintToken(idpKey, "svc-worker", "ops-agent", "a2a:draft_notice", 300);
    assertProblem(post(body, wrongAud), 401, "invalid_audience", "Bearer realm=\"a2a-mesh\"");

    String expired = mintToken(idpKey, "svc-worker", "comms-agent", "a2a:draft_notice", -120);
    assertProblem(post(body, expired), 401, "token_expired", "Bearer realm=\"a2a-mesh\"");

    String forged = mintToken(strangerKey, "svc-worker", "comms-agent", "a2a:draft_notice", 300);
    HttpResponse<String> forgedRes = post(body, forged);
    assertProblem(forgedRes, 401, "invalid_token", "Bearer realm=\"a2a-mesh\"");
    assertThat(forgedRes.body()).doesNotContain(forged);

    String algNone =
        new PlainJWT(
                new JWTClaimsSet.Builder()
                    .issuer(ISSUER)
                    .subject("svc-worker")
                    .audience("comms-agent")
                    .claim("scope", "a2a:draft_notice")
                    .issueTime(Date.from(Instant.now().minusSeconds(5)))
                    .expirationTime(Date.from(Instant.now().plusSeconds(300)))
                    .build())
            .serialize();
    assertProblem(post(body, algNone), 401, "disallowed_algorithm", "Bearer realm=\"a2a-mesh\"");
  }

  @Test
  void enforcesPerSkillScopesAndIsolatesTasksAcrossCallers() throws Exception {
    String callerA = mintToken(idpKey, "caller-a", "comms-agent", "a2a:draft_notice", 300);
    String callerB = mintToken(idpKey, "caller-b", "comms-agent", "a2a:draft_notice", 300);
    String publishOnly = mintToken(idpKey, "caller-p", "comms-agent", "a2a:publish_notice", 300);

    // publish_notice scope cannot invoke draft_notice -> 403.
    HttpResponse<String> wrongScope = post(sendBody("draft_notice", draftFixture()), publishOnly);
    assertProblem(wrongScope, 403, "insufficient_scope", "Bearer error=\"insufficient_scope\"");

    // Caller A and Caller B each draft one notice.
    HttpResponse<String> resA = post(sendBody("draft_notice", draftFixture()), callerA);
    assertThat(resA.statusCode()).isEqualTo(200);
    String taskA = JSON.readTree(resA.body()).path("result").path("task").path("id").asString();
    assertThat(taskA).isNotBlank();

    HttpResponse<String> resB = post(sendBody("draft_notice", draftFixture()), callerB);
    assertThat(resB.statusCode()).isEqualTo(200);
    String taskB = JSON.readTree(resB.body()).path("result").path("task").path("id").asString();
    assertThat(taskB).isNotBlank();

    // Caller A reads taskA, cannot read or cancel taskB (-32001 TaskNotFoundError).
    JsonNode ownGet =
        JSON.readTree(
            post(rpc("GetTask", JSON.createObjectNode().put("id", taskA)), callerA).body());
    assertThat(ownGet.path("result").path("id").asString()).isEqualTo(taskA);

    JsonNode crossGet =
        JSON.readTree(
            post(rpc("GetTask", JSON.createObjectNode().put("id", taskB)), callerA).body());
    assertThat(crossGet.path("error").path("code").asInt()).isEqualTo(-32001);

    JsonNode crossCancel =
        JSON.readTree(
            post(rpc("CancelTask", JSON.createObjectNode().put("id", taskB)), callerA).body());
    assertThat(crossCancel.path("error").path("code").asInt()).isEqualTo(-32001);

    // ListTasks returns only the caller's own tasks.
    JsonNode listA = JSON.readTree(post(rpc("ListTasks", JSON.createObjectNode()), callerA).body());
    List<String> idsA =
        listA.path("result").path("tasks").valueStream().map(n -> n.path("id").asString()).toList();
    assertThat(idsA).contains(taskA).doesNotContain(taskB);
  }

  @Test
  void publishNoticeRequiresBothOAuthScopeAndHumanApprovalToken() throws Exception {
    ObjectNode notice = validNotice();
    String actionId =
        notice.path("action_id").asString() + "-" + notice.path("language").asString();
    String approval = TestApprovals.sign(TestApprovals.publishNotice(notice, actionId));
    ObjectNode approvedInput = JSON.createObjectNode();
    approvedInput.put("action_id", actionId);
    approvedInput.set("notice", notice);
    approvedInput.put("approval", approval);

    String draftOnly = mintToken(idpKey, "worker", "comms-agent", "a2a:draft_notice", 300);
    String publishScope = mintToken(idpKey, "worker", "comms-agent", "a2a:publish_notice", 300);

    // Credential 2 (valid approval) WITHOUT Credential 1 (a2a:publish_notice) -> 403!
    HttpResponse<String> noScope = post(sendBody("publish_notice", approvedInput), draftOnly);
    assertProblem(noScope, 403, "insufficient_scope", "Bearer error=\"insufficient_scope\"");

    // Credential 1 (a2a:publish_notice) WITH tampered payload -> task REJECTED!
    ObjectNode tampered = approvedInput.deepCopy();
    ((ObjectNode) tampered.path("notice")).put("body", "R2N: text manipulat.");
    HttpResponse<String> badApproval = post(sendBody("publish_notice", tampered), publishScope);
    assertThat(badApproval.statusCode()).isEqualTo(200);
    JsonNode rejectedTask = JSON.readTree(badApproval.body()).path("result").path("task");
    assertThat(rejectedTask.path("status").path("state").asString())
        .isEqualTo("TASK_STATE_REJECTED");
    assertThat(rejectedTask.path("metadata").path("mesh.reason").asString())
        .isEqualTo("approval_payload");

    // BOTH valid credentials -> COMPLETED and visible on public /public/notices!
    HttpResponse<String> ok = post(sendBody("publish_notice", approvedInput), publishScope);
    assertThat(ok.statusCode()).isEqualTo(200);
    JsonNode completed = JSON.readTree(ok.body()).path("result").path("task");
    assertThat(completed.path("status").path("state").asString()).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(get("/public/notices").body()).contains(notice.path("notice_id").asString());
  }

  @Test
  void blocksLenientJsonOmittedSkillAndPathParameterPerimeterBypasses() throws Exception {
    String draftOnly = mintToken(idpKey, "worker-d", "comms-agent", "a2a:draft_notice", 300);
    String publishOnly = mintToken(idpKey, "worker-p", "comms-agent", "a2a:publish_notice", 300);

    // P1-1: lenient JSON comments (accepted by Gson, rejected by Jackson) must fail closed 400.
    String commentedPublish = "/* comment */" + sendBody("publish_notice", validNotice());
    HttpResponse<String> lenient = post(commentedPublish, draftOnly);
    assertThat(lenient.statusCode()).isEqualTo(400);
    assertThat(lenient.headers().firstValue("Content-Type")).hasValue("application/problem+json");

    // Non-object JSON array must also fail closed 400.
    HttpResponse<String> arrayBody = post("[]", draftOnly);
    assertThat(arrayBody.statusCode()).isEqualTo(400);
    assertThat(arrayBody.headers().firstValue("Content-Type")).hasValue("application/problem+json");

    // P1-2: omitted mesh.skill defaults to draft_notice -> publish_notice-only token gets 403.
    ObjectNode omittedParams = JSON.createObjectNode();
    ObjectNode omittedMsg = omittedParams.putObject("message");
    omittedMsg.put("messageId", "m-omit-" + System.nanoTime());
    omittedMsg.put("role", "ROLE_USER");
    omittedMsg.putArray("parts").addObject().set("data", draftFixture());
    HttpResponse<String> omittedRes = post(rpc("SendMessage", omittedParams), publishOnly);
    assertProblem(omittedRes, 403, "insufficient_scope", "Bearer error=\"insufficient_scope\"");

    // P1-3: path parameter /;x=1 and double slash // must not bypass BearerAuthFilter.
    HttpResponse<String> paramUnauth =
        postAt("/;x=1", sendBody("draft_notice", draftFixture()), null);
    assertProblem(paramUnauth, 401, "missing_bearer", "Bearer realm=\"a2a-mesh\"");

    HttpResponse<String> paramAuthed =
        postAt("/;x=1", sendBody("draft_notice", draftFixture()), draftOnly);
    assertThat(paramAuthed.statusCode()).isEqualTo(400);
    assertThat(paramAuthed.headers().firstValue("Content-Type"))
        .hasValue("application/problem+json");

    HttpResponse<String> doubleSlashUnauth =
        postAt("//", sendBody("draft_notice", draftFixture()), null);
    assertProblem(doubleSlashUnauth, 401, "missing_bearer", "Bearer realm=\"a2a-mesh\"");

    HttpResponse<String> doubleSlashAuthed =
        postAt("//", sendBody("draft_notice", draftFixture()), draftOnly);
    assertThat(doubleSlashAuthed.statusCode()).isEqualTo(400);
  }

  private static String mintToken(
      RSAKey key, String sub, String aud, String scope, long expOffsetSeconds) throws Exception {
    Instant now = Instant.now();
    JWTClaimsSet claims =
        new JWTClaimsSet.Builder()
            .issuer(ISSUER)
            .subject(sub)
            .audience(aud)
            .claim("azp", sub)
            .claim("scope", scope)
            .issueTime(Date.from(now.minusSeconds(5)))
            .expirationTime(Date.from(now.plusSeconds(expOffsetSeconds)))
            .build();
    SignedJWT jwt =
        new SignedJWT(
            new JWSHeader.Builder(JWSAlgorithm.RS256).keyID(key.getKeyID()).build(), claims);
    jwt.sign(new RSASSASigner(key));
    return jwt.serialize();
  }

  private static JsonNode draftFixture() throws Exception {
    return JSON.readTree(
        Files.readAllBytes(
            FIXTURES.resolve("draft-notice-input.v1/valid/r4-strike-es-web-no-budget.json")));
  }

  private static ObjectNode validNotice() throws Exception {
    Path path = FIXTURES.resolve("notice-draft.v1/valid/r2n-ca.json");
    ObjectNode notice = (ObjectNode) JSON.readTree(Files.readAllBytes(path));
    return notice
        .put("notice_id", "ntc-auth-ca-" + System.nanoTime() + "-" + IDS.incrementAndGet())
        .put("title", "R2N: retards de fins a 20 minuts");
  }

  private static String sendBody(String skill, JsonNode data) {
    ObjectNode params = JSON.createObjectNode();
    ObjectNode message = params.putObject("message");
    message.put("messageId", "m-auth-" + System.nanoTime() + "-" + IDS.incrementAndGet());
    message.put("role", "ROLE_USER");
    message.putArray("parts").addObject().set("data", data);
    message.putObject("metadata").put("mesh.skill", skill);
    return rpc("SendMessage", params);
  }

  private static String rpc(String method, JsonNode params) {
    ObjectNode envelope = JSON.createObjectNode();
    envelope.put("jsonrpc", "2.0").put("id", IDS.incrementAndGet()).put("method", method);
    envelope.set("params", params);
    return JSON.writeValueAsString(envelope);
  }

  private HttpResponse<String> post(String body, String bearerToken) throws Exception {
    return postAt("/", body, bearerToken);
  }

  private HttpResponse<String> postAt(String path, String body, String bearerToken)
      throws Exception {
    HttpRequest.Builder req =
        HttpRequest.newBuilder(uri(path))
            .header("Content-Type", "application/json")
            .header("A2A-Version", "1.0")
            .POST(HttpRequest.BodyPublishers.ofString(body));
    if (bearerToken != null) {
      req.header("Authorization", "Bearer " + bearerToken);
    }
    return http.send(req.build(), HttpResponse.BodyHandlers.ofString());
  }

  private HttpResponse<String> get(String path) throws Exception {
    return http.send(
        HttpRequest.newBuilder(uri(path)).GET().build(), HttpResponse.BodyHandlers.ofString());
  }

  private URI uri(String path) {
    return URI.create("http://127.0.0.1:" + port + path);
  }

  private static void assertProblem(
      HttpResponse<String> response, int status, String code, String wwwAuth) {
    assertThat(response.statusCode()).isEqualTo(status);
    assertThat(response.headers().firstValue("Content-Type")).hasValue("application/problem+json");
    assertThat(response.headers().firstValue("WWW-Authenticate")).hasValue(wwwAuth);
    JsonNode problem = JSON.readTree(response.body());
    assertThat(problem.path("status").asInt()).isEqualTo(status);
    assertThat(problem.path("code").asString()).isEqualTo(code);
    assertThat(problem.has("error")).isFalse();
  }
}
