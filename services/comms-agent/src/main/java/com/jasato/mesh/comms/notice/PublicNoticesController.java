package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.Problems;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Map;
import java.util.regex.Pattern;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import tools.jackson.databind.PropertyNamingStrategies;
import tools.jackson.databind.json.JsonMapper;

/**
 * The public notice board, {@code GET /public/notices?limit=N}: the latest published notices,
 * newest first, as passengers read them (text, lines, channels, the art. 50 disclosure and the
 * time), never anything about their approval. It is not A2A, so it needs no {@code A2A-Version};
 * {@code limit} is 1 to 100 (20 by default) and anything else is a 400 problem.
 */
@RestController
class PublicNoticesController {

  static final String PATH = "/public/notices";
  static final int DEFAULT_LIMIT = 20;
  static final int MAX_LIMIT = 100;

  private static final Pattern LIMIT = Pattern.compile("[1-9][0-9]{0,2}");
  private static final JsonMapper SNAKE =
      JsonMapper.builder().propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE).build();

  private final NoticeStore store;

  PublicNoticesController(NoticeStore store) {
    this.store = store;
  }

  @GetMapping(PATH)
  void notices(HttpServletRequest request, HttpServletResponse response) throws IOException {
    int limit = limit(request.getParameterValues("limit"));
    if (limit == 0) {
      Problems.write(response, HttpStatus.BAD_REQUEST.value());
      return;
    }
    byte[] body = SNAKE.writeValueAsBytes(Map.of("notices", store.latest(limit)));
    response.setContentType(MediaType.APPLICATION_JSON_VALUE);
    response.setContentLength(body.length);
    response.getOutputStream().write(body);
  }

  /** The requested limit, or 0 when it is not exactly one integer from 1 to 100. */
  private static int limit(String[] values) {
    if (values == null) {
      return DEFAULT_LIMIT;
    }
    if (values.length != 1 || !LIMIT.matcher(values[0]).matches()) {
      return 0;
    }
    int limit = Integer.parseInt(values[0]);
    return limit <= MAX_LIMIT ? limit : 0;
  }
}
