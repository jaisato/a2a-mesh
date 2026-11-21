package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.a2a.ConformanceExecutor;
import com.jasato.mesh.comms.contracts.ContractValidator;
import java.time.Duration;
import java.util.Set;
import org.a2aproject.sdk.server.agentexecution.AgentExecutor;
import org.springframework.ai.chat.client.ChatClient;
import org.springframework.ai.chat.model.ChatModel;
import org.springframework.ai.openai.OpenAiChatModel;
import org.springframework.ai.openai.OpenAiChatOptions;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/** Wires the LLM (OpenAI-compatible endpoint or the fake) and the draft_notice skill. */
@Configuration(proxyBeanMethods = false)
public class NoticeConfig {

  /** Where test doubles may run; anything else (unset included) is treated as production. */
  static final Set<String> NON_PRODUCTION = Set.of("local", "test");

  @Bean
  ChatModel chatModel(
      LlmProperties llm, NoticeProperties notice, @Value("${mesh.env:production}") String env) {
    if ("fake".equals(llm.provider())) {
      requireNonProduction(env, "MESH_LLM_PROVIDER=fake");
      return new FakeChatModel(llm.fakeMode());
    }
    if (!"openai".equals(llm.provider())) {
      throw new IllegalArgumentException("mesh.llm.provider must be openai or fake");
    }
    if (isBlank(llm.baseUrl()) || isBlank(llm.apiKey()) || isBlank(llm.model())) {
      throw new IllegalArgumentException(
          "MESH_LLM_BASE_URL, MESH_LLM_API_KEY and MESH_LLM_MODEL are required for openai");
    }
    // No retries inside the client: the skill's own timeout and fallback decide.
    return OpenAiChatModel.builder()
        .options(
            OpenAiChatOptions.builder()
                .baseUrl(llm.baseUrl())
                .apiKey(llm.apiKey())
                .model(llm.model())
                .timeout(notice.llmTimeout())
                .maxRetries(0)
                .build())
        .build();
  }

  private static boolean isBlank(String value) {
    return value == null || value.isBlank();
  }

  @Bean
  ContractValidator contractValidator() {
    return new ContractValidator();
  }

  @Bean
  NoticeService noticeService(
      ChatModel chatModel,
      AgentProperties agent,
      LlmProperties llm,
      NoticeProperties notice,
      ContractValidator validator) {
    return new NoticeService(ChatClient.create(chatModel), agent, llm, notice, validator);
  }

  /**
   * Published notices: Postgres when {@code MESH_NOTICE_DATABASE_URL} is set, otherwise in memory,
   * which forgets them on restart and so runs only with {@code MESH_ENV=local} or {@code test}.
   */
  @Bean
  NoticeStore noticeStore(
      @Value("${mesh.notice-store.url:}") String url,
      @Value("${mesh.notice-store.user:}") String user,
      @Value("${mesh.notice-store.password:}") String password,
      @Value("${mesh.env:production}") String env) {
    if (isBlank(url)) {
      requireNonProduction(env, "An empty MESH_NOTICE_DATABASE_URL (in-memory notice store)");
      return new InMemoryNoticeStore();
    }
    return PostgresNoticeStore.connect(url, user, password);
  }

  /** The skill, behind the TCK scenarios only when {@code make conformance} asks for them. */
  @Bean
  AgentExecutor agentExecutor(
      ContractValidator validator,
      NoticeService notices,
      @Value("${mesh.a2a.conformance-scenarios:false}") boolean conformanceScenarios,
      @Value("${mesh.a2a.repeat-timeout:45s}") Duration repeatTimeout,
      @Value("${mesh.env:production}") String env) {
    AgentExecutor skill = new DraftNoticeExecutor(validator, notices, repeatTimeout);
    if (!conformanceScenarios) {
      return skill;
    }
    requireNonProduction(env, "MESH_A2A_CONFORMANCE_SCENARIOS=true");
    return new ConformanceExecutor(skill);
  }

  // Fail closed: a test double or the TCK scenarios never start outside MESH_ENV=local|test.
  static void requireNonProduction(String env, String setting) {
    if (!NON_PRODUCTION.contains(env)) {
      throw new IllegalStateException(
          setting + " is refused when MESH_ENV is " + env + " (allowed only in local or test)");
    }
  }
}
