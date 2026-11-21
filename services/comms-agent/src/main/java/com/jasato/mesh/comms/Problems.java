package com.jasato.mesh.comms;

import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;

/**
 * Every HTTP-level error this agent returns: an RFC 9457 body with {@code type}, {@code title} and
 * {@code status} (plus a fixed machine {@code code} on 401/403 authentication errors). No path,
 * token, message or exception is echoed, and there is no {@code error} key a JSON-RPC client could
 * mistake for a JSON-RPC error.
 */
public final class Problems {

  public static final String MEDIA_TYPE = "application/problem+json";

  private Problems() {}

  /** Writes the problem body for {@code status} and sets that status. */
  public static void write(HttpServletResponse response, int status) throws IOException {
    HttpStatus known = HttpStatus.resolve(status);
    String title = known == null ? "Error" : known.getReasonPhrase();
    byte[] body =
        ("{\"type\":\"about:blank\",\"title\":\"" + title + "\",\"status\":" + status + "}")
            .getBytes(StandardCharsets.UTF_8);
    send(response, status, body);
  }

  /** Writes an RFC 9457 auth error carrying a fixed machine {@code code} and WWW-Authenticate. */
  public static void write(
      HttpServletResponse response, int status, String code, String wwwAuthenticate)
      throws IOException {
    HttpStatus known = HttpStatus.resolve(status);
    String title = known == null ? "Error" : known.getReasonPhrase();
    if (wwwAuthenticate != null && !wwwAuthenticate.isBlank()) {
      response.setHeader(HttpHeaders.WWW_AUTHENTICATE, wwwAuthenticate);
    }
    byte[] body =
        ("{\"type\":\"about:blank\",\"title\":\""
                + title
                + "\",\"status\":"
                + status
                + ",\"code\":\""
                + code
                + "\"}")
            .getBytes(StandardCharsets.UTF_8);
    send(response, status, body);
  }

  private static void send(HttpServletResponse response, int status, byte[] body)
      throws IOException {
    response.setStatus(status);
    response.setContentType(MEDIA_TYPE);
    response.setContentLength(body.length);
    response.getOutputStream().write(body);
  }
}
