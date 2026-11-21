package com.jasato.mesh.comms.a2a;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.a2aproject.sdk.server.auth.TaskAuthorizationProvider;
import org.a2aproject.sdk.server.tasks.InMemoryTaskStore;
import org.a2aproject.sdk.spec.DataPart;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.Part;
import org.a2aproject.sdk.spec.Task;
import tools.jackson.databind.json.JsonMapper;

/**
 * The SDK's in-memory task store with per-caller ownership filtering and approval-token redaction:
 * a history message carrying an approval token (a data part with an {@code approval} member, as
 * publish_notice takes it) is kept as its digest (the input's SHA-256 and size and the token's
 * SHA-256), so the store never holds a raw approval token.
 */
public class RedactingTaskStore extends InMemoryTaskStore {

  private static final JsonMapper JSON = JsonMapper.builder().build();

  public RedactingTaskStore() {
    super();
  }

  public RedactingTaskStore(TaskAuthorizationProvider authorizationProvider) {
    super(authorizationProvider);
  }

  @Override
  public void save(Task task, boolean isReplicated) {
    super.save(redacted(task), isReplicated);
  }

  static Task redacted(Task task) {
    if (task.history() == null || task.history().stream().noneMatch(RedactingTaskStore::approval)) {
      return task;
    }
    List<Message> history =
        task.history().stream()
            .map(message -> approval(message) ? digest(message) : message)
            .toList();
    return Task.builder(task).history(history).build();
  }

  private static boolean approval(Message message) {
    return message.parts() != null
        && message.parts().stream().anyMatch(part -> input(part) != null);
  }

  private static Map<?, ?> input(Part<?> part) {
    return part instanceof DataPart data
            && data.data() instanceof Map<?, ?> input
            && input.containsKey("approval")
        ? input
        : null;
  }

  private static Message digest(Message message) {
    Map<?, ?> input =
        message.parts().stream()
            .map(RedactingTaskStore::input)
            .filter(Objects::nonNull)
            .findFirst()
            .orElseThrow();
    byte[] bytes = JSON.writeValueAsBytes(input);
    Map<String, Object> summary = new LinkedHashMap<>();
    summary.put("input_sha256", sha256(bytes));
    summary.put("input_bytes", bytes.length);
    if (input.get("approval") instanceof String token) {
      summary.put("approval_sha256", sha256(token.getBytes(StandardCharsets.UTF_8)));
    }
    return Message.builder(message).parts(List.of(new DataPart(summary))).build();
  }

  private static String sha256(byte[] bytes) {
    try {
      return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException("SHA-256 is missing", e);
    }
  }
}
