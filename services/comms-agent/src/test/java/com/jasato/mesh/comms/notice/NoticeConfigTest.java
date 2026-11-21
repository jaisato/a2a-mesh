package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.assertThatIllegalStateException;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.security.BearerAuthProperties;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import java.net.URI;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.ai.openai.OpenAiChatModel;

class NoticeConfigTest {

  private static final Duration WAIT = Duration.ofSeconds(45);
  private static final AgentProperties AGENT =
      new AgentProperties("comms-agent", URI.create("http://localhost"), "0.1.0", "unused");

  private static final NoticeProperties NOTICE =
      new NoticeProperties(
          Map.of("es", "IA."), Duration.ofSeconds(20), 2, 1500, 600, 0.2, List.of(), Map.of());
  private final NoticeConfig config = new NoticeConfig();

  @Test
  void wiresTheFakeOrAnOpenAiCompatibleEndpoint() {
    assertThat(config.chatModel(llm("fake", null, null, "fake"), NOTICE, "local"))
        .isInstanceOf(FakeChatModel.class);
    var openAi =
        config.chatModel(
            llm("openai", "https://inferagate.test.invalid/v1", "sk-test", "gemini-2.5-flash"),
            NOTICE,
            "production");
    assertThat(openAi).isInstanceOf(OpenAiChatModel.class);
    assertThat(openAi.getOptions().getModel()).isEqualTo("gemini-2.5-flash");
  }

  @Test
  void refusesAnUnknownProviderOrAnIncompleteEndpoint() {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> config.chatModel(llm("ollama", "u", "k", "m"), NOTICE, "test"));
    assertThatIllegalArgumentException()
        .isThrownBy(() -> config.chatModel(llm("openai", null, "k", "m"), NOTICE, "test"))
        .withMessageContaining("MESH_LLM_BASE_URL");
    assertThatIllegalArgumentException()
        .isThrownBy(() -> config.chatModel(llm("openai", "u", " ", "m"), NOTICE, "test"));
    assertThatIllegalArgumentException()
        .isThrownBy(() -> config.chatModel(llm("openai", "u", "k", ""), NOTICE, "test"));
  }

  @Test
  void pinsTheApproverJwksAndRefusesATestOnlyOneInProduction() {
    String testJwks = "src/test/resources/approval/approver-test.jwks.json";
    var agent =
        new com.jasato.mesh.comms.AgentProperties(
            "comms-agent", java.net.URI.create("http://localhost"), "0.1.0", "unused");
    var validator = new com.jasato.mesh.comms.contracts.ContractValidator();

    assertThat(config.approvalVerifier(testJwks, agent, validator, config.clock(), "test"))
        .isNotNull();
    assertThatIllegalStateException()
        .isThrownBy(
            () -> config.approvalVerifier(testJwks, agent, validator, config.clock(), "production"))
        .withMessageContaining("test-only");
    assertThatIllegalStateException()
        .isThrownBy(() -> config.approvalVerifier("", agent, validator, config.clock(), "test"))
        .withMessageContaining("MESH_APPROVAL_JWKS_FILE is required");
  }

  @Test
  void keepsNoticesInMemoryOnlyInLocalOrTestAndElseNeedsPostgres() {
    assertThat(config.noticeStore("", "", "", "test")).isInstanceOf(InMemoryNoticeStore.class);
    assertThat(config.noticeStore(" ", null, null, "local"))
        .isInstanceOf(InMemoryNoticeStore.class);
    for (String env : new String[] {"production", "staging", ""}) {
      assertThatIllegalStateException()
          .isThrownBy(() -> config.noticeStore("", "", "", env))
          .withMessageContaining("MESH_NOTICE_DATABASE_URL");
    }
    assertThatIllegalArgumentException()
        .isThrownBy(() -> config.noticeStore("jdbc:h2:mem:x", "u", "p", "production"))
        .withMessage("MESH_NOTICE_DATABASE_URL must be a jdbc:postgresql:// URL");
  }

  @Test
  void refusesTheFakeAndTheTckScenariosOutsideLocalOrTest() {
    BearerAuthProperties authDisabled = new BearerAuthProperties(true, "", "", "", "", null, null);
    BearerAuthProperties authEnabled =
        new BearerAuthProperties(
            false,
            "https://auth.example/realms/mesh",
            "https://auth.example/certs",
            "",
            "",
            null,
            null);
    for (String env : new String[] {"production", "staging", ""}) {
      assertThatIllegalStateException()
          .isThrownBy(() -> config.chatModel(llm("fake", null, null, "fake"), NOTICE, env))
          .withMessageContaining("MESH_LLM_PROVIDER=fake");
      assertThatIllegalStateException()
          .isThrownBy(() ->
              config.agentExecutor(
                  AGENT,
                  null,
                  null,
                  NOTICE,
                  null,
                  null,
                  null,
                  CommsTelemetry.noop(),
                  authDisabled,
                  true,
                  WAIT,
                  env))
          .withMessageContaining("MESH_A2A_CONFORMANCE_SCENARIOS=true");
    }
    assertThat(
            config.agentExecutor(
                AGENT,
                null,
                null,
                NOTICE,
                null,
                null,
                null,
                CommsTelemetry.noop(),
                authEnabled,
                false,
                WAIT,
                "production"))
        .isInstanceOf(SkillRouter.class);
    assertThat(
            config.agentExecutor(
                AGENT,
                null,
                null,
                NOTICE,
                null,
                null,
                null,
                CommsTelemetry.noop(),
                authDisabled,
                true,
                WAIT,
                "local"))
        .isInstanceOf(com.jasato.mesh.comms.a2a.ConformanceExecutor.class);
  }

  @Test
  void disclosuresMustFitTheContract() {
    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            new NoticeProperties(Map.of("es", " "), Duration.ofSeconds(1), 2, 1, 1, 0, null, null))
        .withMessageContaining("mesh.notice.disclosure.es");
    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            new NoticeProperties(
                Map.of("es", "x".repeat(201)), Duration.ofSeconds(1), 2, 1, 1, 0, null, null));
    var defaults =
        new NoticeProperties(Map.of("es", "IA."), Duration.ofSeconds(1), 2, 1, 1, 0, null, null);
    assertThat(defaults.urlAllowlist()).isEmpty();
    assertThat(defaults.prices()).isEmpty();
  }

  private static LlmProperties llm(String provider, String baseUrl, String apiKey, String model) {
    return new LlmProperties(provider, baseUrl, apiKey, model, FakeChatModel.Mode.OK);
  }
}
