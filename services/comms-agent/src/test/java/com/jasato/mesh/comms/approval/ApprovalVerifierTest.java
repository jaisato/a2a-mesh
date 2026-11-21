package com.jasato.mesh.comms.approval;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.jasato.mesh.comms.contracts.ContractValidator;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * The verification matrix every verifier of the mesh must agree on (Go, Python and Java), the
 * publish_notice approval Go minted and the PR 8 open_ticket vector.
 */
class ApprovalVerifierTest {

  static final Path FIXTURES = Path.of("..", "..", "contracts", "fixtures", "approval-signing");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final ContractValidator VALIDATOR = new ContractValidator();

  static Stream<Arguments> matrix() throws Exception {
    JsonNode matrix = fixture("matrix.json");
    assertThat(matrix.path("cases")).hasSize(42);
    return matrix.path("cases").valueStream().map(c -> Arguments.of(c.path("name").asString(), c));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("matrix")
  void agreesWithEveryCaseOfTheSharedMatrix(String name, JsonNode c) throws Exception {
    JsonNode matrix = fixture("matrix.json");
    ApprovalVerifier verifier =
        verifier(matrix.path("jwks"), c.path("audience").asString(), c.path("now").asLong());
    Binding binding =
        new Binding(
            c.path("skill").asString(),
            c.path("action_id").asString(),
            c.path("incident_id").asString(),
            sha256(matrix.path("payloads").path(c.path("payload").asString())));

    String outcome;
    boolean lookup = false;
    try {
      verifier.verify(c.path("token").asString(), binding);
      outcome = "ok";
    } catch (ApprovalException e) {
      outcome = e.rejection().code();
      lookup = e.claims().isPresent();
    }

    assertThat(outcome).isEqualTo(c.path("want").asString());
    assertThat(lookup).as("lookup").isEqualTo(c.path("lookup").asBoolean());
  }

  @Test
  void verifiesThePublishNoticeApprovalMintedInGo() throws Exception {
    JsonNode go = fixture("go-approval.json");
    JsonNode notice =
        JSON.readTree(
            Files.readAllBytes(
                FIXTURES.resolveSibling(Path.of("notice-draft.v1", "valid", "r2n-ca.json"))));
    assertThat(go.path("notice")).isEqualTo(notice);
    String payload = sha256(go.path("notice"));
    assertThat(payload).isEqualTo(go.path("payload_sha256").asString());

    ApprovalClaims claims =
        verifier(fixture("matrix.json").path("jwks"), "comms-agent", go.path("now").asLong())
            .verify(
                go.path("approval").asString(),
                new Binding(
                    "publish_notice",
                    "act-r2n-notice-ca",
                    notice.path("incident_id").asString(),
                    payload));

    assertThat(claims.jti()).isEqualTo("3f9d2c71-8b4e-4a6d-9c1f-2e7b5a8d4c60");
    assertThat(claims.aud()).containsExactly("comms-agent");
    assertThat(claims.act().payloadSha256()).isEqualTo(payload);
  }

  @Test
  void verifiesTheOpenTicketVectorForTheOpsAudience() throws Exception {
    JsonNode vectors = fixture("vectors.json");
    JsonNode proposal = vectors.path("proposal");
    String payload = sha256(proposal);
    assertThat(payload).isEqualTo(vectors.path("payload_sha256").asString());
    Binding binding =
        new Binding(
            "open_ticket",
            proposal.path("action_id").asString(),
            proposal.path("incident_id").asString(),
            payload);

    ApprovalClaims claims =
        verifier(vectors.path("jwks"), "ops-agent", vectors.path("now").asLong())
            .verify(vectors.path("approval").asString(), binding);

    assertThat(claims.jti()).isEqualTo("0b6f1847-389a-4fe0-bb49-0774600d1a09");
    assertThatThrownBy(() ->
            verifier(vectors.path("jwks"), "comms-agent", vectors.path("now").asLong())
                .verify(vectors.path("approval").asString(), binding))
        .isInstanceOf(ApprovalException.class)
        .hasMessage("approval_audience");
  }

  @ParameterizedTest
  @ValueSource(
      strings = {
        "", // empty header
        "WyJFUzI1NiJd", // ["ES256"]: not an object
        "eyJhbGciOjF9", // {"alg":1}
        "eyJhbGciOiJFUzI1NiIsImtpZCI6MX0", // {"alg":"ES256","kid":1}
        "eyJhbGciOiJFUzI1NiIsImFsZyI6IkVTMjU2In0", // duplicate alg
        "eyJhbGciOiJFUzI1NiJ9=", // padded
        "eyJhbGciOiJFUzI1NiIsImtpZCI6IngifR", // {"alg":"ES256","kid":"x"}, trailing bits set
        "eyJhbGciOiJFUzI1NiIsImtpZCI6Ij8/In0" // standard, not url-safe, alphabet
      })
  void aHeaderThatIsNotAPlainJsonObjectIsMalformed(String header) throws Exception {
    JsonNode valid = fixture("matrix.json").path("cases").get(0);
    String[] parts = valid.path("token").asString().split("\\.");

    assertThat(rejection(header + "." + parts[1] + "." + parts[2])).isEqualTo("approval_malformed");
  }

  @Test
  void aMissingOrNullAlgorithmOrKeyIdIsNotMalformed() throws Exception {
    JsonNode valid = fixture("matrix.json").path("cases").get(0);
    String[] parts = valid.path("token").asString().split("\\.");

    assertThat(rejection("e30." + parts[1] + "." + parts[2])).isEqualTo("approval_algorithm");
    assertThat(rejection("eyJhbGciOm51bGx9." + parts[1] + "." + parts[2]))
        .isEqualTo("approval_algorithm");
    assertThat(rejection("eyJhbGciOiJFUzI1NiIsImtpZCI6bnVsbH0." + parts[1] + "." + parts[2]))
        .isEqualTo("approval_unknown_key");
    assertThat(rejection("x.y.")).isEqualTo("approval_malformed");
  }

  private static String rejection(String token) throws Exception {
    JsonNode c = fixture("matrix.json").path("cases").get(0);
    try {
      verifier(fixture("matrix.json").path("jwks"), "ops-agent", c.path("now").asLong())
          .verify(token, new Binding("open_ticket", "act-r2n-ticket", "rp-1", "0".repeat(64)));
      return "ok";
    } catch (ApprovalException e) {
      return e.rejection().code();
    }
  }

  static ApprovalVerifier verifier(JsonNode jwks, String audience, long now) {
    Map<String, java.security.interfaces.ECPublicKey> keys =
        PinnedKeys.parse(JSON.writeValueAsBytes(jwks)).keys();
    return new ApprovalVerifier(
        keys, VALIDATOR, audience, Clock.fixed(Instant.ofEpochSecond(now), ZoneOffset.UTC));
  }

  static String sha256(JsonNode payload) {
    return CanonicalJson.sha256Hex(CanonicalJson.parse(JSON.writeValueAsBytes(payload)));
  }

  static JsonNode fixture(String name) throws Exception {
    return JSON.readTree(Files.readAllBytes(FIXTURES.resolve(name)));
  }

  @Test
  void reasonCodesAreTheGoCodes() {
    assertThat(Stream.of(Rejection.values()).map(Rejection::code).toList())
        .isEqualTo(
            List.of(
                "approval_malformed",
                "approval_algorithm",
                "approval_unknown_key",
                "approval_signature",
                "approval_claims",
                "approval_expired",
                "approval_not_yet_valid",
                "approval_lifetime",
                "approval_audience",
                "approval_role",
                "approval_skill",
                "approval_action",
                "approval_incident",
                "approval_payload",
                "approval_jti_reused"));
  }
}
