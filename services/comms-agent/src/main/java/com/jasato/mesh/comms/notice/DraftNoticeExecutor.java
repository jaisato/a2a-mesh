package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.contracts.ContractViolationException;
import com.jasato.mesh.comms.contracts.DraftNoticeInput;
import com.jasato.mesh.comms.contracts.Usage;
import java.time.Clock;
import java.time.Duration;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.stream.Collectors;
import org.a2aproject.sdk.server.agentexecution.AgentExecutor;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.DataPart;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.Part;
import org.a2aproject.sdk.spec.TaskState;
import org.a2aproject.sdk.spec.TaskStatus;
import org.a2aproject.sdk.spec.TaskStatusUpdateEvent;
import org.a2aproject.sdk.spec.TextPart;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DataAccessException;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.PropertyNamingStrategies;
import tools.jackson.databind.json.JsonMapper;

/**
 * A2A glue of the draft_notice skill ({@link SkillRouter} picks it). Input that breaks {@code
 * draft-notice-input.v1} fails the task (the JSON-RPC request itself was valid, so it is not an
 * invalid-params error). A completed task carries one {@code notice-draft.v1} artifact per
 * language; every task carries the {@code usage.v1} total in its metadata under {@code mesh.usage}.
 * A repeated {@code messageId} with the same input (a retried delegation) gets the drafts of its
 * first delivery, with their usage, without drafting again ({@link RepeatedMessages}).
 */
public class DraftNoticeExecutor implements AgentExecutor {

  static final String INPUT = "draft-notice-input.v1";
  static final String SKILL = "draft_notice";
  static final String SKILL_KEY = "mesh.skill";
  static final String USAGE_KEY = "mesh.usage";

  private static final Logger LOG = LoggerFactory.getLogger(DraftNoticeExecutor.class);
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final JsonMapper SNAKE =
      JsonMapper.builder().propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE).build();
  private static final TypeReference<Map<String, Object>> OBJECT = new TypeReference<>() {};

  private final ContractValidator validator;
  private final NoticeService notices;
  private final RepeatedMessages<DraftNoticeInput, List<NoticeService.Drafted>> repeats;
  private final NoticeStore store;
  private final Clock clock;

  /**
   * @param repeatTimeout how long a repeated message waits for its first delivery's drafts
   */
  public DraftNoticeExecutor(
      ContractValidator validator, NoticeService notices, Duration repeatTimeout) {
    this(validator, notices, repeatTimeout, null, Clock.systemUTC());
  }

  /**
   * @param repeatTimeout how long a repeated message waits for its first delivery's drafts
   * @param store durable store persisting drafted outputs per {@code (messageId, inputSha256)}
   *     across process restarts, or {@code null} for in-process deduplication only
   */
  public DraftNoticeExecutor(
      ContractValidator validator,
      NoticeService notices,
      Duration repeatTimeout,
      NoticeStore store,
      Clock clock) {
    this.validator = validator;
    this.notices = notices;
    this.repeats = new RepeatedMessages<>(RepeatedMessages.CAPACITY, repeatTimeout);
    this.store = store;
    this.clock = clock == null ? Clock.systemUTC() : clock;
  }

  private record ValidatedInput(DraftNoticeInput input, String sha256) {}

  @Override
  public void execute(RequestContext context, AgentEmitter emitter) {
    Message message = context.getMessage();
    ValidatedInput validated;
    try {
      validated = read(message);
    } catch (InvalidInputException e) {
      fail(emitter, e.getMessage());
      return;
    }
    DraftNoticeInput input = validated.input();
    List<String> unsupported = notices.unsupported(input);
    if (!unsupported.isEmpty()) {
      fail(emitter, "unsupported language(s): " + String.join(", ", unsupported));
      return;
    }
    String messageId = message == null ? null : message.messageId();
    // A delegation retried with the same messageId gets the same drafts, paid once — even across
    // a comms-agent restart when backed by PostgresNoticeStore.
    List<NoticeService.Drafted> drafts;
    try {
      drafts =
          repeats.answer(
              messageId, input, () -> draftDurably(messageId, validated.sha256(), input));
    } catch (RepeatedMessages.StillRunningException e) {
      fail(emitter, e.getMessage());
      return;
    } catch (DraftStoreUnavailableException e) {
      LOG.warn("draft_notice store unavailable: {}", e.getCause().getClass().getSimpleName());
      fail(emitter, "draft_store_unavailable");
      return;
    }
    for (NoticeService.Drafted drafted : drafts) {
      Map<String, Object> metadata = new LinkedHashMap<>();
      metadata.put("mesh.contract", "notice-draft.v1");
      metadata.put("mesh.path", drafted.path());
      if (drafted.fallbackReason() != null) {
        metadata.put("mesh.fallback_reason", drafted.fallbackReason());
      }
      metadata.put(USAGE_KEY, SNAKE.convertValue(drafted.usage(), OBJECT));
      emitter.addArtifact(
          List.of(new DataPart(SNAKE.convertValue(drafted.draft(), OBJECT))),
          drafted.draft().noticeId(),
          "notice-draft-" + drafted.draft().language(),
          metadata);
    }
    reportUsage(emitter, NoticeService.total(drafts));
    emitter.complete();
  }

  static void fail(AgentEmitter emitter, String reason) {
    reportUsage(emitter, NoticeService.total(List.of()));
    emitter.fail(emitter.newAgentMessage(List.of(new TextPart(reason, null)), null));
  }

  // Task metadata only changes through status updates; WORKING carries it before the final state.
  private static void reportUsage(AgentEmitter emitter, Usage usage) {
    emitter.emitEvent(
        TaskStatusUpdateEvent.builder()
            .taskId(emitter.getTaskId())
            .contextId(emitter.getContextId())
            .status(new TaskStatus(TaskState.TASK_STATE_WORKING, null, null))
            .metadata(Map.of(USAGE_KEY, SNAKE.convertValue(usage, OBJECT)))
            .build());
  }

  private List<NoticeService.Drafted> draftDurably(
      String messageId, String inputSha256, DraftNoticeInput input) {
    boolean persistable = store != null && messageId != null && !messageId.isEmpty();
    if (persistable) {
      try {
        Optional<List<NoticeService.Drafted>> stored = store.findDrafted(messageId, inputSha256);
        if (stored.isPresent()) {
          return stored.get();
        }
      } catch (DataAccessException e) {
        throw new DraftStoreUnavailableException(e);
      }
    }
    List<NoticeService.Drafted> fresh = notices.draft(input);
    if (!persistable) {
      return fresh;
    }
    try {
      return store.saveDrafted(messageId, inputSha256, fresh, clock.instant());
    } catch (DataAccessException e) {
      throw new DraftStoreUnavailableException(e);
    }
  }

  private ValidatedInput read(Message message) {
    List<Part<?>> parts = message == null ? List.of() : message.parts();
    if (parts.size() != 1 || !(parts.getFirst() instanceof DataPart data)) {
      throw new InvalidInputException(
          "draft_notice expects exactly one data part with a " + INPUT + " payload");
    }
    byte[] rawBytes = JSON.writeValueAsBytes(exactNumbers(data.data()));
    DraftNoticeInput input;
    try {
      input = validator.read(INPUT, rawBytes, DraftNoticeInput.class);
    } catch (ContractViolationException e) {
      throw new InvalidInputException(
          "input breaks "
              + INPUT
              + ": "
              + e.violations().stream()
                  .map(v -> (v.pointer().isEmpty() ? "/" : v.pointer()) + " " + v.keyword())
                  .collect(Collectors.joining(", ")));
    }
    if (!input.incident().incidentId().equals(input.diagnosis().incidentId())) {
      throw new InvalidInputException("the diagnosis belongs to another incident");
    }
    return new ValidatedInput(input, CanonicalJson.sha256Hex(CanonicalJson.parse(rawBytes)));
  }

  /**
   * A2A carries data parts as protobuf Struct values, where every number is a double: integral
   * values within the exact range go back to integers so {@code "integer"} schemas see them as the
   * client wrote them.
   */
  static Object exactNumbers(Object value) {
    if (value instanceof Map<?, ?> map) {
      Map<Object, Object> copy = new LinkedHashMap<>();
      map.forEach((key, item) -> copy.put(key, exactNumbers(item)));
      return copy;
    }
    if (value instanceof List<?> list) {
      List<Object> copy = new ArrayList<>();
      list.forEach(item -> copy.add(exactNumbers(item)));
      return copy;
    }
    if (value instanceof Double number
        && number == Math.rint(number)
        && Math.abs(number) <= CanonicalJson.MAX_SAFE_INTEGER) {
      return number.longValue();
    }
    return value;
  }

  private static final class InvalidInputException extends RuntimeException {
    InvalidInputException(String message) {
      super(message);
    }
  }

  private static final class DraftStoreUnavailableException extends RuntimeException {
    DraftStoreUnavailableException(Throwable cause) {
      super("draft_store_unavailable", cause);
    }
  }
}
