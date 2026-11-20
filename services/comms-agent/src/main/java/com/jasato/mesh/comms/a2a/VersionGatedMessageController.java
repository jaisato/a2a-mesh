package com.jasato.mesh.comms.a2a;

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
 * other unsupported version.
 */
public class VersionGatedMessageController extends MessageController {

  private static final Pattern V1_0 = Pattern.compile("1\\.0(\\.\\d+)?");
  private static final JsonMapper JSON = JsonMapper.builder().build();

  public VersionGatedMessageController(
      JSONRPCHandler jsonRpcHandler, JSONRPCHandler_v0_3 jsonRpcHandlerV03) {
    super(jsonRpcHandler, jsonRpcHandlerV03);
  }

  @Override
  @PostMapping(
      consumes = MediaType.APPLICATION_JSON_VALUE,
      produces = MediaType.APPLICATION_JSON_VALUE)
  public String handleRequest(@RequestBody String body, @RequestHeader HttpHeaders headers) {
    String version = headers.getFirst(A2AHeaders.A2A_VERSION);
    if (version != null && V1_0.matcher(version.trim()).matches()) {
      return super.handleRequest(body, headers);
    }
    return JSONRPCUtils.toJsonRPCErrorResponse(
        requestId(body),
        new VersionNotSupportedError(
            null, "This agent only supports A2A-Version 1.0; a missing header means 0.3", null));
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

  private static Object requestId(String body) {
    try {
      JsonNode id = JSON.readTree(body).path("id");
      if (id.isString()) {
        return id.stringValue();
      }
      return id.isNumber() ? id.numberValue() : null;
    } catch (JacksonException e) {
      return null;
    }
  }
}
