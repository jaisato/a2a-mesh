package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.catchThrowable;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.testcontainers.postgresql.PostgreSQLContainer;
import org.testcontainers.utility.DockerImageName;

/**
 * The Postgres store against a disposable PostgreSQL in Docker (Testcontainers), in the image that
 * docker/versions.env pins: scripts/test-java.sh passes it as COMMS_TEST_POSTGRES_IMAGE together
 * with the Docker socket. Each test gets its own database, so each one also creates the schema.
 */
class PostgresNoticeStoreTest extends NoticeStoreContract {

  private static final AtomicInteger DATABASES = new AtomicInteger();
  private static PostgreSQLContainer postgres;

  private final List<PostgresNoticeStore> opened = new ArrayList<>();

  @BeforeAll
  static void startPostgres() {
    String image = System.getenv("COMMS_TEST_POSTGRES_IMAGE");
    if (image == null || !image.contains("@sha256:")) {
      throw new IllegalStateException(
          "COMMS_TEST_POSTGRES_IMAGE is not set: run the tests with scripts/test-java.sh");
    }
    // Testcontainers reads repository@sha256:digest; the tag in between is only a label.
    postgres =
        new PostgreSQLContainer(
            DockerImageName.parse(image.replaceFirst(":[^:@/]+@", "@"))
                .asCompatibleSubstituteFor("postgres"));
    postgres.start();
  }

  @AfterAll
  static void stopPostgres() {
    if (postgres != null) {
      postgres.stop();
    }
  }

  @AfterEach
  void closeStores() {
    opened.forEach(PostgresNoticeStore::close);
  }

  @Override
  NoticeStore store() {
    String database = "notices_" + DATABASES.incrementAndGet();
    execute(postgres.getJdbcUrl(), "CREATE DATABASE " + database);
    PostgresNoticeStore store =
        PostgresNoticeStore.connect(url(database), postgres.getUsername(), postgres.getPassword());
    opened.add(store);
    return store;
  }

  @Override
  int rows(NoticeStore store, String noticeId) {
    String database = "notices_" + DATABASES.get();
    try (Connection connection =
            DriverManager.getConnection(
                url(database), postgres.getUsername(), postgres.getPassword());
        Statement statement = connection.createStatement();
        ResultSet count =
            statement.executeQuery(
                "SELECT count(*) FROM published_notices WHERE notice_id = '" + noticeId + "'")) {
      count.next();
      return count.getInt(1);
    } catch (SQLException e) {
      throw new IllegalStateException(e);
    }
  }

  @Test
  void createsTheSchemaOnceAndKeepsWhatWasPublished() {
    NoticeStore first = store();
    first.publish(publication(notice("Delays on R2N."), jti(), FIRST));
    List<NoticeService.Drafted> drafts =
        List.of(
            new NoticeService.Drafted(
                notice("ntc-restart-ca", "Retards R2N."),
                "llm",
                null,
                new com.jasato.mesh.comms.contracts.Usage(
                    "fake-llm", 100, 40, new java.math.BigDecimal("0.0001"))));
    first.saveDrafted("msg-restart-1", "sha-restart", drafts, FIRST);
    String database = "notices_" + DATABASES.get();

    PostgresNoticeStore again =
        PostgresNoticeStore.connect(url(database), postgres.getUsername(), postgres.getPassword());
    opened.add(again);

    assertThat(again.latest(20)).hasSize(1);
    assertThat(again.findDrafted("msg-restart-1", "sha-restart")).contains(drafts);
  }

  @Test
  void neverEchoesTheUrlOrThePassword() {
    for (String url :
        new String[] {
          "jdbc:mysql://db/x?password=s3cret", "jdbc:postgresql://db:99999/x?password=s3cret"
        }) {
      assertThatIllegalArgumentException()
          .isThrownBy(() -> PostgresNoticeStore.connect(url, "u", "s3cret"))
          .withMessage("MESH_NOTICE_DATABASE_URL must be a jdbc:postgresql:// URL");
    }
    Throwable unreachable =
        catchThrowable(() ->
            PostgresNoticeStore.connect(
                "jdbc:postgresql://127.0.0.1:1/x?password=s3cret&connectTimeout=2", "u", "s3cret"));
    assertThat(unreachable).isNotNull();
    for (Throwable cause = unreachable; cause != null; cause = cause.getCause()) {
      assertThat(String.valueOf(cause.getMessage())).doesNotContain("s3cret");
    }
  }

  private static String url(String database) {
    return postgres.getJdbcUrl().replaceFirst("/[^/?]+(\\?|$)", "/" + database + "$1");
  }

  private static void execute(String url, String sql) {
    try (Connection connection =
            DriverManager.getConnection(url, postgres.getUsername(), postgres.getPassword());
        Statement statement = connection.createStatement()) {
      statement.execute(sql);
    } catch (SQLException e) {
      throw new IllegalStateException(e);
    }
  }
}
