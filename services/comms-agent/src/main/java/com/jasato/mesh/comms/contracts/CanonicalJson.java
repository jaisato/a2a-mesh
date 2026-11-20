package com.jasato.mesh.comms.contracts;

import java.io.IOException;
import java.math.BigDecimal;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import org.erdtman.jcs.JsonCanonicalizer;
import org.erdtman.jcs.NumberToJSON;
import tools.jackson.core.JacksonException;
import tools.jackson.core.StreamReadFeature;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * RFC 8785 (JCS) hashing: {@code payload_sha256} in an approval token is always the SHA-256 of the
 * canonical form of the exact payload the human approved. Verify a received payload with {@code
 * sha256Hex(parse(json))}: {@link #parse} keeps every number exact and refuses duplicate keys, and
 * {@link #sha256Hex} refuses any number whose canonical form would not denote the same value.
 */
public final class CanonicalJson {

  /** Largest integer a double holds exactly together with its neighbours: 2^53 - 1. */
  public static final long MAX_SAFE_INTEGER = (1L << 53) - 1;

  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final JsonMapper EXACT =
      JsonMapper.builder()
          .enable(
              DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS,
              DeserializationFeature.USE_BIG_INTEGER_FOR_INTS)
          .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION)
          .build();

  private CanonicalJson() {}

  /** Parses untrusted JSON keeping every number as written; duplicate keys are refused. */
  public static JsonNode parse(String json) {
    try {
      return EXACT.readTree(json);
    } catch (JacksonException | NumberFormatException e) {
      throw new NonCanonicalJsonException("malformed JSON, duplicate key or unparseable number", e);
    }
  }

  /** Lowercase hex SHA-256 of the RFC 8785 canonical UTF-8 form of {@code payload}. */
  public static String sha256Hex(JsonNode payload) {
    try {
      requireExact(payload);
      byte[] canonical = new JsonCanonicalizer(JSON.writeValueAsString(payload)).getEncodedUTF8();
      return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(canonical));
    } catch (IOException e) {
      throw new NonCanonicalJsonException("payload cannot be canonicalised", e);
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException("the JVM must provide SHA-256", e);
    }
  }

  private static void requireExact(JsonNode node) throws IOException {
    if (node.isNumber() && !exact(node)) {
      throw new NonCanonicalJsonException("number outside what a double carries exactly");
    }
    for (JsonNode child : node) {
      requireExact(child);
    }
  }

  // Within +/-(2^53 - 1) and, unless already a double, equal to the value of its canonical (ES6
  // shortest round-trip) form as erdtman writes it. NaN and infinities fail the range test.
  private static boolean exact(JsonNode number) throws IOException {
    if (number.isDouble() || number.isFloat()) {
      return Math.abs(number.doubleValue()) <= MAX_SAFE_INTEGER;
    }
    BigDecimal written = number.decimalValue();
    double value = written.doubleValue();
    return Math.abs(value) <= MAX_SAFE_INTEGER
        && written.compareTo(new BigDecimal(NumberToJSON.serializeNumber(value))) == 0;
  }
}
