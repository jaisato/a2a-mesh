package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.contracts.DraftNoticeInput;
import com.jasato.mesh.comms.contracts.NoticeDraft;
import com.jasato.mesh.comms.contracts.Usage;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.context.Context;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.ai.chat.client.ChatClient;
import org.springframework.ai.chat.model.ChatResponse;
import org.springframework.ai.chat.prompt.ChatOptions;
import org.springframework.ai.converter.BeanOutputConverter;
import tools.jackson.databind.PropertyNamingStrategies;
import tools.jackson.databind.json.JsonMapper;

/**
 * The draft_notice skill: one draft per requested language, from the LLM when it answers in time
 * with a draft that passes {@link DraftPolicy}, otherwise from the deterministic template. The art.
 * 50 disclosure and every identifier are set by code, never by the model.
 */
public class NoticeService {

  /** The usage model and {@code generated_by.model} of template drafts. */
  public static final String TEMPLATE_MODEL = "template";

  private static final Logger LOG = LoggerFactory.getLogger(NoticeService.class);

  private static final JsonMapper SNAKE =
      JsonMapper.builder().propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE).build();
  private static final BeanOutputConverter<DraftText> OUTPUT =
      new BeanOutputConverter<>(DraftText.class);

  private final ChatClient chat;
  private final String agent;
  private final String provider;
  private final String model;
  private final NoticeProperties properties;
  private final ContractValidator validator;
  private final CommsTelemetry telemetry;
  private final DraftPolicy policy;
  private final Map<String, LanguagePack> languages;
  private final ExecutorService calls = Executors.newVirtualThreadPerTaskExecutor();

  public NoticeService(
      ChatClient chat,
      AgentProperties agent,
      LlmProperties llm,
      NoticeProperties properties,
      ContractValidator validator) {
    this(chat, agent, llm, properties, validator, CommsTelemetry.noop());
  }

  public NoticeService(
      ChatClient chat,
      AgentProperties agent,
      LlmProperties llm,
      NoticeProperties properties,
      ContractValidator validator,
      CommsTelemetry telemetry) {
    this.chat = chat;
    this.agent = agent.name();
    this.provider = llm.provider();
    this.model = llm.model() == null || llm.model().isBlank() ? "fake-llm" : llm.model();
    this.properties = properties;
    this.validator = validator;
    this.telemetry = telemetry == null ? CommsTelemetry.noop() : telemetry;
    this.policy = new DraftPolicy(properties.urlAllowlist());
    this.languages = LanguagePack.load(properties.disclosure());
  }

  /** Requested languages this agent cannot draft, in request order. */
  public List<String> unsupported(DraftNoticeInput input) {
    return input.languages().stream().filter(language -> !languages.containsKey(language)).toList();
  }

  /**
   * Drafts every requested language. Budgeted tokens are spent in request order; a language that
   * finds the budget below the floor gets the template.
   */
  public List<Drafted> draft(DraftNoticeInput input) {
    long remaining = input.budget() == null ? Long.MAX_VALUE : input.budget().remainingTokens();
    List<Drafted> drafts = new ArrayList<>();
    for (String language : input.languages()) {
      Drafted drafted = draft(input, languages.get(language), remaining);
      remaining -= drafted.usage().inputTokens() + drafted.usage().outputTokens();
      drafts.add(drafted);
    }
    return drafts;
  }

  private Drafted draft(DraftNoticeInput input, LanguagePack pack, long remaining) {
    long inputTokens = 0;
    long outputTokens = 0;
    String reason = "invalid_output";
    for (int attempt = 0; attempt < properties.maxAttempts(); attempt++) {
      long left = remaining - inputTokens - outputTokens;
      if (left < properties.minRemainingTokens()) {
        reason = "budget";
        break;
      }
      int maxTokens = (int) Math.min(properties.maxOutputTokens(), left);
      Span chatSpan = telemetry.startChat(model, "draft_notice", provider);
      Callable<ChatResponse> task = () -> call(input, pack, maxTokens);
      Future<ChatResponse> call = calls.submit(Context.current().with(chatSpan).wrap(task));
      ChatResponse response;
      long attemptIn;
      long attemptOut;
      try {
        response = call.get(properties.llmTimeout().toMillis(), TimeUnit.MILLISECONDS);
        var metadata = response.getMetadata();
        var usage = metadata == null ? null : metadata.getUsage();
        attemptIn = usage == null ? 0 : Objects.requireNonNullElse(usage.getPromptTokens(), 0);
        attemptOut = usage == null ? 0 : Objects.requireNonNullElse(usage.getCompletionTokens(), 0);
        String responseModel = metadata == null ? null : metadata.getModel();
        if (responseModel == null || responseModel.isBlank()) {
          responseModel = model;
        }
        Usage attemptUsage = usage(model, attemptIn, attemptOut);
        telemetry.recordUsage(
            chatSpan,
            model,
            responseModel,
            "draft_notice",
            attemptIn,
            attemptOut,
            attemptUsage.costUsd().doubleValue());
      } catch (TimeoutException e) {
        call.cancel(true);
        CommsTelemetry.fail(chatSpan, "TimeoutException");
        reason = "timeout";
        break;
      } catch (ExecutionException e) {
        // The class only: messages of LLM client errors can quote the prompt or the completion.
        String errorType =
            e.getCause() == null ? "ExecutionException" : e.getCause().getClass().getSimpleName();
        String causeClass =
            e.getCause() == null ? e.getClass().getName() : e.getCause().getClass().getName();
        CommsTelemetry.fail(chatSpan, errorType);
        LOG.warn("LLM call failed with {}; drafting from the template", causeClass);
        reason = "llm_error";
        break;
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
        CommsTelemetry.fail(chatSpan, "InterruptedException");
        reason = "interrupted";
        break;
      } finally {
        chatSpan.end();
      }
      inputTokens += attemptIn;
      outputTokens += attemptOut;
      Optional<NoticeDraft> accepted = accept(input, pack, response);
      if (accepted.isPresent()) {
        return new Drafted(accepted.get(), "llm", null, usage(model, inputTokens, outputTokens));
      }
    }
    return template(input, pack, reason, inputTokens, outputTokens);
  }

  private ChatResponse call(DraftNoticeInput input, LanguagePack pack, int maxTokens) {
    return Objects.requireNonNull(
        chat.prompt()
            .system(pack.systemPrompt())
            .user(Prompts.user(input, OUTPUT.getFormat()))
            .options(
                ChatOptions.builder()
                    .model(model)
                    .temperature(properties.temperature())
                    .maxTokens(maxTokens))
            .call()
            .chatResponse(),
        "the LLM returned no response");
  }

  private Optional<NoticeDraft> accept(
      DraftNoticeInput input, LanguagePack pack, ChatResponse response) {
    DraftText cleaned;
    try {
      DraftText raw = OUTPUT.convert(response.getResult().getOutput().getText());
      cleaned =
          new DraftText(
              policy.clean(Objects.requireNonNullElse(raw.title(), "")),
              policy.clean(Objects.requireNonNullElse(raw.body(), "")));
    } catch (RuntimeException e) {
      return Optional.empty(); // not the requested JSON (or no answer at all)
    }
    if (policy.problem(cleaned, input.incident().lines()).isPresent()) {
      return Optional.empty();
    }
    return Optional.of(notice(input, pack, cleaned, model));
  }

  private Drafted template(
      DraftNoticeInput input,
      LanguagePack pack,
      String reason,
      long inputTokens,
      long outputTokens) {
    NoticeDraft draft = notice(input, pack, pack.templateDraft(input), TEMPLATE_MODEL);
    String usageModel = inputTokens + outputTokens == 0 ? TEMPLATE_MODEL : model;
    return new Drafted(draft, "template", reason, usage(usageModel, inputTokens, outputTokens));
  }

  /**
   * The draft with every identifier and the disclosure set by code, validated against {@code
   * notice-draft.v1}. {@link DraftPolicy} already bounds what the model controls, so a violation
   * here is a bug in this agent and fails the task instead of shipping an invalid draft.
   */
  private NoticeDraft notice(
      DraftNoticeInput input, LanguagePack pack, DraftText text, String generatedBy) {
    NoticeDraft draft =
        new NoticeDraft(
            noticeId(input.actionId(), pack.language()),
            input.incident().incidentId(),
            input.actionId(),
            pack.language(),
            text.title(),
            text.body(),
            input.incident().lines(),
            input.channels(),
            new NoticeDraft.AiDisclosure(true, pack.disclosure()),
            new NoticeDraft.GeneratedBy(agent, generatedBy));
    validator.validate("notice-draft.v1", SNAKE.valueToTree(draft));
    return draft;
  }

  /**
   * {@code ntc-<action>-<language>}, deterministic so a repeated request drafts the same notice; a
   * long action id is shortened and disambiguated with a hash to fit the 44-character id.
   */
  static String noticeId(String actionId, String language) {
    String action = actionId.substring("act-".length());
    if (action.length() + 1 + language.length() <= 40) {
      return "ntc-" + action + "-" + language;
    }
    return "ntc-"
        + action.substring(0, 28)
        + "-"
        + sha256(actionId).substring(0, 8)
        + "-"
        + language;
  }

  private Usage usage(String usageModel, long inputTokens, long outputTokens) {
    NoticeProperties.Price price =
        properties.prices().getOrDefault(usageModel, new NoticeProperties.Price(null, null));
    BigDecimal cost =
        perMillion(price.inputPerMillion(), inputTokens)
            .add(perMillion(price.outputPerMillion(), outputTokens))
            .setScale(6, RoundingMode.HALF_UP)
            .stripTrailingZeros();
    return new Usage(usageModel, inputTokens, outputTokens, cost);
  }

  private static BigDecimal perMillion(BigDecimal pricePerMillion, long tokens) {
    return pricePerMillion == null
        ? BigDecimal.ZERO
        : pricePerMillion.multiply(BigDecimal.valueOf(tokens)).movePointLeft(6);
  }

  private static String sha256(String text) {
    try {
      return HexFormat.of()
          .formatHex(
              MessageDigest.getInstance("SHA-256").digest(text.getBytes(StandardCharsets.UTF_8)));
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException("the JVM must provide SHA-256", e);
    }
  }

  /**
   * The task's {@code usage.v1}: tokens and cost of every language, under the LLM model when any
   * call was made, otherwise {@link #TEMPLATE_MODEL}.
   */
  public static Usage total(List<Drafted> drafts) {
    String model =
        drafts.stream()
            .map(drafted -> drafted.usage().model())
            .filter(name -> !TEMPLATE_MODEL.equals(name))
            .findFirst()
            .orElse(TEMPLATE_MODEL);
    return new Usage(
        model,
        drafts.stream().mapToLong(drafted -> drafted.usage().inputTokens()).sum(),
        drafts.stream().mapToLong(drafted -> drafted.usage().outputTokens()).sum(),
        drafts.stream()
            .map(drafted -> drafted.usage().costUsd())
            .reduce(BigDecimal.ZERO, BigDecimal::add));
  }

  /**
   * One draft and how it was made.
   *
   * @param path {@code llm} or {@code template}
   * @param fallbackReason why the template was used ({@code budget}, {@code timeout}, {@code
   *     llm_error}, {@code invalid_output}), or {@code null} on the LLM path
   * @param usage tokens spent for this language, failed attempts included
   */
  public record Drafted(NoticeDraft draft, String path, String fallbackReason, Usage usage) {}
}
