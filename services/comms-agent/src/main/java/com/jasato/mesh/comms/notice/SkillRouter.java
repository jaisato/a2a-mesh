package com.jasato.mesh.comms.notice;

import org.a2aproject.sdk.server.agentexecution.AgentExecutor;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.Message;

/**
 * Sends each message to the skill its {@code mesh.skill} metadata names: {@code draft_notice} (also
 * when absent, as before publish_notice existed) or {@code publish_notice}. Any other value fails
 * the task.
 */
final class SkillRouter implements AgentExecutor {

  private final AgentExecutor draft;
  private final AgentExecutor publish;

  SkillRouter(AgentExecutor draft, AgentExecutor publish) {
    this.draft = draft;
    this.publish = publish;
  }

  @Override
  public void execute(RequestContext context, AgentEmitter emitter) {
    Message message = context.getMessage();
    Object skill =
        message == null || message.metadata() == null
            ? null
            : message.metadata().get(DraftNoticeExecutor.SKILL_KEY);
    if (skill == null || DraftNoticeExecutor.SKILL.equals(skill)) {
      draft.execute(context, emitter);
    } else if (PublishNoticeExecutor.SKILL.equals(skill)) {
      publish.execute(context, emitter);
    } else {
      DraftNoticeExecutor.fail(
          emitter,
          DraftNoticeExecutor.SKILL_KEY
              + " must be "
              + DraftNoticeExecutor.SKILL
              + " or "
              + PublishNoticeExecutor.SKILL);
    }
  }
}
