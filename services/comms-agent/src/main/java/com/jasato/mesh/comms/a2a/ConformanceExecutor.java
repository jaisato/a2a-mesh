package com.jasato.mesh.comms.a2a;

import java.util.List;
import java.util.Map;
import org.a2aproject.sdk.server.agentexecution.AgentExecutor;
import org.a2aproject.sdk.server.agentexecution.RequestContext;
import org.a2aproject.sdk.server.tasks.AgentEmitter;
import org.a2aproject.sdk.spec.A2AError;
import org.a2aproject.sdk.spec.DataPart;
import org.a2aproject.sdk.spec.FilePart;
import org.a2aproject.sdk.spec.FileWithBytes;
import org.a2aproject.sdk.spec.FileWithUri;
import org.a2aproject.sdk.spec.Message;
import org.a2aproject.sdk.spec.TextPart;

/**
 * The executor behaviours the A2A TCK (1.0.0.alpha3, {@code scenarios/core_operations.feature})
 * selects by {@code messageId} prefix, so its lifecycle tests have tasks to work on. Only wired
 * when {@code mesh.a2a.conformance-scenarios} is true (the local stack of {@code make
 * conformance}); every other message goes to the real skill.
 */
public class ConformanceExecutor implements AgentExecutor {

  private final AgentExecutor skill;

  public ConformanceExecutor(AgentExecutor skill) {
    this.skill = skill;
  }

  @Override
  public void execute(RequestContext context, AgentEmitter emitter) {
    Message message = context.getMessage();
    String id = message == null ? "" : message.messageId();
    // Longest prefixes first: tck-artifact-file-url also starts with tck-artifact-file.
    if (id.startsWith("tck-complete-task")) {
      emitter.complete(agentText(emitter, "Hello from TCK"));
    } else if (id.startsWith("tck-artifact-text")) {
      emitter.addArtifact(List.of(new TextPart("Generated text content", null)));
      emitter.complete();
    } else if (id.startsWith("tck-artifact-file-url")) {
      emitter.addArtifact(
          List.of(
              new FilePart(
                  new FileWithUri("text/plain", "output.txt", "https://example.com/output.txt"),
                  null)));
      emitter.complete();
    } else if (id.startsWith("tck-artifact-file")) {
      emitter.addArtifact(
          List.of(new FilePart(new FileWithBytes("text/plain", "output.txt", "dGNr"), null)));
      emitter.complete();
    } else if (id.startsWith("tck-artifact-data")) {
      emitter.addArtifact(List.of(new DataPart(Map.of("key", "value", "count", 42))));
      emitter.complete();
    } else if (id.startsWith("tck-message-response")) {
      emitter.sendMessage(List.of(new TextPart("Direct message response", null)));
    } else if (id.startsWith("tck-input-required")) {
      emitter.requiresInput();
    } else if (id.startsWith("tck-reject-task")) {
      throw new A2AError(-1, "rejected", null);
    } else {
      skill.execute(context, emitter);
    }
  }

  @Override
  public void cancel(RequestContext context, AgentEmitter emitter) {
    emitter.cancel();
  }

  private static Message agentText(AgentEmitter emitter, String text) {
    return emitter.newAgentMessage(List.of(new TextPart(text, null)), null);
  }
}
