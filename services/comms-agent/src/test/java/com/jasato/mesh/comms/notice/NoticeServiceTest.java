package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.contracts.DraftNoticeInput;
import java.math.BigDecimal;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.ai.chat.client.ChatClient;
import org.springframework.ai.chat.messages.AssistantMessage;
import org.springframework.ai.chat.metadata.ChatResponseMetadata;
import org.springframework.ai.chat.metadata.DefaultUsage;
import org.springframework.ai.chat.model.ChatModel;
import org.springframework.ai.chat.model.ChatResponse;
import org.springframework.ai.chat.model.Generation;
import org.springframework.ai.chat.prompt.Prompt;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;

class NoticeServiceTest {

  static final Path FIXTURES =
      Path.of("..", "..", "contracts", "fixtures", "draft-notice-input.v1");
  static final Map<String, String> DISCLOSURES =
      Map.of("ca", "Avís redactat amb IA.", "es", "Aviso redactado con IA.", "en", "AI-drafted.");
  private static final String VALID =
      "{\"title\":\"R4: huelga\",\"body\":\"La R4 circula con servicios mínimos.\"}";

  private final ContractValidator validator = new ContractValidator();
  private final List<Prompt> prompts = new ArrayList<>();

  @Test
  void usesAValidLlmDraftAndPricesItsTokens() throws Exception {
    var service = service(script(answer(VALID, 1000, 500)), properties(100, 2, prices()));

    var drafted = service.draft(input("r4-strike-es-web-no-budget.json"));

    assertThat(drafted)
        .singleElement()
        .satisfies(d -> {
          assertThat(d.path()).isEqualTo("llm");
          assertThat(d.fallbackReason()).isNull();
          assertThat(d.draft().title()).isEqualTo("R4: huelga");
          assertThat(d.draft().generatedBy().model()).isEqualTo("m1");
          assertThat(d.draft().aiDisclosure().text()).isEqualTo("Aviso redactado con IA.");
          assertThat(d.usage().inputTokens()).isEqualTo(1000);
          assertThat(d.usage().outputTokens()).isEqualTo(500);
          // 1000 * 0.30 / 1e6 + 500 * 2.50 / 1e6
          assertThat(d.usage().costUsd()).isEqualByComparingTo(new BigDecimal("0.00155"));
        });
    var prompt = prompts.getFirst();
    assertThat(prompt.getOptions().getModel()).isEqualTo("m1");
    assertThat(prompt.getOptions().getTemperature()).isEqualTo(0.2);
    assertThat(prompt.getOptions().getMaxTokens()).isEqualTo(600);
    assertThat(prompt.getSystemMessage().getText()).contains("castellano");
    assertThat(prompt.getUserMessage().getText()).contains("Lines: R4", Prompts.OPEN);
  }

  @Test
  void retriesInvalidOutputOnceThenUsesTheTemplateAndStillReportsTheTokens() throws Exception {
    var service =
        service(
            script(answer("no json", 10, 5), answer("{\"title\":", 20, 5)),
            properties(100, 2, Map.of()));

    var drafted = service.draft(input("r4-strike-es-web-no-budget.json")).getFirst();

    assertThat(drafted.path()).isEqualTo("template");
    assertThat(drafted.fallbackReason()).isEqualTo("invalid_output");
    assertThat(drafted.draft().generatedBy().model()).isEqualTo(NoticeService.TEMPLATE_MODEL);
    assertThat(drafted.draft().title()).isEqualTo("Incidencia en R4");
    assertThat(drafted.usage().model()).isEqualTo("m1");
    assertThat(drafted.usage().inputTokens()).isEqualTo(30);
    assertThat(drafted.usage().costUsd()).isEqualByComparingTo(BigDecimal.ZERO);
    assertThat(prompts).hasSize(2);
  }

  @Test
  void aSecondAttemptCanSucceed() throws Exception {
    String missesTheLine = "{\"title\":\"Retrasos\",\"body\":\"Hay retrasos.\"}";
    var service =
        service(
            script(answer(missesTheLine, 10, 5), answer(VALID, 10, 5)),
            properties(100, 2, Map.of()));

    var drafted = service.draft(input("r4-strike-es-web-no-budget.json")).getFirst();

    assertThat(drafted.path()).isEqualTo("llm");
    assertThat(drafted.usage().inputTokens()).isEqualTo(20);
  }

  @Test
  void cleansUrlsBeforeAccepting() throws Exception {
    String withLinks =
        "{\"title\":\"R4: huelga\",\"body\":\"R4 con retrasos. [Mapa](https://x.example)"
            + " ![i](https://x.example/i.png) https://x.example/info\"}";
    var service = service(script(answer(withLinks, 10, 5)), properties(100, 2, Map.of()));

    var drafted = service.draft(input("r4-strike-es-web-no-budget.json")).getFirst();

    assertThat(drafted.path()).isEqualTo("llm");
    assertThat(drafted.draft().body()).isEqualTo("R4 con retrasos. Mapa").doesNotContain("http");
  }

  @Test
  void fallsBackOnTimeout() throws Exception {
    var notice =
        new NoticeProperties(DISCLOSURES, Duration.ofMillis(100), 2, 100, 600, 0.2, null, null);
    var service = service(new FakeChatModel(FakeChatModel.Mode.SLOW), notice);

    var drafted = service.draft(input("r4-strike-es-web-no-budget.json")).getFirst();

    assertThat(drafted.fallbackReason()).isEqualTo("timeout");
    assertThat(drafted.usage().model()).isEqualTo(NoticeService.TEMPLATE_MODEL);
    assertThat(drafted.usage().inputTokens()).isZero();
  }

  @Test
  @ExtendWith(OutputCaptureExtension.class)
  void fallsBackWhenTheLlmFailsAndLogsOnlyTheErrorClass(CapturedOutput output) throws Exception {
    ChatModel failing =
        prompt -> {
          throw new IllegalStateException("503 from the gateway");
        };

    var drafted =
        service(failing, properties(100, 2, Map.of()))
            .draft(input("r4-strike-es-web-no-budget.json"))
            .getFirst();

    assertThat(drafted.fallbackReason()).isEqualTo("llm_error");
    assertThat(output).contains("LLM call failed with java.lang.IllegalStateException");
    assertThat(output).doesNotContain("503 from the gateway");
  }

  @Test
  void spendsTheBudgetInRequestOrderAndBoundsMaxTokensByIt() throws Exception {
    var service =
        service(
            script(
                answer("{\"title\":\"R2N: retards\",\"body\":\"La R2N va amb retard.\"}", 50, 30)),
            properties(100, 2, Map.of()));
    DraftNoticeInput input = withBudget(input("r2n-ca-es-all-channels.json"), 150);

    var drafted = service.draft(input);

    assertThat(drafted).extracting(NoticeService.Drafted::path).containsExactly("llm", "template");
    assertThat(drafted.get(1).fallbackReason()).isEqualTo("budget");
    assertThat(prompts)
        .singleElement()
        .satisfies(p -> assertThat(p.getOptions().getMaxTokens()).isEqualTo(150));
  }

  @Test
  void neverCallsTheLlmBelowTheFloor() throws Exception {
    var service = service(script(), properties(100, 2, Map.of()));

    var drafted = service.draft(input("prompt-injection-three-languages.json"));

    assertThat(drafted)
        .hasSize(3)
        .allSatisfy(d -> assertThat(d.fallbackReason()).isEqualTo("budget"));
    assertThat(drafted).extracting(d -> d.draft().language()).containsExactly("ca", "es", "en");
    assertThat(drafted.getFirst().draft().title()).isEqualTo("Incidència a R11");
    assertThat(drafted.getFirst().draft().body()).contains("servei amb afectacions", "10 minuts");
    assertThat(prompts).isEmpty();
  }

  @Test
  void reportsLanguagesWithoutADisclosureAsUnsupported() throws Exception {
    var notice =
        new NoticeProperties(
            Map.of("ca", "IA.", "fr", "IA."),
            Duration.ofSeconds(1),
            2,
            100,
            600,
            0.2,
            List.of(),
            Map.of());
    var service = service(script(), notice);

    assertThat(service.unsupported(input("prompt-injection-three-languages.json")))
        .containsExactly("es", "en");
  }

  @Test
  void noticeIdsAreDeterministicAndFitTheContract() {
    assertThat(NoticeService.noticeId("act-r2n-notice", "ca")).isEqualTo("ntc-r2n-notice-ca");
    String longAction = "act-" + "a".repeat(40);
    String id = NoticeService.noticeId(longAction, "en");
    assertThat(id).hasSize(44).matches("^ntc-[a-z0-9-]{1,40}$").endsWith("-en");
    assertThat(NoticeService.noticeId("act-" + "a".repeat(39) + "b", "en")).isNotEqualTo(id);
    assertThat(NoticeService.noticeId("act-" + "a".repeat(37), "en")).hasSize(44);
  }

  private NoticeService service(ChatModel model, NoticeProperties notice) {
    return new NoticeService(
        ChatClient.create(model),
        new AgentProperties("comms-agent", URI.create("http://localhost"), "0.1.0", "unused"),
        new LlmProperties("fake", null, null, "m1", FakeChatModel.Mode.OK),
        notice,
        validator);
  }

  private static NoticeProperties properties(
      long floor, int attempts, Map<String, NoticeProperties.Price> prices) {
    return new NoticeProperties(
        DISCLOSURES, Duration.ofSeconds(5), attempts, floor, 600, 0.2, List.of(), prices);
  }

  private static Map<String, NoticeProperties.Price> prices() {
    return Map.of("m1", new NoticeProperties.Price(new BigDecimal("0.30"), new BigDecimal("2.50")));
  }

  private DraftNoticeInput input(String fixture) throws Exception {
    return validator.read(
        "draft-notice-input.v1",
        Files.readAllBytes(FIXTURES.resolve("valid").resolve(fixture)),
        DraftNoticeInput.class);
  }

  private static DraftNoticeInput withBudget(DraftNoticeInput input, long tokens) {
    return new DraftNoticeInput(
        input.actionId(),
        input.incident(),
        input.diagnosis(),
        input.languages(),
        input.channels(),
        new com.jasato.mesh.comms.contracts.Budget(tokens));
  }

  @SafeVarargs
  private ChatModel script(Function<Prompt, ChatResponse>... answers) {
    Deque<Function<Prompt, ChatResponse>> queue = new ArrayDeque<>(List.of(answers));
    return prompt -> {
      prompts.add(prompt);
      return queue.size() > 1 ? queue.removeFirst().apply(prompt) : queue.getFirst().apply(prompt);
    };
  }

  private static Function<Prompt, ChatResponse> answer(String text, int in, int out) {
    return prompt ->
        new ChatResponse(
            List.of(new Generation(new AssistantMessage(text))),
            ChatResponseMetadata.builder().usage(new DefaultUsage(in, out)).build());
  }
}
