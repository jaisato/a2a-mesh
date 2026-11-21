package com.jasato.mesh.comms.notice;

import static com.jasato.mesh.comms.notice.A2aCalls.approved;
import static com.jasato.mesh.comms.notice.A2aCalls.claims;
import static com.jasato.mesh.comms.notice.A2aCalls.input;
import static com.jasato.mesh.comms.notice.A2aCalls.notice;
import static com.jasato.mesh.comms.notice.A2aCalls.reason;
import static com.jasato.mesh.comms.notice.A2aCalls.state;
import static com.jasato.mesh.comms.notice.A2aCalls.statusText;
import static org.assertj.core.api.Assertions.assertThat;

import com.jasato.mesh.comms.approval.TestApprovals;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.function.Function;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.SpringBootTest.WebEnvironment;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Primary;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ObjectNode;

/** What publish_notice answers when its store fails or answers something off contract. */
@SpringBootTest(webEnvironment = WebEnvironment.RANDOM_PORT)
class PublishNoticeStoreFailureTest {

  static volatile Function<NoticeStore.Publication, NoticeStore.Published> publish;

  @Value("${local.server.port}")
  private int port;

  @TestConfiguration
  static class Stub {
    @Bean
    @Primary
    NoticeStore stubStore() {
      return new NoticeStore() {
        @Override
        public Published publish(Publication publication) {
          return PublishNoticeStoreFailureTest.publish.apply(publication);
        }

        @Override
        public Optional<Published> redelivered(String jti, String payloadSha256) {
          throw new IllegalStateException("connection refused");
        }

        @Override
        public List<FeedEntry> latest(int limit) {
          return List.of();
        }
      };
    }
  }

  @Test
  void anUnavailableStoreFailsTheTaskAsSafeToRetry() throws Exception {
    publish =
        publication -> {
          throw new IllegalStateException("connection refused");
        };

    JsonNode task = new A2aCalls(port).send(approved(notice()), "publish_notice");

    assertThat(state(task)).isEqualTo("TASK_STATE_FAILED");
    assertThat(reason(task)).isEqualTo("notice_store_unavailable");
    assertThat(statusText(task))
        .isEqualTo(
            "publish_notice failed: notice_store_unavailable (the notice store did not answer;"
                + " retrying is safe)");
  }

  @Test
  void anUnavailableStoreFailsTheRedeliveryOfAnExpiredApprovalAsSafeToRetry() throws Exception {
    ObjectNode notice = notice();
    Map<String, Object> expired = claims(notice);
    long past = Instant.now().getEpochSecond() - 3600;
    expired.put("iat", past);
    expired.put("exp", past + 600);

    JsonNode task =
        new A2aCalls(port).send(input(notice, TestApprovals.sign(expired)), "publish_notice");

    assertThat(state(task)).isEqualTo("TASK_STATE_FAILED");
    assertThat(reason(task)).isEqualTo("notice_store_unavailable");
  }

  @Test
  void anOutputOffContractNeverLeaves() throws Exception {
    publish =
        publication ->
            new NoticeStore.Published(
                publication.notice().noticeId(), "rp-1", "fr", "yesterday", List.of("web"));

    JsonNode task = new A2aCalls(port).send(approved(notice()), "publish_notice");

    assertThat(state(task)).isEqualTo("TASK_STATE_FAILED");
    assertThat(reason(task)).isEqualTo("output_off_contract");
    assertThat(task.path("artifacts").isEmpty()).isTrue();
  }
}
