package com.jasato.mesh.comms.approval;

import java.util.Base64;
import java.util.regex.Pattern;

/**
 * Strict base64url without padding, as Go's {@code RawURLEncoding.Strict()}: the JDK decoder also
 * takes padding and ignores the unused trailing bits, which would let one value have many forms.
 */
final class Base64Url {

  private static final Pattern ALPHABET = Pattern.compile("[A-Za-z0-9_-]*");
  private static final Base64.Encoder ENCODER = Base64.getUrlEncoder().withoutPadding();

  private Base64Url() {}

  /** The decoded bytes, or {@code null} unless {@code text} is their only encoding. */
  static byte[] decode(String text) {
    if (!ALPHABET.matcher(text).matches() || text.length() % 4 == 1) {
      return null;
    }
    byte[] bytes = Base64.getUrlDecoder().decode(text);
    return ENCODER.encodeToString(bytes).equals(text) ? bytes : null;
  }
}
