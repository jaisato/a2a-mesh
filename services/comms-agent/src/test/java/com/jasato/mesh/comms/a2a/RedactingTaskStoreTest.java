package com.jasato.mesh.comms.a2a;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import org.a2aproject.sdk.spec.DataPart;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.Task;
import org.a2aproject.sdk.spec.TaskState;
import org.a2aproject.sdk.spec.TaskStatus;
import org.a2aproject.sdk.spec.TextPart;
import org.junit.jupiter.api.Test;

/**
 * The SDK (1.4.0) keeps no request message in a new task's history, but a message added to an
 * existing task is kept: whichever way one arrives, the store never holds an approval token.
 */
class RedactingTaskStoreTest {

  private static final String TOKEN = "eyJhbGciOiJFUzI1NiJ9.eyJqdGkiOiJ4In0.c2ln";

  @Test
  void keepsAMessageThatCarriesAnApprovalAsItsDigest() throws Exception {
    Message request = user(new DataPart(Map.of("action_id", "act-x-ca", "approval", TOKEN)));
    Message agent =
        Message.builder()
            .role(Message.Role.ROLE_AGENT)
            .messageId("m-2")
            .parts(List.of(new TextPart("done", null)))
            .build();
    RedactingTaskStore store = new RedactingTaskStore();

    store.save(task(request, agent), false);
    Task stored = store.get("t-1");

    assertThat(stored.toString()).doesNotContain(TOKEN).doesNotContain("act-x-ca");
    Message digest = stored.history().getFirst();
    assertThat(digest.messageId()).isEqualTo("m-1");
    assertThat(digest.parts()).singleElement().isInstanceOf(DataPart.class);
    Map<String, Object> summary =
        (Map<String, Object>) ((DataPart) digest.parts().getFirst()).data();
    assertThat(summary.keySet())
        .containsExactlyInAnyOrder("input_sha256", "input_bytes", "approval_sha256");
    assertThat(summary.get("approval_sha256"))
        .isEqualTo(
            HexFormat.of()
                .formatHex(
                    java.security.MessageDigest.getInstance("SHA-256")
                        .digest(TOKEN.getBytes(java.nio.charset.StandardCharsets.UTF_8))));
    assertThat(stored.history().get(1)).isEqualTo(agent);
  }

  @Test
  void aNonStringApprovalIsDigestedWithoutItsHash() {
    Task redacted =
        RedactingTaskStore.redacted(
            task(user(new TextPart("hi", null), new DataPart(Map.of("approval", 42)))));

    Map<String, Object> summary =
        (Map<String, Object>) ((DataPart) redacted.history().getFirst().parts().getFirst()).data();
    assertThat(summary.keySet()).containsExactlyInAnyOrder("input_sha256", "input_bytes");
  }

  @Test
  void leavesEveryOtherTaskAlone() {
    Task plain = task(user(new DataPart(Map.of("action_id", "act-x"))), user(new DataPart("text")));
    Task noHistory = Task.builder(plain).history(List.of()).build();

    assertThat(RedactingTaskStore.redacted(plain)).isSameAs(plain);
    assertThat(RedactingTaskStore.redacted(noHistory)).isSameAs(noHistory);
  }

  private static Message user(org.a2aproject.sdk.spec.Part<?>... parts) {
    return Message.builder()
        .role(Message.Role.ROLE_USER)
        .messageId("m-1")
        .parts(List.of(parts))
        .build();
  }

  private static Task task(Message... history) {
    return Task.builder()
        .id("t-1")
        .contextId("c-1")
        .status(new TaskStatus(TaskState.TASK_STATE_COMPLETED))
        .history(List.of(history))
        .build();
  }
}
