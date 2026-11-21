package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.jasato.mesh.comms.security.AuthenticatedCaller;
import com.jasato.mesh.comms.security.BearerAuthFilter;
import com.jasato.mesh.comms.security.CallerContext;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.MessageSendParams;
import org.a2aproject.sdk.spec.Part;
import org.a2aproject.sdk.spec.TextPart;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

class SkillRouterScopeTest {

  @AfterEach
  void clearCaller() {
    CallerContext.clear();
  }

  @Test
  void enforcesPerSkillScopesInDepthWhenEnabled() {
    AtomicInteger draftCalls = new AtomicInteger();
    AtomicInteger publishCalls = new AtomicInteger();
    SkillRouter router =
        new SkillRouter(
            (ctx, emitter) -> draftCalls.incrementAndGet(),
            (ctx, emitter) -> publishCalls.incrementAndGet(),
            "comms-agent",
            "0.1.0",
            CommsTelemetry.noop(),
            true);

    // Missing caller -> fails closed for draft_notice (even when mesh.skill is omitted).
    assertFailed(run(router, null), "insufficient_scope");
    assertThat(draftCalls.get()).isZero();

    // publish_notice scope cannot invoke draft_notice.
    CallerContext.set(
        new AuthenticatedCaller("worker", "worker", Set.of(BearerAuthFilter.SCOPE_PUBLISH)));
    assertFailed(run(router, "draft_notice"), "insufficient_scope");
    assertThat(draftCalls.get()).isZero();

    // publish_notice scope CAN invoke publish_notice.
    run(router, "publish_notice");
    assertThat(publishCalls.get()).isEqualTo(1);

    // draft_notice scope cannot invoke publish_notice, CAN invoke draft_notice.
    CallerContext.set(
        new AuthenticatedCaller("worker", "worker", Set.of(BearerAuthFilter.SCOPE_DRAFT)));
    assertFailed(run(router, "publish_notice"), "insufficient_scope");
    assertThat(publishCalls.get()).isEqualTo(1);

    run(router, "draft_notice");
    assertThat(draftCalls.get()).isEqualTo(1);
  }

  private static AgentEmitter run(SkillRouter router, String skill) {
    Message.Builder msg =
        Message.builder()
            .messageId("m-scope-" + System.nanoTime())
            .role(Message.Role.ROLE_USER)
            .parts(List.of(new TextPart("x")));
    if (skill != null) {
      msg.metadata(Map.of(DraftNoticeExecutor.SKILL_KEY, skill));
    }
    RequestContext ctx =
        new RequestContext.Builder()
            .setParams(MessageSendParams.builder().message(msg.build()).build())
            .setTaskId("t-1")
            .setContextId("c-1")
            .build();
    AgentEmitter emitter = mock(AgentEmitter.class);
    when(emitter.getTaskId()).thenReturn("t-1");
    when(emitter.getContextId()).thenReturn("c-1");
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
    router.execute(ctx, emitter);
    return emitter;
  }

  private static void assertFailed(AgentEmitter emitter, String reason) {
    ArgumentCaptor<Message> captor = ArgumentCaptor.forClass(Message.class);
    verify(emitter).fail(captor.capture());
    assertThat(captor.getValue().parts().getFirst().toString()).contains(reason);
  }
}
