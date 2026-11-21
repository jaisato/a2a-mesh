package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.jasato.mesh.comms.contracts.NoticeDraft;
import com.jasato.mesh.comms.contracts.Usage;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;

/** The ADR-0006 rules every {@link NoticeStore} implementation must keep. */
abstract class NoticeStoreContract {

  static final Instant FIRST = Instant.parse("2026-11-20T07:50:00.123Z");
  static final Instant LATER = Instant.parse("2026-11-20T08:10:00Z");

  /** A store with nothing published, isolated from the other tests. */
  abstract NoticeStore store();

  /** How many notices the store holds with this id. */
  abstract int rows(NoticeStore store, String noticeId);

  @Test
  void publishesANoticeOnceAndReturnsTheFirstResultToARedelivery() {
    NoticeStore store = store();
    NoticeDraft notice = notice("Delays on R2N.");
    String jti = jti();

    NoticeStore.Published first = store.publish(publication(notice, jti, FIRST));
    NoticeStore.Published again = store.publish(publication(notice, jti, LATER));

    assertThat(first)
        .isEqualTo(
            new NoticeStore.Published(
                notice.noticeId(),
                "rp-20261120-0742-r2n",
                "ca",
                "2026-11-20T07:50:00.123Z",
                List.of("web", "app")));
    assertThat(again).isEqualTo(first);
    assertThat(rows(store, notice.noticeId())).isEqualTo(1);
  }

  @Test
  void aSecondApprovalOfTheSameNoticeGetsTheFirstResult() {
    NoticeStore store = store();
    NoticeDraft notice = notice("Delays on R2N.");

    NoticeStore.Published first = store.publish(publication(notice, jti(), FIRST));

    assertThat(store.publish(publication(notice, jti(), LATER))).isEqualTo(first);
  }

  @Test
  void anotherNoticeUnderAPublishedIdIsAConflictThatLeavesNoTrace() {
    NoticeStore store = store();
    NoticeDraft published = notice("Delays on R2N.");
    store.publish(publication(published, jti(), FIRST));
    String jti = jti();

    assertThatThrownBy(() -> store.publish(publication(notice("Edited: R2N."), jti, LATER)))
        .isInstanceOf(NoticeStore.Rejected.class)
        .hasMessage("notice_conflict");
    // The jti of the refused publication was not kept: it can still approve another notice.
    NoticeDraft other = notice("ntc-r2n-es-1", "Retrasos en la R2N.");
    assertThat(store.publish(publication(other, jti, LATER)).noticeId()).isEqualTo("ntc-r2n-es-1");
  }

  @Test
  void aJtiThatApprovedOneNoticeCannotApproveAnother() {
    NoticeStore store = store();
    String jti = jti();
    store.publish(publication(notice("Delays on R2N."), jti, FIRST));
    NoticeDraft other = notice("ntc-r2n-es-1", "Retrasos en la R2N.");

    assertThatThrownBy(() -> store.publish(publication(other, jti, LATER)))
        .isInstanceOf(NoticeStore.Rejected.class)
        .hasMessage("approval_jti_reused");
    assertThat(rows(store, "ntc-r2n-es-1")).isZero();
    // The same jti and payload hash but edited under the published id: the jti rule speaks first.
    assertThatThrownBy(() -> store.publish(publication(notice("Edited: R2N."), jti, LATER)))
        .hasMessage("approval_jti_reused");
  }

  @Test
  void aRedeliveryLookupFindsOnlyWhatAJtiPublishedAndWritesNothing() {
    NoticeStore store = store();
    String jti = jti();
    NoticeStore.Publication publication = publication(notice("Delays on R2N."), jti, FIRST);
    String payload = publication.payloadSha256();

    assertThat(store.redelivered(jti, payload)).isEmpty();
    NoticeStore.Published first = store.publish(publication);

    assertThat(store.redelivered(jti, payload)).contains(first);
    String edited = publication(notice("Edited: R2N."), jti, LATER).payloadSha256();
    assertThat(store.redelivered(jti, edited)).isEmpty();
    String unused = jti();
    assertThat(store.redelivered(unused, payload)).isEmpty();
    // Nothing was written: one notice, and the jti looked up can still approve another notice.
    assertThat(store.latest(100)).hasSize(1);
    NoticeDraft other = notice("ntc-r2n-es-1", "Retrasos en la R2N.");
    assertThat(store.publish(publication(other, unused, LATER)).noticeId())
        .isEqualTo("ntc-r2n-es-1");
  }

  @Test
  void parallelDeliveriesOfOneApprovalPublishOnce() throws Exception {
    NoticeStore store = store();
    NoticeDraft notice = notice("Delays on R2N.");
    String jti = jti();
    int deliveries = 16;
    ExecutorService pool = Executors.newFixedThreadPool(deliveries);
    CountDownLatch start = new CountDownLatch(1);
    try {
      List<Future<NoticeStore.Published>> results = new ArrayList<>();
      for (int i = 0; i < deliveries; i++) {
        Instant at = FIRST.plusSeconds(i);
        results.add(
            pool.submit(() -> {
              start.await();
              return store.publish(publication(notice, jti, at));
            }));
      }
      start.countDown();
      NoticeStore.Published first = results.getFirst().get(30, TimeUnit.SECONDS);
      for (Future<NoticeStore.Published> result : results) {
        assertThat(result.get(30, TimeUnit.SECONDS)).isEqualTo(first);
      }
    } finally {
      pool.shutdownNow();
    }
    assertThat(rows(store, notice.noticeId())).isEqualTo(1);
  }

  @Test
  void theFeedListsTheLatestNoticesNewestFirst() {
    NoticeStore store = store();
    store.publish(publication(notice("ntc-a-ca", "First R2N."), jti(), FIRST));
    store.publish(publication(notice("ntc-b-ca", "Second R2N."), jti(), FIRST.plusSeconds(60)));
    store.publish(publication(notice("ntc-c-ca", "Third R2N."), jti(), FIRST.plusSeconds(120)));

    List<NoticeStore.FeedEntry> latest = store.latest(2);

    assertThat(latest)
        .extracting(NoticeStore.FeedEntry::noticeId)
        .containsExactly("ntc-c-ca", "ntc-b-ca");
    NoticeStore.FeedEntry newest = latest.getFirst();
    assertThat(newest.body()).isEqualTo("Third R2N.");
    assertThat(newest.title()).isEqualTo("R2N: retards");
    assertThat(newest.lines()).containsExactly("R2N");
    assertThat(newest.channels()).containsExactly("web", "app");
    assertThat(newest.aiDisclosure()).isEqualTo(new NoticeDraft.AiDisclosure(true, "Avís amb IA."));
    assertThat(newest.publishedAt()).isEqualTo("2026-11-20T07:52:00.123Z");
    assertThat(store.latest(100)).hasSize(3);
  }

  @Test
  void persistsDraftedMessagesIdempotentlyByMessageIdAndInputHash() throws Exception {
    NoticeStore store = store();
    List<NoticeService.Drafted> first =
        List.of(
            new NoticeService.Drafted(
                notice("ntc-r2n-ca-draft", "Retards a la R2N."),
                "llm",
                null,
                new Usage("fake-llm", 120, 45, new BigDecimal("0.00012"))),
            new NoticeService.Drafted(
                notice("ntc-r2n-es-draft", "Retrasos en la R2N."),
                "template",
                "budget",
                new Usage("template", 0, 0, BigDecimal.ZERO)));
    List<NoticeService.Drafted> different =
        List.of(
            new NoticeService.Drafted(
                notice("ntc-r2n-ca-second", "Altre contingut R2N."),
                "llm",
                null,
                new Usage("fake-llm", 200, 60, new BigDecimal("0.0002"))));

    assertThat(store.findDrafted("msg-draft-1", "sha-a")).isEmpty();
    List<NoticeService.Drafted> saved = store.saveDrafted("msg-draft-1", "sha-a", first, FIRST);
    assertThat(saved).isEqualTo(first);
    assertThat(store.findDrafted("msg-draft-1", "sha-a")).contains(first);

    // Second save under the same (messageId, inputSha256) returns the first persisted result.
    assertThat(store.saveDrafted("msg-draft-1", "sha-a", different, LATER)).isEqualTo(first);

    // Different input hash under the same messageId is stored separately.
    assertThat(store.findDrafted("msg-draft-1", "sha-b")).isEmpty();
    assertThat(store.saveDrafted("msg-draft-1", "sha-b", different, LATER)).isEqualTo(different);
    assertThat(store.findDrafted("msg-draft-1", "sha-b")).contains(different);

    // Concurrent saveDrafted on a fresh key converges on one persisted answer.
    ExecutorService pool = Executors.newFixedThreadPool(8);
    CountDownLatch start = new CountDownLatch(1);
    try {
      List<Future<List<NoticeService.Drafted>>> futures = new ArrayList<>();
      for (int i = 0; i < 8; i++) {
        List<NoticeService.Drafted> candidate = i % 2 == 0 ? first : different;
        futures.add(
            pool.submit(() -> {
              start.await();
              return store.saveDrafted("msg-race", "sha-race", candidate, FIRST);
            }));
      }
      start.countDown();
      List<NoticeService.Drafted> winner = futures.getFirst().get(30, TimeUnit.SECONDS);
      for (Future<List<NoticeService.Drafted>> f : futures) {
        assertThat(f.get(30, TimeUnit.SECONDS)).isEqualTo(winner);
      }
    } finally {
      pool.shutdownNow();
    }
  }

  static NoticeStore.Publication publication(NoticeDraft notice, String jti, Instant at) {
    // Any distinct text gives a distinct payload hash; the real one is JCS SHA-256.
    String payload = Integer.toHexString((notice.noticeId() + notice.body()).hashCode());
    return new NoticeStore.Publication(
        notice, "act-r2n-notice-" + notice.language(), jti, payload, at);
  }

  static NoticeDraft notice(String body) {
    return notice("ntc-r2n-ca-1", body);
  }

  static NoticeDraft notice(String noticeId, String body) {
    return new NoticeDraft(
        noticeId,
        "rp-20261120-0742-r2n",
        "act-r2n-notice",
        "ca",
        "R2N: retards",
        body,
        List.of("R2N"),
        List.of("web", "app"),
        new NoticeDraft.AiDisclosure(true, "Avís amb IA."),
        new NoticeDraft.GeneratedBy("comms-agent", "fake-llm"));
  }

  static String jti() {
    return UUID.randomUUID().toString();
  }
}
