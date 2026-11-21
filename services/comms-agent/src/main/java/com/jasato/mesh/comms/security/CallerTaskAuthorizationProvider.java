package com.jasato.mesh.comms.security;

import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ConcurrentMap;
import org.a2aproject.sdk.server.ServerCallContext;
import org.a2aproject.sdk.server.auth.TaskAuthorizationProvider;
import org.a2aproject.sdk.server.auth.TaskOperation;

/**
 * Per-caller task ownership enforced by the A2A SDK's {@code DefaultRequestHandler} and {@code
 * InMemoryTaskStore}. Reads the authenticated subject from {@link CallerContext}; falls back to
 * {@code "anonymous"} only when {@code mesh.auth.disabled=true} (local/test conformance mode).
 */
public class CallerTaskAuthorizationProvider implements TaskAuthorizationProvider {

  static final String ANONYMOUS_OWNER = "anonymous";

  private final boolean authDisabled;
  private final ConcurrentMap<String, String> owners = new ConcurrentHashMap<>();

  public CallerTaskAuthorizationProvider(boolean authDisabled) {
    this.authDisabled = authDisabled;
  }

  @Override
  public boolean checkRead(ServerCallContext context, String taskId, TaskOperation operation) {
    String caller = resolveOwner();
    if (caller == null) {
      return false;
    }
    if (operation == TaskOperation.LIST_TASKS && (taskId == null || taskId.isEmpty())) {
      return true;
    }
    String owner = taskId == null ? null : owners.get(taskId);
    return owner != null && owner.equals(caller);
  }

  @Override
  public boolean checkWrite(ServerCallContext context, String taskId, TaskOperation operation) {
    String caller = resolveOwner();
    if (caller == null) {
      return false;
    }
    String owner = taskId == null ? null : owners.get(taskId);
    return owner != null && owner.equals(caller);
  }

  @Override
  public boolean checkCreate(ServerCallContext context, TaskOperation operation) {
    return resolveOwner() != null;
  }

  @Override
  public boolean isTaskRecorded(String taskId) {
    return taskId != null && owners.containsKey(taskId);
  }

  @Override
  public void recordOwnership(ServerCallContext context, String taskId, TaskOperation operation) {
    String caller = resolveOwner();
    if (caller != null && taskId != null && !taskId.isEmpty()) {
      owners.putIfAbsent(taskId, caller);
    }
  }

  private String resolveOwner() {
    AuthenticatedCaller caller = CallerContext.current();
    if (caller != null) {
      return caller.subject();
    }
    return authDisabled ? ANONYMOUS_OWNER : null;
  }
}
