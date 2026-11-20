package com.jasato.mesh.comms.contracts;

import java.io.IOException;
import java.math.BigDecimal;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.Map;
import org.erdtman.jcs.JsonCanonicalizer;
import org.erdtman.jcs.NumberToJSON;
import tools.jackson.core.JacksonException;
import tools.jackson.core.JsonParser;
import tools.jackson.core.JsonToken;
import tools.jackson.core.StreamReadFeature;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * The strict JSON parser and RFC 8785 (JCS) hashing. {@code payload_sha256} in an approval token is
 * always the SHA-256 of the canonical form of the exact payload the human approved, so two
 * different payloads must never share a canonical form. Verify a received payload with {@code
 * sha256Hex(parse(bytes))}; {@link ContractValidator} uses the same {@link #parse} before
 * validating. Both apply the rules the Python and Go implementations apply, failing with {@link
 * NonCanonicalJsonException}.
 */
public final class CanonicalJson {

  /** Largest integer a double holds exactly together with its neighbours: 2^53 - 1. */
  public static final long MAX_SAFE_INTEGER = (1L << 53) - 1;

  public static final int MAX_DOCUMENT_BYTES = 128 * 1024;
  public static final int MAX_DEPTH = 32;
  public static final int MAX_NUMBER_LENGTH = 100;

  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final JsonMapper EXACT =
      JsonMapper.builder()
          .enable(
              DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS,
              DeserializationFeature.USE_BIG_INTEGER_FOR_INTS)
          .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION)
          .build();

  private CanonicalJson() {}

  /**
   * Parses untrusted JSON: at most {@link #MAX_DOCUMENT_BYTES} of strict UTF-8 (surrogates encoded
   * in UTF-8 included), one value nested at most {@link #MAX_DEPTH} deep, number literals at most
   * {@link #MAX_NUMBER_LENGTH} characters that a double carries exactly, no unpaired surrogate and
   * no duplicate key. Numbers are kept exact (BigDecimal and BigInteger nodes).
   */
  public static JsonNode parse(byte[] json) {
    if (json.length > MAX_DOCUMENT_BYTES) {
      throw new NonCanonicalJsonException("document larger than 128 KiB");
    }
    String text;
    try {
      text =
          StandardCharsets.UTF_8
              .newDecoder()
              .onMalformedInput(CodingErrorAction.REPORT)
              .onUnmappableCharacter(CodingErrorAction.REPORT)
              .decode(ByteBuffer.wrap(json))
              .toString();
    } catch (CharacterCodingException e) {
      throw new NonCanonicalJsonException("invalid UTF-8", e);
    }
    try {
      checkTokens(text);
      return EXACT.readTree(text);
    } catch (JacksonException e) {
      throw new NonCanonicalJsonException("malformed JSON or duplicate key", e);
    }
  }

  private static void checkTokens(String text) {
    try (JsonParser parser = EXACT.createParser(text)) {
      int depth = 0;
      do {
        JsonToken token = parser.nextToken();
        if (token == null) {
          throw new NonCanonicalJsonException("empty document");
        }
        switch (token) {
          case START_OBJECT, START_ARRAY -> {
            if (++depth > MAX_DEPTH) {
              throw new NonCanonicalJsonException("nested deeper than 32");
            }
          }
          case END_OBJECT, END_ARRAY -> depth--;
          case PROPERTY_NAME, VALUE_STRING -> requireNoLoneSurrogate(parser.getText());
          case VALUE_NUMBER_INT, VALUE_NUMBER_FLOAT -> requireExactLiteral(parser.getText());
          default -> {}
        }
      } while (depth > 0);
      if (parser.nextToken() != null) {
        throw new NonCanonicalJsonException("data after the JSON value");
      }
    }
  }

  /** Lowercase hex SHA-256 of the RFC 8785 canonical UTF-8 form of {@code payload}. */
  public static String sha256Hex(JsonNode payload) {
    try {
      return HexFormat.of()
          .formatHex(MessageDigest.getInstance("SHA-256").digest(canonicalBytes(payload)));
    } catch (NoSuchAlgorithmException e) {
      throw new IllegalStateException("the JVM must provide SHA-256", e);
    }
  }

  /** The RFC 8785 canonical UTF-8 form of {@code payload}, with the same exactness checks. */
  public static byte[] canonicalBytes(JsonNode payload) {
    try {
      requireExact(payload);
      return new JsonCanonicalizer(JSON.writeValueAsString(payload)).getEncodedUTF8();
    } catch (IOException e) {
      throw new NonCanonicalJsonException("payload cannot be canonicalised", e);
    }
  }

  // Nodes built in code get the same checks as parsed text.
  private static void requireExact(JsonNode node) throws IOException {
    if (node.isNumber() && !exact(node)) {
      throw new NonCanonicalJsonException("number outside what a double carries exactly");
    }
    if (node.isString()) {
      requireNoLoneSurrogate(node.stringValue());
    }
    for (Map.Entry<String, JsonNode> property : node.properties()) {
      requireNoLoneSurrogate(property.getKey());
    }
    for (JsonNode child : node) {
      requireExact(child);
    }
  }

  private static boolean exact(JsonNode number) throws IOException {
    if (number.isDouble() || number.isFloat()) {
      return Math.abs(number.doubleValue()) <= MAX_SAFE_INTEGER; // already binary; NaN fails
    }
    return exact(number.decimalValue());
  }

  // Within +/-(2^53 - 1) and equal to the value of its canonical (ES6 shortest round-trip) form as
  // erdtman writes it; infinities fail the range test.
  private static boolean exact(BigDecimal written) throws IOException {
    double value = written.doubleValue();
    return Math.abs(value) <= MAX_SAFE_INTEGER
        && written.compareTo(new BigDecimal(NumberToJSON.serializeNumber(value))) == 0;
  }

  private static void requireExactLiteral(String literal) {
    try {
      if (literal.length() > MAX_NUMBER_LENGTH || !exact(new BigDecimal(literal))) {
        throw new NonCanonicalJsonException("number literal that is too long or not exact");
      }
    } catch (IOException | NumberFormatException e) {
      throw new NonCanonicalJsonException("number literal that is too long or not exact", e);
    }
  }

  private static void requireNoLoneSurrogate(String text) {
    for (int i = 0; i < text.length(); i++) {
      char c = text.charAt(i);
      if (Character.isHighSurrogate(c)
          && i + 1 < text.length()
          && Character.isLowSurrogate(text.charAt(i + 1))) {
        i++;
      } else if (Character.isSurrogate(c)) {
        throw new NonCanonicalJsonException("unpaired surrogate");
      }
    }
  }
}
