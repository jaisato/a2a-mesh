package com.jasato.mesh.comms;

import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import org.springframework.http.HttpStatus;

/**
 * Every HTTP-level error this agent returns: an RFC 9457 body with {@code type}, {@code title} and
 * {@code status} only. No path, message or exception is echoed, and there is no {@code error} key a
 * JSON-RPC client could mistake for a JSON-RPC error.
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
    response.setStatus(status);
    response.setContentType(MEDIA_TYPE);
    response.setContentLength(body.length);
    response.getOutputStream().write(body);
  }
}
