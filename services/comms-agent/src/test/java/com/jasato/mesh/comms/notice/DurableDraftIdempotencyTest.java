package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicInteger;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.DataPart;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.MessageSendParams;
import org.a2aproject.sdk.spec.Part;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.ai.chat.client.ChatClient;
import org.springframework.ai.chat.model.ChatModel;
import org.springframework.ai.chat.model.ChatResponse;
import org.springframework.ai.chat.prompt.Prompt;
import org.springframework.dao.DataRetrievalFailureException;
import org.springframework.transaction.CannotCreateTransactionException;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.json.JsonMapper;

/**
 * Verifies durable {@code messageId} idempotency across a simulated {@code comms-agent} restart: a
 * brand-new {@link DraftNoticeExecutor} (empty in-process cache) backed by the same {@link
 * NoticeStore} answers a repeated {@code messageId} without calling the {@link ChatModel} again.
 */
class DurableDraftIdempotencyTest {

  private static final Path FIXTURE =
      Path.of(
          "..",
          "..",
          "contracts",
          "fixtures",
          "draft-notice-input.v1",
          "valid",
          "r4-strike-es-web-no-budget.json");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Clock FIXED_CLOCK =
      Clock.fixed(Instant.parse("2026-11-21T12:00:00Z"), ZoneOffset.UTC);

  @Test
  void survivesSimulatedRestartWithoutCallingLlmAgain() throws Exception {
    AtomicInteger llmCalls = new AtomicInteger();
    FakeChatModel delegate = new FakeChatModel(FakeChatModel.Mode.OK);
    ChatModel countingModel =
        new ChatModel() {
          @Override
          public ChatResponse call(Prompt prompt) {
            llmCalls.incrementAndGet();
            return delegate.call(prompt);
          }
        };
    NoticeStore sharedStore = new InMemoryNoticeStore();
    Map<String, Object> inputMap =
        JSON.readValue(Files.readAllBytes(FIXTURE), new TypeReference<>() {});

    // First process: drafts once via ChatModel and persists under (messageId, inputSha256).
    DraftNoticeExecutor firstProcess = newExecutor(countingModel, sharedStore);
    AgentEmitter firstEmitter = mockEmitter();
    firstProcess.execute(requestContext("msg-durable-1", inputMap), firstEmitter);
    verify(firstEmitter).complete();
    int callsAfterFirst = llmCalls.get();
    assertThat(callsAfterFirst).isGreaterThan(0);

    // Simulated JVM restart: brand-new DraftNoticeExecutor (empty RepeatedMessages) on same store.
    DraftNoticeExecutor restartedProcess = newExecutor(countingModel, sharedStore);
    AgentEmitter secondEmitter = mockEmitter();
    restartedProcess.execute(requestContext("msg-durable-1", inputMap), secondEmitter);
    verify(secondEmitter).complete();
    assertThat(llmCalls.get()).isEqualTo(callsAfterFirst);
  }

  @Test
  void failsClosedWithFixedCodeWhenStoreIsUnavailable() throws Exception {
    NoticeStore brokenStore =
        new NoticeStore() {
          @Override
          public Published publish(Publication publication) {
            throw new UnsupportedOperationException();
          }

          @Override
          public Optional<Published> redelivered(String jti, String payloadSha256) {
            return Optional.empty();
          }

          @Override
          public List<FeedEntry> latest(int limit) {
            return List.of();
          }

          @Override
          public Optional<List<NoticeService.Drafted>> findDrafted(
              String messageId, String inputSha256) {
            throw new DataRetrievalFailureException("postgres connection refused");
          }
        };
    Map<String, Object> inputMap =
        JSON.readValue(Files.readAllBytes(FIXTURE), new TypeReference<>() {});
    DraftNoticeExecutor executor =
        newExecutor(new FakeChatModel(FakeChatModel.Mode.OK), brokenStore);
    AgentEmitter emitter = mockEmitter();
    executor.execute(requestContext("msg-broken-store", inputMap), emitter);

    ArgumentCaptor<Message> failed = ArgumentCaptor.forClass(Message.class);
    verify(emitter).fail(failed.capture());
    assertThat(failed.getValue().parts().getFirst().toString()).contains("draft_store_unavailable");
    assertThat(failed.getValue().parts().getFirst().toString())
        .doesNotContain("connection refused");
  }

  @Test
  void failsClosedOnTransactionExceptionDuringSaveAndCorruptJsonDuringFind() throws Exception {
    NoticeStore txFailStore =
        new NoticeStore() {
          @Override
          public Published publish(Publication publication) {
            throw new UnsupportedOperationException();
          }

          @Override
          public Optional<Published> redelivered(String jti, String payloadSha256) {
            return Optional.empty();
          }

          @Override
          public List<FeedEntry> latest(int limit) {
            return List.of();
          }

          @Override
          public List<NoticeService.Drafted> saveDrafted(
              String messageId,
              String inputSha256,
              List<NoticeService.Drafted> drafts,
              Instant createdAt) {
            throw new CannotCreateTransactionException("hikari pool exhausted secret-host");
          }
        };
    NoticeStore corruptJsonStore =
        new NoticeStore() {
          @Override
          public Published publish(Publication publication) {
            throw new UnsupportedOperationException();
          }

          @Override
          public Optional<Published> redelivered(String jti, String payloadSha256) {
            return Optional.empty();
          }

          @Override
          public List<FeedEntry> latest(int limit) {
            return List.of();
          }

          @Override
          public Optional<List<NoticeService.Drafted>> findDrafted(
              String messageId, String inputSha256) {
            JSON.readValue("{corrupt-json", new TypeReference<Map<String, Object>>() {});
            return Optional.empty();
          }
        };
    Map<String, Object> inputMap =
        JSON.readValue(Files.readAllBytes(FIXTURE), new TypeReference<>() {});

    for (NoticeStore badStore : List.of(txFailStore, corruptJsonStore)) {
      DraftNoticeExecutor executor =
          newExecutor(new FakeChatModel(FakeChatModel.Mode.OK), badStore);
      AgentEmitter emitter = mockEmitter();
      executor.execute(requestContext("msg-bad-store-" + badStore.hashCode(), inputMap), emitter);
      ArgumentCaptor<Message> failed = ArgumentCaptor.forClass(Message.class);
      verify(emitter).fail(failed.capture());
      String rendered = failed.getValue().parts().getFirst().toString();
      assertThat(rendered).contains("draft_store_unavailable");
      assertThat(rendered).doesNotContain("secret-host").doesNotContain("corrupt-json");
    }
  }

  private static DraftNoticeExecutor newExecutor(ChatModel model, NoticeStore store) {
    ContractValidator validator = new ContractValidator();
    NoticeProperties noticeProps =
        new NoticeProperties(
            Map.of("es", "Aviso generado con IA.", "ca", "Avís generat amb IA."),
            Duration.ofSeconds(20),
            2,
            1500,
            600,
            0.2,
            List.of(),
            Map.of());
    NoticeService service =
        new NoticeService(
            ChatClient.create(model),
            new AgentProperties("comms-agent", URI.create("http://comms:8080"), "0.1.0", "unused"),
            new LlmProperties("fake", null, null, "fake-llm", FakeChatModel.Mode.OK),
            noticeProps,
            validator,
            CommsTelemetry.noop());
    return new DraftNoticeExecutor(validator, service, Duration.ofSeconds(15), store, FIXED_CLOCK);
  }

  private static RequestContext requestContext(String messageId, Map<String, Object> payload) {
    Message msg =
        Message.builder()
            .messageId(messageId)
            .role(Message.Role.ROLE_USER)
            .parts(List.of(new DataPart(payload)))
            .metadata(Map.of(DraftNoticeExecutor.SKILL_KEY, DraftNoticeExecutor.SKILL))
            .build();
    return new RequestContext.Builder()
        .setParams(MessageSendParams.builder().message(msg).build())
        .setTaskId("task-" + messageId)
        .setContextId("ctx-" + messageId)
        .build();
  }

  private static AgentEmitter mockEmitter() {
    AgentEmitter emitter = mock(AgentEmitter.class);
    when(emitter.getTaskId()).thenReturn("task-1");
    when(emitter.getContextId()).thenReturn("ctx-1");
    when(emitter.newAgentMessage(any(), any()))
        .thenAnswer(inv -> {
          @SuppressWarnings("unchecked")
          List<Part<?>> parts = inv.getArgument(0);
          return Message.builder()
              .messageId("m-agent")
              .role(Message.Role.ROLE_AGENT)
              .parts(parts)
              .build();
        });
    return emitter;
  }
}
