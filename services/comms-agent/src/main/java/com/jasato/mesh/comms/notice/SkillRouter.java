package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.security.AuthenticatedCaller;
import com.jasato.mesh.comms.security.BearerAuthFilter;
import com.jasato.mesh.comms.security.CallerContext;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.context.Context;
import io.opentelemetry.context.Scope;
import java.util.Set;
import org.a2aproject.sdk.server.agentexecution.AgentExecutor;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.Message;

/**
 * Sends each message to the skill its {@code mesh.skill} metadata names: {@code draft_notice} (also
 * when absent, as before publish_notice existed) or {@code publish_notice}. Any other value fails
 * the task. Enforces per-skill OAuth2 scopes in depth when authentication is active and wraps skill
 * execution in an {@code invoke_agent} span linked to the A2A server span.
 */
final class SkillRouter implements AgentExecutor {

  private final AgentExecutor draft;
  private final AgentExecutor publish;
  private final String agentName;
  private final String agentVersion;
  private final CommsTelemetry telemetry;
  private final boolean enforceScopes;

  SkillRouter(AgentExecutor draft, AgentExecutor publish) {
    this(draft, publish, "comms-agent", "0.0.0", CommsTelemetry.noop(), false);
  }

  SkillRouter(
      AgentExecutor draft,
      AgentExecutor publish,
      String agentName,
      String agentVersion,
      CommsTelemetry telemetry) {
    this(draft, publish, agentName, agentVersion, telemetry, false);
  }

  SkillRouter(
      AgentExecutor draft,
      AgentExecutor publish,
      String agentName,
      String agentVersion,
      CommsTelemetry telemetry,
      boolean enforceScopes) {
    this.draft = draft;
    this.publish = publish;
    this.agentName = agentName == null || agentName.isBlank() ? "comms-agent" : agentName;
    this.agentVersion = agentVersion == null || agentVersion.isBlank() ? "0.0.0" : agentVersion;
    this.telemetry = telemetry == null ? CommsTelemetry.noop() : telemetry;
    this.enforceScopes = enforceScopes;
  }

  @Override
  public void execute(RequestContext context, AgentEmitter emitter) {
    Message message = context.getMessage();
    String messageId = message == null ? null : message.messageId();
    Context parent = telemetry.parentForMessage(messageId);
    Span span = telemetry.startInvokeAgent(parent, agentName, agentVersion);
    try (Scope ignored = parent.with(span).makeCurrent()) {
      Object skill =
          message == null || message.metadata() == null
              ? null
              : message.metadata().get(DraftNoticeExecutor.SKILL_KEY);
      if (skill == null || DraftNoticeExecutor.SKILL.equals(skill)) {
        if (!hasScope(BearerAuthFilter.SCOPE_DRAFT)) {
          CommsTelemetry.fail(span, "insufficient_scope");
          DraftNoticeExecutor.fail(emitter, "insufficient_scope");
          return;
        }
        draft.execute(context, emitter);
      } else if (PublishNoticeExecutor.SKILL.equals(skill)) {
        if (!hasScope(BearerAuthFilter.SCOPE_PUBLISH)) {
          CommsTelemetry.fail(span, "insufficient_scope");
          DraftNoticeExecutor.fail(emitter, "insufficient_scope");
          return;
        }
        publish.execute(context, emitter);
      } else {
        CommsTelemetry.fail(span, "unknown_skill");
        DraftNoticeExecutor.fail(
            emitter,
            DraftNoticeExecutor.SKILL_KEY
                + " must be "
                + DraftNoticeExecutor.SKILL
                + " or "
                + PublishNoticeExecutor.SKILL);
      }
    } catch (RuntimeException e) {
      CommsTelemetry.fail(span, e.getClass().getSimpleName());
      throw e;
    } finally {
      span.end();
    }
  }

  private boolean hasScope(String requiredScope) {
    if (!enforceScopes) {
      return true;
    }
    AuthenticatedCaller caller = CallerContext.current();
    return caller != null && caller.hasAnyScope(Set.of(requiredScope));
  }
}
