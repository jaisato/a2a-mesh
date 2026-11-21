package com.jasato.mesh.comms.a2a;

import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.context.Context;
import io.opentelemetry.context.Scope;
import java.util.Set;
import java.util.regex.Pattern;
import org.a2aproject.sdk.common.A2AHeaders;
import org.a2aproject.sdk.compat03.transport.jsonrpc.handler.JSONRPCHandler_v0_3;
import org.a2aproject.sdk.grpc.utils.JSONRPCUtils;
import org.a2aproject.sdk.spec.VersionNotSupportedError;
import org.a2aproject.sdk.transport.jsonrpc.handler.JSONRPCHandler;
import org.springaicommunity.a2a.server.controller.MessageController;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * The spring-ai-a2a JSON-RPC endpoint restricted to A2A 1.0. A missing {@code A2A-Version} means
 * 0.3 (spec v1.0, section 3.6), which spring-ai-a2a would serve through its compatibility layer;
 * the mesh only speaks 1.0, so 0.3 gets the protocol's {@code VersionNotSupportedError} like any
 * other unsupported version. Also extracts W3C trace context and wraps every request in an A2A
 * server span (ADR-0010).
 */
public class VersionGatedMessageController extends MessageController {

  private static final Pattern V1_0 = Pattern.compile("1\\.0(\\.\\d+)?");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Set<String> ALLOWED_METHODS =
      Set.of(
          "SendMessage",
          "GetTask",
          "CancelTask",
          "ListTasks",
          "SendStreamingMessage",
          "SubscribeToTask",
          "GetExtendedAgentCard");

  private final CommsTelemetry telemetry;

  public VersionGatedMessageController(
      JSONRPCHandler jsonRpcHandler, JSONRPCHandler_v0_3 jsonRpcHandlerV03) {
    this(jsonRpcHandler, jsonRpcHandlerV03, CommsTelemetry.noop());
  }

  public VersionGatedMessageController(
      JSONRPCHandler jsonRpcHandler,
      JSONRPCHandler_v0_3 jsonRpcHandlerV03,
      CommsTelemetry telemetry) {
    super(jsonRpcHandler, jsonRpcHandlerV03);
    this.telemetry = telemetry == null ? CommsTelemetry.noop() : telemetry;
  }

  @Override
  @PostMapping(
      consumes = MediaType.APPLICATION_JSON_VALUE,
      produces = MediaType.APPLICATION_JSON_VALUE)
  public String handleRequest(@RequestBody String body, @RequestHeader HttpHeaders headers) {
    JsonNode request = parse(body);
    String method = methodOf(request);
    String messageId = messageIdOf(request);
    Context parent = telemetry.extract(headers);
    Span span = telemetry.startA2aServer(parent, method);
    Context spanContext = parent.with(span);
    boolean bound = false;
    try (Scope ignored = spanContext.makeCurrent()) {
      String version = headers.getFirst(A2AHeaders.A2A_VERSION);
      if (version == null || !V1_0.matcher(version.trim()).matches()) {
        telemetry.recordA2aError(span, method, "VersionNotSupportedError");
        return JSONRPCUtils.toJsonRPCErrorResponse(
            requestId(request),
            new VersionNotSupportedError(
                null,
                "This agent only supports A2A-Version 1.0; a missing header means 0.3",
                null));
      }
      if ("SendMessage".equals(method) && messageId != null && !messageId.isBlank()) {
        telemetry.bindMessage(messageId, spanContext);
        bound = true;
      }
      String response = super.handleRequest(body, headers);
      recordResponse(span, method, response);
      return response;
    } catch (RuntimeException e) {
      telemetry.recordA2aError(span, method, e.getClass().getSimpleName());
      throw e;
    } finally {
      if (bound) {
        telemetry.unbindMessage(messageId, spanContext);
      }
      span.end();
    }
  }

  /**
   * A client asking for Server-Sent Events (SendStreamingMessage) gets the JSON-RPC answer as plain
   * JSON, as for any immediate error: the card does not offer streaming, so it is the protocol's
   * UnsupportedOperationError, not an HTTP 406.
   */
  @PostMapping(
      consumes = MediaType.APPLICATION_JSON_VALUE,
      produces = MediaType.TEXT_EVENT_STREAM_VALUE)
  public ResponseEntity<String> handleStreamingRequest(
      @RequestBody String body, @RequestHeader HttpHeaders headers) {
    return ResponseEntity.ok()
        .contentType(MediaType.APPLICATION_JSON)
        .body(handleRequest(body, headers));
  }

  private void recordResponse(Span span, String method, String response) {
    JsonNode tree = parse(response);
    if (tree == null) {
      return;
    }
    JsonNode error = tree.path("error");
    if (error.isObject()) {
      JsonNode code = error.path("code");
      telemetry.recordA2aError(span, method, errorType(code.isNumber() ? code.intValue() : 0));
      return;
    }
    JsonNode result = tree.path("result");
    JsonNode task = result.path("task").isObject() ? result.path("task") : result;
    JsonNode taskId = task.path("id");
    if (taskId.isString()) {
      span.setAttribute(CommsTelemetry.A2A_TASK_ID, taskId.stringValue());
    }
    JsonNode state = task.path("status").path("state");
    if (state.isString()) {
      span.setAttribute(CommsTelemetry.A2A_TASK_STATE, state.stringValue());
    }
  }

  private static JsonNode parse(String body) {
    if (body == null || body.isBlank()) {
      return null;
    }
    try {
      return JSON.readTree(body);
    } catch (JacksonException e) {
      return null;
    }
  }

  private static String methodOf(JsonNode request) {
    if (request == null) {
      return "unknown";
    }
    JsonNode node = request.path("method");
    if (node.isString() && ALLOWED_METHODS.contains(node.stringValue())) {
      return node.stringValue();
    }
    return "unknown";
  }

  private static String messageIdOf(JsonNode request) {
    if (request == null) {
      return null;
    }
    JsonNode id = request.path("params").path("message").path("messageId");
    return id.isString() ? id.stringValue() : null;
  }

  private static Object requestId(JsonNode request) {
    if (request == null) {
      return null;
    }
    JsonNode id = request.path("id");
    if (id.isString()) {
      return id.stringValue();
    }
    return id.isNumber() ? id.numberValue() : null;
  }

  private static String errorType(int code) {
    return switch (code) {
      case -32001 -> "TaskNotFoundError";
      case -32002 -> "TaskNotCancelableError";
      case -32004 -> "UnsupportedOperationError";
      case -32009 -> "VersionNotSupportedError";
      case -32601 -> "MethodNotFoundError";
      case -32602 -> "InvalidParamsError";
      case -32700 -> "ParseError";
      default -> "JsonRpcError";
    };
  }
}
