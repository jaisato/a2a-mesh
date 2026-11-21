package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.approval.ApprovalClaims;
import com.jasato.mesh.comms.approval.ApprovalException;
import com.jasato.mesh.comms.approval.ApprovalVerifier;
import com.jasato.mesh.comms.approval.Binding;
import com.jasato.mesh.comms.approval.Rejection;
import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.contracts.ContractViolationException;
import com.jasato.mesh.comms.contracts.NoticeDraft;
import com.jasato.mesh.comms.contracts.PublishNoticeInput;
import com.jasato.mesh.comms.contracts.Usage;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.context.Scope;
import java.math.BigDecimal;
import java.time.Clock;
import java.time.temporal.ChronoUnit;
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
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.PropertyNamingStrategies;
import tools.jackson.databind.json.JsonMapper;

/**
 * The publish_notice skill, this agent's side effect: no notice is published without a human
 * approval token bound to it. In order: the input is one {@code publish-notice-input.v1} data part,
 * strict-parsed; the token verifies against the pinned keys and names {@code publish_notice}, the
 * input's {@code action_id}, the notice's incident and the JCS SHA-256 of the notice as received;
 * the {@code action_id} is the notice's action followed by its language; {@link DraftPolicy} would
 * keep the notice exactly as it is and its art. 50 disclosure is exactly the one draft_notice puts
 * on its language; and the {@link NoticeStore} publishes it once per {@code notice_id}. A token
 * whose one failure is expiry gets, read-only, what its jti already published for exactly this
 * notice (a redelivery, ADR-0006), and {@code approval_expired} otherwise.
 *
 * <p>Every task carries {@code mesh.usage} (rules, zero tokens). An approval or policy failure is
 * {@code TASK_STATE_REJECTED} and a broken input or an unavailable store {@code TASK_STATE_FAILED},
 * with a fixed code in {@code mesh.reason} and in the status text; neither ever repeats the token
 * or the notice.
 */
final class PublishNoticeExecutor implements AgentExecutor {

  static final String SKILL = "publish_notice";
  static final String INPUT = "publish-notice-input.v1";
  static final String OUTPUT = "published-notice.v1";
  static final String REASON_KEY = "mesh.reason";

  private static final Logger LOG = LoggerFactory.getLogger(PublishNoticeExecutor.class);
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final JsonMapper SNAKE =
      JsonMapper.builder().propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE).build();
  private static final TypeReference<Map<String, Object>> OBJECT = new TypeReference<>() {};
  private static final Usage RULES = new Usage("rules", 0, 0, BigDecimal.ZERO);

  private final ContractValidator validator;
  private final ApprovalVerifier verifier;
  private final DraftPolicy policy;
  private final Map<String, String> disclosures;
  private final NoticeStore store;
  private final Clock clock;
  private final CommsTelemetry telemetry;

  PublishNoticeExecutor(
      ContractValidator validator,
      ApprovalVerifier verifier,
      DraftPolicy policy,
      Map<String, String> disclosures,
      NoticeStore store,
      Clock clock) {
    this(validator, verifier, policy, disclosures, store, clock, CommsTelemetry.noop());
  }

  PublishNoticeExecutor(
      ContractValidator validator,
      ApprovalVerifier verifier,
      DraftPolicy policy,
      Map<String, String> disclosures,
      NoticeStore store,
      Clock clock,
      CommsTelemetry telemetry) {
    this.validator = validator;
    this.verifier = verifier;
    this.policy = policy;
    this.disclosures = Map.copyOf(disclosures);
    this.store = store;
    this.clock = clock;
    this.telemetry = telemetry == null ? CommsTelemetry.noop() : telemetry;
  }

  /** How the skill ended: the published notice, or a reason code with a short human text. */
  private record Outcome(
      TaskState state, NoticeStore.Published published, String reason, String detail) {

    static Outcome failed(String reason, String detail) {
      return new Outcome(TaskState.TASK_STATE_FAILED, null, reason, detail);
    }

    static Outcome rejected(String reason) {
      return new Outcome(TaskState.TASK_STATE_REJECTED, null, reason, null);
    }

    static Outcome storeUnavailable() {
      return failed(
          "notice_store_unavailable", "the notice store did not answer; retrying is safe");
    }
  }

  @Override
  public void execute(RequestContext context, AgentEmitter emitter) {
    Span span = telemetry.startSideEffect(SKILL);
    Outcome outcome;
    try (Scope ignored = span.makeCurrent()) {
      outcome = publish(context.getMessage());
      boolean failed = outcome.state() != TaskState.TASK_STATE_COMPLETED;
      String result = failed ? outcome.reason() : "published";
      telemetry.recordSideEffect(span, SKILL, result, failed);
    } catch (RuntimeException e) {
      telemetry.recordSideEffect(span, SKILL, e.getClass().getSimpleName(), true);
      throw e;
    } finally {
      span.end();
    }
    Map<String, Object> metadata = new LinkedHashMap<>();
    metadata.put(DraftNoticeExecutor.USAGE_KEY, SNAKE.convertValue(RULES, OBJECT));
    if (outcome.reason() != null) {
      metadata.put(REASON_KEY, outcome.reason());
      LOG.info(
          "publish_notice task {} not completed: {} {}",
          emitter.getTaskId(),
          outcome.state(),
          outcome.reason());
    }
    // Task metadata only changes through status updates; WORKING carries it before the final state.
    emitter.emitEvent(
        TaskStatusUpdateEvent.builder()
            .taskId(emitter.getTaskId())
            .contextId(emitter.getContextId())
            .status(new TaskStatus(TaskState.TASK_STATE_WORKING, null, null))
            .metadata(metadata)
            .build());
    switch (outcome.state()) {
      case TASK_STATE_COMPLETED -> {
        emitter.addArtifact(
            List.of(new DataPart(SNAKE.convertValue(outcome.published(), OBJECT))),
            outcome.published().noticeId(),
            "published-notice",
            Map.of("mesh.contract", OUTPUT));
        emitter.complete();
      }
      case TASK_STATE_REJECTED -> emitter.reject(text(emitter, outcome));
      default -> emitter.fail(text(emitter, outcome));
    }
  }

  private Outcome publish(Message message) {
    List<Part<?>> parts = message == null ? List.of() : message.parts();
    if (parts.size() != 1 || !(parts.getFirst() instanceof DataPart data)) {
      return Outcome.failed(
          "input_not_one_data_part", "send exactly one data part with a " + INPUT + " payload");
    }
    JsonNode input;
    try {
      input =
          validator.validate(
              INPUT, JSON.writeValueAsBytes(DraftNoticeExecutor.exactNumbers(data.data())));
    } catch (ContractViolationException e) {
      return Outcome.failed("input_invalid", describe(e));
    }
    PublishNoticeInput in = SNAKE.treeToValue(input, PublishNoticeInput.class);
    NoticeDraft notice = in.notice();
    // The notice as received: the SDK hands over the decoded data part, which the strict parser
    // has just read back exactly (notice-draft.v1 has no number a double could round).
    String payload = CanonicalJson.sha256Hex(input.get("notice"));
    ApprovalClaims claims;
    try {
      claims =
          verifier.verify(
              in.approval(), new Binding(SKILL, in.actionId(), notice.incidentId(), payload));
    } catch (ApprovalException e) {
      return e.claims()
          .map(expired -> redelivered(expired.jti(), payload))
          .orElseGet(() -> Outcome.rejected(e.rejection().code()));
    }
    if (!in.actionId().equals(notice.actionId() + "-" + notice.language())) {
      return Outcome.rejected("notice_action_mismatch");
    }
    if (!policy.publishable(notice, disclosures.get(notice.language()))) {
      return Outcome.rejected("notice_policy");
    }
    NoticeStore.Published published;
    try {
      published =
          store.publish(
              new NoticeStore.Publication(
                  notice,
                  in.actionId(),
                  claims.jti(),
                  payload,
                  clock.instant().truncatedTo(ChronoUnit.MILLIS)));
    } catch (NoticeStore.Rejected e) {
      return Outcome.rejected(e.reason());
    } catch (RuntimeException e) {
      LOG.error("notice store failed", e);
      return Outcome.storeUnavailable();
    }
    return completed(published);
  }

  /**
   * An approval that expired after it was used: the first result when its jti published exactly
   * this payload, read-only (nothing new is published or bound), otherwise {@code
   * approval_expired}.
   */
  private Outcome redelivered(String jti, String payload) {
    Optional<NoticeStore.Published> published;
    try {
      published = store.redelivered(jti, payload);
    } catch (RuntimeException e) {
      LOG.error("notice store failed", e);
      return Outcome.storeUnavailable();
    }
    return published
        .map(this::completed)
        .orElseGet(() -> Outcome.rejected(Rejection.EXPIRED.code()));
  }

  private Outcome completed(NoticeStore.Published published) {
    try {
      validator.validate(OUTPUT, SNAKE.valueToTree(published));
    } catch (ContractViolationException e) {
      return Outcome.failed(
          "output_off_contract", "the agent produced an output that breaks " + OUTPUT);
    }
    return new Outcome(TaskState.TASK_STATE_COMPLETED, published, null, null);
  }

  /** At most five broken rules as pointer and keyword, pointers cut to 64 characters, as ops. */
  private static String describe(ContractViolationException e) {
    return e.contract()
        + " rejected: "
        + e.violations().stream()
            .limit(5)
            .map(v -> {
              String pointer = v.pointer().isEmpty() ? "/" : v.pointer();
              return pointer.substring(0, Math.min(64, pointer.length())) + " " + v.keyword();
            })
            .collect(Collectors.joining("; "));
  }

  private static Message text(AgentEmitter emitter, Outcome outcome) {
    String state = outcome.state() == TaskState.TASK_STATE_REJECTED ? "rejected" : "failed";
    String text = SKILL + " " + state + ": " + outcome.reason();
    if (outcome.detail() != null) {
      text += " (" + outcome.detail() + ")";
    }
    return emitter.newAgentMessage(List.of(new TextPart(text, null)), null);
  }
}
