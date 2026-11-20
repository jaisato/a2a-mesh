package com.jasato.mesh.comms.contracts;

import java.io.IOException;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import org.erdtman.jcs.JsonCanonicalizer;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * RFC 8785 (JCS) hashing: {@code payload_sha256} in an approval token is always the SHA-256 of the
 * canonical form of the exact payload the human approved.
 */
public final class CanonicalJson {

  private static final JsonMapper JSON = JsonMapper.builder().build();

  private CanonicalJson() {}

  /** Lowercase hex SHA-256 of the RFC 8785 canonical UTF-8 form of {@code payload}. */
  public static String sha256Hex(JsonNode payload) {
    try {
      byte[] canonical = new JsonCanonicalizer(JSON.writeValueAsString(payload)).getEncodedUTF8();
      return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(canonical));
    } catch (IOException e) {
      throw new IllegalArgumentException("payload cannot be canonicalised", e);
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException("the JVM must provide SHA-256", e);
    }
  }
}
