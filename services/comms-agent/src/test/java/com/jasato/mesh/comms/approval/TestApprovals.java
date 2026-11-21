package com.jasato.mesh.comms.approval;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyFactory;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.spec.PKCS8EncodedKeySpec;
import java.time.Instant;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * Mints approval tokens with the TEST-ONLY approver key of the matrix (the key of
 * src/test/resources/approval/approver-test.jwks.json), as the console signs them.
 */
public final class TestApprovals {

  public static final String KID = "TOKmCzl0qMQ0JpE2DAFm6-t0MuVSPPJHIOGNZgi8sMM";
  private static final Path KEY = ApprovalVerifierTest.FIXTURES.resolve("test-approver-key.pem");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final Base64.Encoder B64 = Base64.getUrlEncoder().withoutPadding();

  private TestApprovals() {}

  /**
   * Valid claims approving {@code notice} for publish_notice under {@code actionId}, issued now.
   */
  public static Map<String, Object> publishNotice(JsonNode notice, String actionId) {
    long now = Instant.now().getEpochSecond();
    Map<String, Object> act = new LinkedHashMap<>();
    act.put("incident_id", notice.path("incident_id").asString());
    act.put("action_id", actionId);
    act.put("skill", "publish_notice");
    act.put(
        "payload_sha256",
        CanonicalJson.sha256Hex(CanonicalJson.parse(JSON.writeValueAsBytes(notice))));
    Map<String, Object> claims = new LinkedHashMap<>();
    claims.put("iss", "https://mesh.jasato.com/console");
    claims.put("sub", "approver-test");
    claims.put("aud", List.of("comms-agent"));
    claims.put("iat", now - 5);
    claims.put("exp", now + 600);
    claims.put("jti", UUID.randomUUID().toString());
    claims.put("roles", List.of("incident-approver"));
    claims.put("act", act);
    return claims;
  }

  /** {@code claims} signed ES256 with the test approver key. */
  public static String sign(Map<String, Object> claims) {
    try {
      String header =
          B64.encodeToString(
              JSON.writeValueAsBytes(Map.of("alg", "ES256", "kid", KID, "typ", "JWT")));
      String payload = B64.encodeToString(JSON.writeValueAsBytes(claims));
      Signature ecdsa = Signature.getInstance("SHA256withECDSAinP1363Format");
      ecdsa.initSign(privateKey());
      ecdsa.update((header + "." + payload).getBytes(StandardCharsets.US_ASCII));
      return header + "." + payload + "." + B64.encodeToString(ecdsa.sign());
    } catch (Exception e) {
      throw new IllegalStateException(e);
    }
  }

  private static PrivateKey privateKey() throws Exception {
    String pem = Files.readString(KEY).replaceAll("-----[A-Z ]+-----|\\s", "");
    return KeyFactory.getInstance("EC")
        .generatePrivate(new PKCS8EncodedKeySpec(Base64.getDecoder().decode(pem)));
  }
}
