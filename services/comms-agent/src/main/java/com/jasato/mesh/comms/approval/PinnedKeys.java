package com.jasato.mesh.comms.approval;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.nimbusds.jose.JOSEException;
import com.nimbusds.jose.jwk.Curve;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.util.Base64URL;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.interfaces.ECPublicKey;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.regex.Pattern;
import tools.jackson.databind.JsonNode;

/**
 * The approvers' public keys, pinned from a JWKS file read at startup ({@code
 * MESH_APPROVAL_JWKS_FILE}), as the Go ops-agent reads it: every key EC P-256, {@code alg} ES256 or
 * absent, {@code use} sig or absent, coordinates of 32 bytes on the curve and {@code kid} equal to
 * its RFC 7638 thumbprint, so a kid can never name another key; no repeated kid and at least one
 * key. Nothing is ever fetched.
 *
 * @param keys public key by kid
 * @param testOnly whether a key carries {@code "mesh_test_only": true}
 */
public record PinnedKeys(Map<String, ECPublicKey> keys, boolean testOnly) {

  // A file name carrying the token "test" (approver-test.jwks.json), as the ops-agent checks it.
  private static final Pattern TEST_FILE = Pattern.compile("(^|[-_.])test([-_.]|$)");

  public PinnedKeys {
    keys = Map.copyOf(keys);
  }

  /**
   * Reads the pinned JWKS at {@code file}. A test-only key or file name is refused unless {@code
   * testEnvironment} ({@code MESH_ENV} local or test).
   *
   * @throws IllegalStateException if the file is missing, unreadable or test-only out of place
   * @throws IllegalArgumentException if it is not a JWKS of pinned ES256 keys
   */
  public static Map<String, ECPublicKey> load(String file, boolean testEnvironment) {
    if (file == null || file.isBlank()) {
      throw new IllegalStateException("MESH_APPROVAL_JWKS_FILE is required");
    }
    Path path = Path.of(file);
    PinnedKeys pinned;
    try {
      pinned = parse(Files.readAllBytes(path));
    } catch (IOException e) {
      throw new IllegalStateException("MESH_APPROVAL_JWKS_FILE cannot be read", e);
    }
    if (!testEnvironment
        && (pinned.testOnly() || TEST_FILE.matcher(path.getFileName().toString()).find())) {
      throw new IllegalStateException(
          "MESH_APPROVAL_JWKS_FILE is marked test-only (a test token in its file name or a key"
              + " with mesh_test_only): allowed only with MESH_ENV=local or test");
    }
    return pinned.keys();
  }

  /** Parses a JWKS document with the strict JSON parser. */
  public static PinnedKeys parse(byte[] jwks) {
    JsonNode set;
    try {
      set = CanonicalJson.parse(jwks);
    } catch (IllegalArgumentException e) {
      throw new IllegalArgumentException("jwks: not a JWKS document");
    }
    if (!set.path("keys").isArray()) {
      throw new IllegalArgumentException("jwks: not a JWKS document");
    }
    Map<String, ECPublicKey> keys = new LinkedHashMap<>();
    boolean testOnly = false;
    for (int i = 0; i < set.path("keys").size(); i++) {
      JsonNode key = set.path("keys").get(i);
      Map.Entry<String, ECPublicKey> pinned = pin(key, i);
      if (keys.put(pinned.getKey(), pinned.getValue()) != null) {
        throw new IllegalArgumentException("jwks: key " + i + " repeats a kid");
      }
      JsonNode mark = key.path("mesh_test_only");
      if (!mark.isMissingNode() && !mark.isBoolean()) {
        throw new IllegalArgumentException("jwks: key " + i + " has a non-boolean mesh_test_only");
      }
      testOnly |= mark.asBoolean(false);
    }
    if (keys.isEmpty()) {
      throw new IllegalArgumentException("jwks: no keys");
    }
    return new PinnedKeys(keys, testOnly);
  }

  private static Map.Entry<String, ECPublicKey> pin(JsonNode key, int i) {
    if (!"EC".equals(text(key, "kty", i))
        || !"P-256".equals(text(key, "crv", i))
        || !optional(key, "alg", "ES256", i)
        || !optional(key, "use", "sig", i)) {
      throw new IllegalArgumentException("jwks: key " + i + " is not an ES256 signing key");
    }
    byte[] x = Base64Url.decode(text(key, "x", i));
    byte[] y = Base64Url.decode(text(key, "y", i));
    if (x == null || y == null || x.length != 32 || y.length != 32) {
      throw new IllegalArgumentException("jwks: key " + i + " has malformed coordinates");
    }
    ECKey pinned;
    String thumbprint;
    ECPublicKey publicKey;
    try {
      // Nimbus refuses a point that is not on the curve, so no invalid-curve key gets pinned.
      pinned = new ECKey.Builder(Curve.P_256, Base64URL.encode(x), Base64URL.encode(y)).build();
      thumbprint = pinned.computeThumbprint().toString();
      publicKey = pinned.toECPublicKey();
    } catch (JOSEException | RuntimeException e) {
      throw new IllegalArgumentException("jwks: key " + i + " is not on P-256");
    }
    if (!thumbprint.equals(text(key, "kid", i))) {
      throw new IllegalArgumentException("jwks: key " + i + ": kid is not its RFC 7638 thumbprint");
    }
    return Map.entry(thumbprint, publicKey);
  }

  private static String text(JsonNode key, String member, int i) {
    JsonNode value = key.path(member);
    if (!value.isString()) {
      throw new IllegalArgumentException("jwks: key " + i + " needs a string " + member);
    }
    return value.asString();
  }

  private static boolean optional(JsonNode key, String member, String only, int i) {
    return key.path(member).isMissingNode() || only.equals(text(key, member, i));
  }
}
