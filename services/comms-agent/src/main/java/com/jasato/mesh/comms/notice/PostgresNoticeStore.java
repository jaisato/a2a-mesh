package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.contracts.NoticeDraft;
import com.zaxxer.hikari.HikariConfig;
import com.zaxxer.hikari.HikariDataSource;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Optional;
import org.postgresql.Driver;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.json.JsonMapper;

/**
 * The durable {@link NoticeStore}: comms owns its database ({@code mesh_comms}) and creates the
 * tables at startup. One READ COMMITTED transaction per publication: both inserts are {@code ON
 * CONFLICT DO NOTHING}, so a concurrent delivery of the same notice waits for the first one to
 * commit and then reads its rows, and a rejection rolls back whatever the transaction inserted.
 */
final class PostgresNoticeStore implements NoticeStore, AutoCloseable {

  /** UNIQUE(notice_id) makes a second publication impossible; used_jti is written alongside. */
  static final String SCHEMA =
      """
      CREATE TABLE IF NOT EXISTS published_notices (
        notice_id      text PRIMARY KEY,
        incident_id    text NOT NULL,
        action_id      text NOT NULL,
        language       text NOT NULL,
        title          text NOT NULL,
        body           text NOT NULL,
        lines          jsonb NOT NULL,
        channels       jsonb NOT NULL,
        ai_disclosure  text NOT NULL,
        payload_sha256 text NOT NULL,
        published_at   timestamptz NOT NULL
      );
      CREATE INDEX IF NOT EXISTS published_notices_newest
        ON published_notices (published_at DESC, notice_id DESC);
      CREATE TABLE IF NOT EXISTS used_jti (
        jti            text PRIMARY KEY,
        notice_id      text NOT NULL REFERENCES published_notices (notice_id),
        payload_sha256 text NOT NULL
      );
      """;

  private static final String COLUMNS =
      "notice_id, incident_id, language, title, body, lines, channels, ai_disclosure, published_at";
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final TypeReference<List<String>> STRINGS = new TypeReference<>() {};

  private final HikariDataSource dataSource;
  private final JdbcTemplate jdbc;
  private final TransactionTemplate transactions;

  private PostgresNoticeStore(HikariDataSource dataSource) {
    this.dataSource = dataSource;
    this.jdbc = new JdbcTemplate(dataSource);
    this.transactions = new TransactionTemplate(new DataSourceTransactionManager(dataSource));
    jdbc.execute(SCHEMA);
  }

  /**
   * Connects to {@code url} and creates the tables if needed. Nothing here ever logs or echoes the
   * URL or the password.
   *
   * @throws IllegalArgumentException if {@code url} is not a PostgreSQL JDBC URL
   */
  static PostgresNoticeStore connect(String url, String user, String password) {
    // Hikari echoes a URL its driver refuses, and a URL may carry a password: check it first.
    if (!url.startsWith("jdbc:postgresql:") || Driver.parseURL(url, null) == null) {
      throw new IllegalArgumentException(
          "MESH_NOTICE_DATABASE_URL must be a jdbc:postgresql:// URL");
    }
    HikariConfig config = new HikariConfig();
    config.setPoolName("notice-store");
    config.setJdbcUrl(url);
    config.setUsername(user);
    config.setPassword(password);
    HikariDataSource dataSource = new HikariDataSource(config);
    try {
      return new PostgresNoticeStore(dataSource);
    } catch (RuntimeException e) {
      dataSource.close();
      throw e;
    }
  }

  @Override
  public Published publish(Publication publication) {
    return transactions.execute(status -> publishInTransaction(publication));
  }

  private Published publishInTransaction(Publication publication) {
    NoticeDraft notice = publication.notice();
    String payload = publication.payloadSha256();
    jdbc.update(
        "INSERT INTO published_notices (notice_id, incident_id, action_id, language, title, body,"
            + " lines, channels, ai_disclosure, payload_sha256, published_at)"
            + " VALUES (?, ?, ?, ?, ?, ?, ?::jsonb, ?::jsonb, ?, ?, ?)"
            + " ON CONFLICT (notice_id) DO NOTHING",
        notice.noticeId(),
        notice.incidentId(),
        publication.actionId(),
        notice.language(),
        notice.title(),
        notice.body(),
        JSON.writeValueAsString(notice.lines()),
        JSON.writeValueAsString(notice.channels()),
        notice.aiDisclosure().text(),
        payload,
        OffsetDateTime.ofInstant(publication.publishedAt(), ZoneOffset.UTC));
    String stored =
        jdbc.queryForObject(
            "SELECT payload_sha256 FROM published_notices WHERE notice_id = ?",
            String.class,
            notice.noticeId());
    jdbc.update(
        "INSERT INTO used_jti (jti, notice_id, payload_sha256) VALUES (?, ?, ?)"
            + " ON CONFLICT (jti) DO NOTHING",
        publication.jti(),
        notice.noticeId(),
        payload);
    String bound =
        jdbc.queryForObject(
            "SELECT payload_sha256 FROM used_jti WHERE jti = ?", String.class, publication.jti());
    // Thrown inside the transaction, so it rolls back the rows inserted above.
    if (!payload.equals(bound)) {
      throw new Rejected(JTI_REUSED);
    }
    if (!payload.equals(stored)) {
      throw new Rejected(CONFLICT);
    }
    return jdbc.queryForObject(
            "SELECT " + COLUMNS + " FROM published_notices WHERE notice_id = ?",
            PostgresNoticeStore::entry,
            notice.noticeId())
        .published();
  }

  @Override
  public Optional<Published> redelivered(String jti, String payloadSha256) {
    return jdbc
        .query(
            "SELECT "
                + COLUMNS
                + " FROM used_jti JOIN published_notices USING (notice_id)"
                + " WHERE jti = ? AND used_jti.payload_sha256 = ?",
            PostgresNoticeStore::entry,
            jti,
            payloadSha256)
        .stream()
        .findFirst()
        .map(FeedEntry::published);
  }

  @Override
  public List<FeedEntry> latest(int limit) {
    return jdbc.query(
        "SELECT "
            + COLUMNS
            + " FROM published_notices ORDER BY published_at DESC, notice_id DESC LIMIT ?",
        PostgresNoticeStore::entry,
        limit);
  }

  private static FeedEntry entry(ResultSet row, int index) throws SQLException {
    return new FeedEntry(
        row.getString("notice_id"),
        row.getString("incident_id"),
        row.getString("language"),
        row.getString("title"),
        row.getString("body"),
        JSON.readValue(row.getString("lines"), STRINGS),
        JSON.readValue(row.getString("channels"), STRINGS),
        new NoticeDraft.AiDisclosure(true, row.getString("ai_disclosure")),
        NoticeStore.timestamp(row.getObject("published_at", OffsetDateTime.class).toInstant()));
  }

  @Override
  public void close() {
    dataSource.close();
  }
}
