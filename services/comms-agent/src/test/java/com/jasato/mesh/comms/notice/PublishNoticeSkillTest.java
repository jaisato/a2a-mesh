package com.jasato.mesh.comms.notice;

import static com.jasato.mesh.comms.notice.A2aCalls.JSON;
import static com.jasato.mesh.comms.notice.A2aCalls.approved;
import static com.jasato.mesh.comms.notice.A2aCalls.claims;
import static com.jasato.mesh.comms.notice.A2aCalls.input;
import static com.jasato.mesh.comms.notice.A2aCalls.notice;
import static com.jasato.mesh.comms.notice.A2aCalls.reason;
import static com.jasato.mesh.comms.notice.A2aCalls.state;
import static com.jasato.mesh.comms.notice.A2aCalls.statusText;
import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.approval.TestApprovals;
import com.jasato.mesh.comms.contracts.ContractValidator;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ObjectNode;

/** publish_notice over real HTTP, with the test approver key and the in-memory store. */
@SpringBootTest(webEnvironment = WebEnvironment.RANDOM_PORT)
class PublishNoticeSkillTest {

  private static final String SKILL = "publish_notice";
  private final ContractValidator validator = new ContractValidator();

  @Value("${local.server.port}")
  private int port;

  private A2aCalls a2a;

  @BeforeEach
  void client() {
    a2a = new A2aCalls(port);
  }

  @Test
  void publishesAnApprovedNoticeAndAnswersARetryWithTheFirstResult() throws Exception {
    ObjectNode notice = notice();
    ObjectNode input = approved(notice);

    JsonNode task = a2a.send(input, SKILL);
    JsonNode retry = a2a.send(input, SKILL);

    assertThat(state(task)).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(reason(task)).isNull();
    assertThat(task.path("metadata").path("mesh.usage").path("model").asString())
        .isEqualTo("rules");
    JsonNode artifact = task.path("artifacts").get(0);
    assertThat(artifact.path("name").asString()).isEqualTo("published-notice");
    JsonNode published = artifact.path("parts").get(0).path("data");
    validator.validate("published-notice.v1", published);
    assertThat(published.path("notice_id").asString())
        .isEqualTo(notice.path("notice_id").asString());
    assertThat(published.path("channels")).isEqualTo(notice.path("channels"));
    assertThat(Instant.parse(published.path("published_at").asString()))
        .isBetween(Instant.now().minusSeconds(60), Instant.now());
    assertThat(state(retry)).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(retry.path("artifacts").get(0).path("parts").get(0).path("data"))
        .isEqualTo(published);
  }

  @Test
  void neitherTheAnswerNorTheStoredTaskKeepsTheToken() throws Exception {
    ObjectNode input = approved(notice());
    String token = input.path("approval").asString();
    ObjectNode params = JSON.createObjectNode();
    ObjectNode message = params.putObject("message");
    message.put("messageId", "m-token-" + System.nanoTime()).put("role", "ROLE_USER");
    message.putArray("parts").addObject().set("data", input);
    message.putObject("metadata").put("mesh.skill", SKILL);
    params.putObject("configuration").put("historyLength", 10);

    String answer = a2a.rpcText("SendMessage", params);
    String id = JSON.readTree(answer).path("result").path("task").path("id").asString();
    String fetched =
        a2a.rpcText("GetTask", JSON.createObjectNode().put("id", id).put("historyLength", 10));

    assertThat(JSON.readTree(fetched).path("result").path("status").path("state").asString())
        .isEqualTo("TASK_STATE_COMPLETED");
    for (String document : List.of(answer, fetched)) {
      assertThat(document).doesNotContain(token).doesNotContain(token.split("\\.")[2]);
    }
  }

  @Test
  void aSecondApprovalGetsTheFirstResultAndAnEditedNoticeUnderTheSameIdIsAConflict()
      throws Exception {
    ObjectNode notice = notice();
    JsonNode first = a2a.send(approved(notice), SKILL);
    ObjectNode edited = notice.deepCopy().put("title", "R2N: retards de fins a 30 minuts");

    JsonNode second = a2a.send(approved(notice), SKILL);
    JsonNode conflict = a2a.send(approved(edited), SKILL);

    assertThat(second.path("artifacts")).isEqualTo(first.path("artifacts"));
    assertThat(state(conflict)).isEqualTo("TASK_STATE_REJECTED");
    assertThat(reason(conflict)).isEqualTo("notice_conflict");
    assertThat(statusText(conflict)).isEqualTo("publish_notice rejected: notice_conflict");
  }

  @Test
  void aJtiThatApprovedOneNoticeCannotApproveAnother() throws Exception {
    ObjectNode notice = notice();
    Map<String, Object> claims = claims(notice);
    a2a.send(input(notice, TestApprovals.sign(claims)), SKILL);
    ObjectNode other = notice();
    Map<String, Object> reused = claims(other);
    reused.put("jti", claims.get("jti"));

    JsonNode task = a2a.send(input(other, TestApprovals.sign(reused)), SKILL);

    assertThat(state(task)).isEqualTo("TASK_STATE_REJECTED");
    assertThat(reason(task)).isEqualTo("approval_jti_reused");
  }

  @Test
  void anApprovalThatExpiredAfterPublishingGetsTheFirstResultAndAuthorisesNothingElse()
      throws Exception {
    ObjectNode notice = notice();
    Map<String, Object> claims = claims(notice);
    JsonNode first = a2a.send(input(notice, TestApprovals.sign(claims)), SKILL);
    ObjectNode other = notice();
    Map<String, Object> reused = claims(other);
    reused.put("jti", claims.get("jti"));

    JsonNode redelivery = a2a.send(input(notice, TestApprovals.sign(expired(claims))), SKILL);
    JsonNode neverUsed =
        a2a.send(input(notice, TestApprovals.sign(expired(claims(notice)))), SKILL);
    JsonNode another = a2a.send(input(other, TestApprovals.sign(expired(reused))), SKILL);

    assertThat(state(first)).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(state(redelivery)).isEqualTo("TASK_STATE_COMPLETED");
    assertThat(redelivery.path("artifacts")).isEqualTo(first.path("artifacts"));
    for (JsonNode refused : List.of(neverUsed, another)) {
      assertThat(state(refused)).isEqualTo("TASK_STATE_REJECTED");
      assertThat(reason(refused)).isEqualTo("approval_expired");
      assertThat(refused.path("artifacts").isEmpty()).isTrue();
    }
  }

  /** {@code claims} issued an hour ago with a 600 s lifetime: expiry is their one failure. */
  private static Map<String, Object> expired(Map<String, Object> claims) {
    Map<String, Object> expired = new LinkedHashMap<>(claims);
    long past = Instant.now().getEpochSecond() - 3600;
    expired.put("iat", past);
    expired.put("exp", past + 600);
    return expired;
  }

  @Test
  void rejectsAnApprovalThatDoesNotBindThisExactNoticeAndSaysNothingElse() throws Exception {
    ObjectNode notice = notice();
    ObjectNode tampered = approved(notice);
    ((ObjectNode) tampered.path("notice")).put("body", "R2N: es reprèn el servei.");
    Map<String, Object> expired = claims(notice);
    long past = Instant.now().getEpochSecond() - 3600;
    expired.put("iat", past);
    expired.put("exp", past + 600);
    Map<String, Object> otherAction = claims(notice);
    ((Map<String, Object>) otherAction.get("act")).put("action_id", "act-r2n-notice-es");

    Map<String, JsonNode> cases =
        Map.of(
            "approval_payload", tampered,
            "approval_expired", input(notice, TestApprovals.sign(expired)),
            "approval_action", input(notice, TestApprovals.sign(otherAction)));

    for (Map.Entry<String, JsonNode> c : cases.entrySet()) {
      JsonNode task = a2a.send(c.getValue(), SKILL);
      assertThat(state(task)).as(c.getKey()).isEqualTo("TASK_STATE_REJECTED");
      assertThat(reason(task)).isEqualTo(c.getKey());
      assertThat(statusText(task)).isEqualTo("publish_notice rejected: " + c.getKey());
      assertThat(task.toString())
          .doesNotContain(c.getValue().path("approval").asString())
          .doesNotContain(notice.path("body").asString());
      assertThat(task.path("artifacts").isEmpty()).isTrue();
    }
  }

  @Test
  void rejectsAnActionThatIsNotTheNoticeActionAndItsLanguage() throws Exception {
    ObjectNode notice = notice();
    Map<String, Object> claims = claims(notice);
    ((Map<String, Object>) claims.get("act")).put("action_id", "act-r2n-notice-es");
    ObjectNode input =
        input(notice, TestApprovals.sign(claims)).put("action_id", "act-r2n-notice-es");

    JsonNode task = a2a.send(input, SKILL);

    assertThat(reason(task)).isEqualTo("notice_action_mismatch");
    assertThat(state(task)).isEqualTo("TASK_STATE_REJECTED");
  }

  @Test
  void rejectsTheFixtureNoticeBecauseItNamesR2NordButNotItsLineId() throws Exception {
    ObjectNode notice = notice().put("title", "R2 Nord: retards de fins a 20 minuts");

    JsonNode task = a2a.send(approved(notice), SKILL);

    assertThat(reason(task)).isEqualTo("notice_policy");
  }

  @Test
  void rejectsAnApprovedNoticeThatTheDraftPolicyWouldChange() throws Exception {
    ObjectNode notice = notice();
    notice.put("body", notice.path("body").asString() + " Més informació a evil.example/r2n.");

    JsonNode task = a2a.send(approved(notice), SKILL);

    assertThat(state(task)).isEqualTo("TASK_STATE_REJECTED");
    assertThat(reason(task)).isEqualTo("notice_policy");
  }

  @Test
  void rejectsANoticeWithoutTheExactArt50DisclosureOfItsLanguage() throws Exception {
    ObjectNode changed = notice();
    ((ObjectNode) changed.path("ai_disclosure")).put("text", "Avís redactat amb IA.");
    ObjectNode spanish = notice();
    ((ObjectNode) spanish.path("ai_disclosure"))
        .put("text", "Aviso redactado con IA y revisado por una persona antes de publicarlo.");

    for (ObjectNode notice : List.of(changed, spanish)) {
      JsonNode task = a2a.send(approved(notice), SKILL);

      assertThat(state(task))
          .as(notice.path("ai_disclosure").toString())
          .isEqualTo("TASK_STATE_REJECTED");
      assertThat(reason(task)).isEqualTo("notice_policy");
    }
  }

  @Test
  void failsInputThatBreaksTheContractOrIsNotOneDataPart() throws Exception {
    ObjectNode noApproval = approved(notice());
    noApproval.remove("approval");

    JsonNode invalid = a2a.send(noApproval, SKILL);
    JsonNode two = a2a.sendParts(List.of(approved(notice()), approved(notice())), SKILL);

    assertThat(state(invalid)).isEqualTo("TASK_STATE_FAILED");
    assertThat(reason(invalid)).isEqualTo("input_invalid");
    assertThat(statusText(invalid))
        .isEqualTo(
            "publish_notice failed: input_invalid (publish-notice-input.v1 rejected: / required)");
    assertThat(state(two)).isEqualTo("TASK_STATE_FAILED");
    assertThat(reason(two)).isEqualTo("input_not_one_data_part");
    assertThat(two.path("metadata").path("mesh.usage").path("model").asString()).isEqualTo("rules");
  }

  @Test
  void anUnknownSkillStillFails() throws Exception {
    JsonNode task = a2a.send(approved(notice()), "open_ticket");

    assertThat(state(task)).isEqualTo("TASK_STATE_FAILED");
    assertThat(statusText(task)).isEqualTo("mesh.skill must be draft_notice or publish_notice");
  }
}
