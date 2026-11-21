package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.approval.Rejection;
import com.jasato.mesh.comms.contracts.NoticeDraft;
import java.time.Instant;
import java.time.format.DateTimeFormatter;
import java.util.List;
import java.util.Optional;

/**
 * Where approved notices are published, once per {@code notice_id}, together with the jti that
 * approved them (ADR-0006: a jti binds one payload). Implementations apply these rules atomically:
 * the same jti with the same payload hash gets the first result back (a redelivery); the same jti
 * with another payload is {@code approval_jti_reused}; the same {@code notice_id} with the same
 * payload hash (a second approval) gets the first result back; the same {@code notice_id} with
 * another payload hash is {@code notice_conflict}.
 */
interface NoticeStore {

  String JTI_REUSED = Rejection.JTI_REUSED.code();
  String CONFLICT = "notice_conflict";

  /**
   * Publishes {@code publication} unless an earlier one already did.
   *
   * @return what was published first for this notice
   * @throws Rejected with {@code approval_jti_reused} or {@code notice_conflict}
   */
  Published publish(Publication publication);

  /**
   * The read-only half of the jti rule, for an approval that has expired since it was used: what
   * {@code jti} published when it approved exactly {@code payloadSha256}, else empty. It never
   * publishes or binds anything.
   */
  Optional<Published> redelivered(String jti, String payloadSha256);

  /** The {@code limit} most recently published notices, newest first. */
  List<FeedEntry> latest(int limit);

  /**
   * Returns previously persisted {@code draft_notice} outputs for {@code (messageId, inputSha256)},
   * surviving process restarts so retried delegations never call the LLM a second time.
   */
  default Optional<List<NoticeService.Drafted>> findDrafted(String messageId, String inputSha256) {
    return Optional.empty();
  }

  /**
   * Persists {@code drafts} under {@code (messageId, inputSha256)} if not already recorded, and
   * returns the stored first-writer result.
   */
  default List<NoticeService.Drafted> saveDrafted(
      String messageId, String inputSha256, List<NoticeService.Drafted> drafts, Instant createdAt) {
    return List.copyOf(drafts);
  }

  /** A notice to publish, as approved, with its approval's jti and the notice's JCS hash. */
  record Publication(
      NoticeDraft notice, String actionId, String jti, String payloadSha256, Instant publishedAt) {}

  /** A {@code published-notice.v1} payload. */
  record Published(
      String noticeId,
      String incidentId,
      String language,
      String publishedAt,
      List<String> channels) {}

  /** One notice of the public feed: what passengers read, nothing about its approval. */
  record FeedEntry(
      String noticeId,
      String incidentId,
      String language,
      String title,
      String body,
      List<String> lines,
      List<String> channels,
      NoticeDraft.AiDisclosure aiDisclosure,
      String publishedAt) {

    Published published() {
      return new Published(noticeId, incidentId, language, publishedAt, channels);
    }
  }

  /** RFC 3339 in UTC, as {@code published_at} carries it. */
  static String timestamp(Instant instant) {
    return DateTimeFormatter.ISO_INSTANT.format(instant);
  }

  /** The store refused the publication with a fixed reason code. */
  final class Rejected extends RuntimeException {

    private final String reason;

    Rejected(String reason) {
      super(reason, null, false, false);
      this.reason = reason;
    }

    String reason() {
      return reason;
    }
  }
}
