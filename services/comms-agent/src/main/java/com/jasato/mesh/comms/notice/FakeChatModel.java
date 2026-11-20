package com.jasato.mesh.comms.notice;

import java.time.Duration;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.springframework.ai.chat.messages.AssistantMessage;
import org.springframework.ai.chat.metadata.ChatResponseMetadata;
import org.springframework.ai.chat.metadata.DefaultUsage;
import org.springframework.ai.chat.model.ChatModel;
import org.springframework.ai.chat.model.ChatResponse;
import org.springframework.ai.chat.model.Generation;
import org.springframework.ai.chat.prompt.Prompt;

/**
 * A deterministic, offline stand-in for the LLM ({@code MESH_LLM_PROVIDER=fake}): tests and Compose
 * run free and reproducibly. {@link Mode#OK} writes a valid draft that names the lines the prompt
 * lists; the other modes simulate the failures the fallback must absorb.
 */
public final class FakeChatModel implements ChatModel {

  /** What the fake answers. */
  public enum Mode {
    /** A valid JSON draft. */
    OK,
    /** Text that is not the requested JSON. */
    INVALID,
    /** Never answers in time (sleeps until interrupted). */
    SLOW
  }

  private static final Pattern LINES = Pattern.compile("(?m)^Lines: (.+)$");
  private static final Duration FOREVER = Duration.ofHours(1);

  private final Mode mode;

  public FakeChatModel(Mode mode) {
    this.mode = mode;
  }

  @Override
  public ChatResponse call(Prompt prompt) {
    String text =
        switch (mode) {
          case OK -> draft(prompt.getUserMessage().getText());
          case INVALID -> "I cannot answer in JSON today.";
          case SLOW -> sleepForever();
        };
    // Roughly four characters per token, like the real tokenisers on European languages.
    var usage = new DefaultUsage(prompt.getContents().length() / 4, text.length() / 4);
    return new ChatResponse(
        List.of(new Generation(new AssistantMessage(text))),
        ChatResponseMetadata.builder().usage(usage).build());
  }

  private static String draft(String user) {
    Matcher lines = LINES.matcher(user);
    String names = lines.find() ? lines.group(1) : "the line";
    return """
    {"title": "%s: service notice", "body": "Fake draft for %s. Check the official \
    channels before travelling."}\
    """
        .formatted(names, names);
  }

  private static String sleepForever() {
    try {
      Thread.sleep(FOREVER);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }
    throw new IllegalStateException("the fake LLM was interrupted");
  }
}
