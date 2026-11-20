package com.jasato.mesh.comms.card;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.nimbusds.jose.JOSEException;
import com.nimbusds.jose.JOSEObjectType;
import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.JWSObject;
import com.nimbusds.jose.Payload;
import com.nimbusds.jose.crypto.ECDSASigner;
import com.nimbusds.jose.crypto.ECDSAVerifier;
import com.nimbusds.jose.jwk.Curve;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.KeyUse;
import com.nimbusds.jose.util.Base64URL;
import java.io.IOException;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.interfaces.ECPrivateKey;
import java.security.spec.PKCS8EncodedKeySpec;
import java.util.Arrays;
import java.util.Base64;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

/**
 * Signs Agent Cards as A2A v1.0 prescribes: an ES256 JWS (RFC 7515) over the RFC 8785 (JCS)
 * canonical card without {@code signatures}, with the protected header {@code {alg, typ: JOSE, kid,
 * jku}}. The {@code kid} is the RFC 7638 thumbprint of the public key, so the JWKS entry and the
 * header can never disagree.
 */
public final class AgentCardSigner {

  // DER prefix of an OpenSSL PKCS#8 P-256 key: [1] publicKey BIT STRING (65 bytes, 0x04 || X || Y).
  private static final byte[] PUBLIC_KEY_PREFIX = {(byte) 0xa1, 0x44, 0x03, 0x42, 0x00, 0x04};
  private static final int PKCS8_P256_LENGTH = 138;
  private static final Pattern PEM =
      Pattern.compile(
          "\\s*-----BEGIN PRIVATE KEY-----([A-Za-z0-9+/=\\s]+)-----END PRIVATE KEY-----\\s*");

  private final ECKey key;

  private AgentCardSigner(ECKey key) {
    this.key = key;
  }

  /**
   * Loads a PEM PKCS#8 EC P-256 private key that embeds its public key, as {@code openssl genpkey}
   * and Python {@code cryptography} write it. Anything else fails closed.
   */
  public static AgentCardSigner fromPem(Path path) throws IOException {
    Matcher pem = PEM.matcher(Files.readString(path, StandardCharsets.US_ASCII));
    if (!pem.matches()) {
      throw new IllegalArgumentException("signing key must be one PEM PKCS#8 PRIVATE KEY");
    }
    return fromPkcs8(Base64.getMimeDecoder().decode(pem.group(1)));
  }

  static AgentCardSigner fromPkcs8(byte[] der) {
    int prefixAt = der.length - 64 - PUBLIC_KEY_PREFIX.length;
    if (der.length != PKCS8_P256_LENGTH
        || !Arrays.equals(
            PUBLIC_KEY_PREFIX,
            Arrays.copyOfRange(der, prefixAt, prefixAt + PUBLIC_KEY_PREFIX.length))) {
      throw new IllegalArgumentException(
          "signing key must be an EC P-256 PKCS#8 key that embeds its public key");
    }
    try {
      ECPrivateKey privateKey =
          (ECPrivateKey) KeyFactory.getInstance("EC").generatePrivate(new PKCS8EncodedKeySpec(der));
      ECKey unnamed =
          new ECKey.Builder(
                  Curve.P_256,
                  Base64URL.encode(Arrays.copyOfRange(der, der.length - 64, der.length - 32)),
                  Base64URL.encode(Arrays.copyOfRange(der, der.length - 32, der.length)))
              .privateKey(privateKey)
              .build();
      ECKey key =
          new ECKey.Builder(unnamed)
              .keyUse(KeyUse.SIGNATURE)
              .algorithm(JWSAlgorithm.ES256)
              .keyID(unnamed.computeThumbprint().toString())
              .build();
      requireMatchingPair(key);
      return new AgentCardSigner(key);
    } catch (GeneralSecurityException | JOSEException e) {
      throw new IllegalArgumentException("signing key is not a usable EC P-256 key", e);
    }
  }

  // The embedded public key is data too: prove it belongs to the private key before publishing it.
  private static void requireMatchingPair(ECKey key) throws JOSEException {
    JWSObject probe = new JWSObject(new JWSHeader(JWSAlgorithm.ES256), new Payload("probe"));
    probe.sign(new ECDSASigner(key));
    if (!probe.verify(new ECDSAVerifier(key.toPublicJWK()))) {
      throw new IllegalArgumentException("signing key embeds a public key that does not match");
    }
  }

  /** RFC 7638 SHA-256 thumbprint of the public key. */
  public String kid() {
    return key.getKeyID();
  }

  /** The JWKS document with the public key only. */
  public Map<String, Object> publicJwks() {
    return new JWKSet(key.toPublicJWK()).toJSONObject(true);
  }

  /**
   * One {@code signatures[]} entry for a card whose canonical form is {@code canonicalCard}.
   *
   * @param jku the URL of the JWKS that holds the public key
   */
  public CardSignature sign(byte[] canonicalCard, URI jku) {
    JWSHeader header =
        new JWSHeader.Builder(JWSAlgorithm.ES256)
            .type(JOSEObjectType.JOSE)
            .keyID(kid())
            .jwkURL(jku)
            .build();
    JWSObject jws = new JWSObject(header, new Payload(canonicalCard));
    try {
      jws.sign(new ECDSASigner(key));
    } catch (JOSEException e) {
      throw new IllegalStateException("could not sign the agent card", e);
    }
    return new CardSignature(header.toBase64URL().toString(), jws.getSignature().toString());
  }

  /**
   * The bytes a card signature covers: the card's JSON without {@code signatures}, with empty
   * strings, arrays and objects removed recursively (as the A2A Python SDK does after proto3 JSON
   * already omitted default values), in RFC 8785 form. The strict mesh parser reads the card first.
   */
  public static byte[] canonicalForm(byte[] cardJson) {
    JsonNode card = CanonicalJson.parse(cardJson);
    if (!(card instanceof ObjectNode object)) {
      throw new IllegalArgumentException("an agent card is a JSON object");
    }
    object.remove("signatures");
    JsonNode cleaned = withoutEmpty(object);
    if (cleaned == null) {
      throw new IllegalArgumentException("an agent card cannot be empty");
    }
    return CanonicalJson.canonicalBytes(cleaned);
  }

  private static JsonNode withoutEmpty(JsonNode node) {
    if (node instanceof ObjectNode object) {
      ObjectNode kept = object.objectNode();
      object
          .properties()
          .forEach(property -> {
            JsonNode value = withoutEmpty(property.getValue());
            if (value != null) {
              kept.set(property.getKey(), value);
            }
          });
      return kept.isEmpty() ? null : kept;
    }
    if (node instanceof ArrayNode array) {
      ArrayNode kept = array.arrayNode();
      array.forEach(item -> {
        JsonNode value = withoutEmpty(item);
        if (value != null) {
          kept.add(value);
        }
      });
      return kept.isEmpty() ? null : kept;
    }
    return node.isString() && node.stringValue().isEmpty() ? null : node;
  }

  /**
   * One {@code AgentCardSignature}: the base64url protected header and signature of a JWS whose
   * payload is detached (the verifier recomputes it from the card).
   */
  public record CardSignature(String protectedHeader, String signature) {}
}
