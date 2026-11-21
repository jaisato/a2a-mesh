package com.jasato.mesh.comms.notice;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * The {@link NoticeStore} rules under one lock. It forgets everything on restart, so it only runs
 * with {@code MESH_ENV=local} or {@code test} (an empty {@code MESH_NOTICE_DATABASE_URL}).
 */
final class InMemoryNoticeStore implements NoticeStore {

  private record Row(String payloadSha256, FeedEntry entry) {}

  private final Map<String, Row> notices = new HashMap<>();
  private final Map<String, String> payloadByJti = new HashMap<>();
  private final List<FeedEntry> feed = new ArrayList<>();

  @Override
  public synchronized Published publish(Publication publication) {
    String payload = publication.payloadSha256();
    String bound = payloadByJti.get(publication.jti());
    if (bound != null && !bound.equals(payload)) {
      throw new Rejected(JTI_REUSED);
    }
    Row row = notices.get(publication.notice().noticeId());
    if (row != null && !row.payloadSha256().equals(payload)) {
      throw new Rejected(CONFLICT);
    }
    if (row == null) {
      row = new Row(payload, entry(publication));
      notices.put(publication.notice().noticeId(), row);
      feed.add(row.entry());
    }
    payloadByJti.putIfAbsent(publication.jti(), payload);
    return row.entry().published();
  }

  @Override
  public synchronized List<FeedEntry> latest(int limit) {
    return feed.reversed().stream().limit(limit).toList();
  }

  static FeedEntry entry(Publication publication) {
    var notice = publication.notice();
    return new FeedEntry(
        notice.noticeId(),
        notice.incidentId(),
        notice.language(),
        notice.title(),
        notice.body(),
        List.copyOf(notice.lines()),
        List.copyOf(notice.channels()),
        notice.aiDisclosure(),
        NoticeStore.timestamp(publication.publishedAt()));
  }
}
