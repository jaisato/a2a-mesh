package com.jasato.mesh.comms.notice;

import static com.jasato.mesh.comms.notice.A2aCalls.JSON;
import static com.jasato.mesh.comms.notice.A2aCalls.approved;
import static com.jasato.mesh.comms.notice.A2aCalls.notice;
import static org.assertj.core.api.Assertions.assertThat;

import java.net.http.HttpResponse;
import java.util.ArrayList;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ObjectNode;

/** The public notice board: what passengers read, newest first, and nothing about approvals. */
@SpringBootTest(webEnvironment = WebEnvironment.RANDOM_PORT)
class PublicNoticesTest {

  @Value("${local.server.port}")
  private int port;

  @Test
  void listsTheLatestPublishedNoticesNewestFirstWithTheirTextOnly() throws Exception {
    A2aCalls a2a = new A2aCalls(port);
    List<ObjectNode> published = new ArrayList<>();
    for (int i = 0; i < 3; i++) {
      ObjectNode input = approved(notice());
      a2a.send(input, "publish_notice");
      published.add(input);
    }

    HttpResponse<String> response = a2a.get("/public/notices?limit=2");
    JsonNode board = JSON.readTree(a2a.get("/public/notices").body());

    assertThat(response.statusCode()).isEqualTo(200);
    assertThat(response.headers().firstValue("Content-Type")).hasValue("application/json");
    JsonNode notices = JSON.readTree(response.body()).path("notices");
    assertThat(JSON.readTree(response.body()).propertyNames()).containsExactly("notices");
    assertThat(notices).hasSize(2);
    JsonNode newest = notices.get(0);
    JsonNode notice = published.get(2).path("notice");
    assertThat(newest.path("notice_id").asString()).isEqualTo(notice.path("notice_id").asString());
    assertThat(notices.get(1).path("notice_id").asString())
        .isEqualTo(published.get(1).path("notice").path("notice_id").asString());
    assertThat(newest.propertyNames())
        .containsExactlyInAnyOrder(
            "notice_id",
            "incident_id",
            "language",
            "title",
            "body",
            "lines",
            "channels",
            "ai_disclosure",
            "published_at");
    for (String field : List.of("incident_id", "language", "title", "body", "lines", "channels")) {
      assertThat(newest.path(field)).as(field).isEqualTo(notice.path(field));
    }
    assertThat(newest.path("ai_disclosure")).isEqualTo(notice.path("ai_disclosure"));
    assertThat(response.body())
        .doesNotContain(published.get(2).path("approval").asString())
        .doesNotContain("act-r2n-notice")
        .doesNotContain("jti")
        .doesNotContain("sha256");
    assertThat(board.path("notices").size()).isBetween(3, 20);
  }

  @Test
  void refusesAnyOtherLimitWithAProblem() throws Exception {
    A2aCalls a2a = new A2aCalls(port);
    for (String query :
        List.of(
            "limit=0",
            "limit=101",
            "limit=-1",
            "limit=abc",
            "limit=",
            "limit=05",
            "limit=1&limit=2",
            "limit=1000000000000")) {
      HttpResponse<String> response = a2a.get("/public/notices?" + query);

      assertThat(response.statusCode()).as(query).isEqualTo(400);
      assertThat(response.headers().firstValue("Content-Type"))
          .hasValue("application/problem+json");
      assertThat(JSON.readTree(response.body()).path("status").asInt()).isEqualTo(400);
    }
    assertThat(a2a.get("/public/notices?limit=1").statusCode()).isEqualTo(200);
    assertThat(a2a.get("/public/notices?limit=100").statusCode()).isEqualTo(200);
  }

  @Test
  void isReadOnly() throws Exception {
    A2aCalls a2a = new A2aCalls(port);

    for (String method : List.of("POST", "PUT", "DELETE")) {
      assertThat(a2a.request(method, "/public/notices").statusCode()).as(method).isEqualTo(405);
    }
  }
}
