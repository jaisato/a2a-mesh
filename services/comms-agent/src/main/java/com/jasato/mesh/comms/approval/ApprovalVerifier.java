package com.jasato.mesh.comms.approval;

import com.jasato.mesh.comms.contracts.CanonicalJson;
import com.jasato.mesh.comms.contracts.ContractValidator;
import com.jasato.mesh.comms.contracts.ContractViolationException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.Signature;
import java.security.interfaces.ECPublicKey;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Map;
import tools.jackson.databind.JsonNode;

/**
 * Verifies approval tokens addressed to one agent (the audience) against pinned keys, as the Go
 * ops-agent does and in its order: the compact form is parsed here (strict base64url, three
 * segments, a JSON object header without {@code crit}, a 64-byte R || S signature), the header's
 * {@code jku}, {@code x5u} and {@code jwk} are ignored and nothing is fetched, and the ECDSA check
 * is the JDK's. The jti is returned unchecked: single use is the notice store's job, atomically
 * with the publication. An approval whose one failure is expiry is still {@code approval_expired},
 * but carries its claims ({@link ApprovalException#claims()}) for a read-only redelivery lookup.
 */
public final class ApprovalVerifier {

  /** The rules approval-claims.v1 cannot express (contracts/README.md). */
  public static final Duration MAX_CLOCK_SKEW = Duration.ofSeconds(60);

  public static final long MAX_LIFETIME_SECONDS = 900;
  public static final String APPROVER_ROLE = "incident-approver";

  private static final String CLAIMS = "approval-claims.v1";
  private static final int SIGNATURE_BYTES = 64; // ES256: R || S, 32 bytes each

  private final Map<String, ECPublicKey> keys;
  private final ContractValidator validator;
  private final String audience;
  private final Clock clock;

  /**
   * @param keys pinned public keys by kid ({@link PinnedKeys})
   * @param audience the {@code aud} this agent answers to
   */
  public ApprovalVerifier(
      Map<String, ECPublicKey> keys, ContractValidator validator, String audience, Clock clock) {
    this.keys = Map.copyOf(keys);
    this.validator = validator;
    this.audience = audience;
    this.clock = clock;
  }

  /**
   * The claims of {@code token} when it is signed by a pinned key, valid now and bound to {@code
   * binding}.
   *
   * @throws ApprovalException with the first rule the token breaks
   */
  public ApprovalClaims verify(String token, Binding binding) {
    String[] parts = token.split("\\.", -1);
    if (parts.length != 3) {
      throw reject(Rejection.MALFORMED);
    }
    byte[] payload = Base64Url.decode(parts[1]);
    byte[] signature = Base64Url.decode(parts[2]);
    JsonNode header = header(parts[0]);
    if (payload == null
        || signature == null
        || header == null
        || header.has("crit")
        || signature.length != SIGNATURE_BYTES) {
      throw reject(Rejection.MALFORMED);
    }
    String algorithm = member(header, "alg");
    String kid = member(header, "kid");
    if (!"ES256".equals(algorithm)) {
      throw reject(Rejection.ALGORITHM);
    }
    ECPublicKey key = keys.get(kid);
    if (key == null) {
      throw reject(Rejection.UNKNOWN_KEY);
    }
    if (!signed(key, parts[0] + "." + parts[1], signature)) {
      throw reject(Rejection.SIGNATURE);
    }
    ApprovalClaims claims;
    try {
      claims = validator.read(CLAIMS, payload, ApprovalClaims.class);
    } catch (ContractViolationException e) {
      throw reject(Rejection.CLAIMS);
    }
    check(claims, binding);
    return claims;
  }

  private void check(ApprovalClaims claims, Binding binding) {
    Instant now = clock.instant();
    Rejection broken = broken(claims, binding, now);
    if (!now.isBefore(Instant.ofEpochSecond(claims.exp()).plus(MAX_CLOCK_SKEW))) {
      // Bound but expired: only a read-only lookup of what this jti already did may follow.
      throw new ApprovalException(Rejection.EXPIRED, broken == null ? claims : null);
    }
    if (broken != null) {
      throw reject(broken);
    }
  }

  /** The first rule after expiry that {@code claims} break, or null. */
  private Rejection broken(ApprovalClaims claims, Binding binding, Instant now) {
    if (Instant.ofEpochSecond(claims.iat()).isAfter(now.plus(MAX_CLOCK_SKEW))) {
      return Rejection.NOT_YET_VALID;
    }
    if (claims.exp() <= claims.iat() || claims.exp() - claims.iat() > MAX_LIFETIME_SECONDS) {
      return Rejection.LIFETIME;
    }
    if (!claims.aud().contains(audience)) {
      return Rejection.AUDIENCE;
    }
    if (!claims.roles().contains(APPROVER_ROLE)) {
      return Rejection.ROLE;
    }
    if (!claims.act().skill().equals(binding.skill())) {
      return Rejection.SKILL;
    }
    if (!claims.act().actionId().equals(binding.actionId())) {
      return Rejection.ACTION;
    }
    if (!claims.act().incidentId().equals(binding.incidentId())) {
      return Rejection.INCIDENT;
    }
    if (!claims.act().payloadSha256().equals(binding.payloadSha256())) {
      return Rejection.PAYLOAD;
    }
    return null;
  }

  /** The header as a JSON object (strict parser: no duplicate member), or null. */
  private static JsonNode header(String segment) {
    byte[] bytes = Base64Url.decode(segment);
    if (bytes == null) {
      return null;
    }
    try {
      JsonNode header = CanonicalJson.parse(bytes);
      return header.isObject() ? header : null;
    } catch (IllegalArgumentException e) {
      return null;
    }
  }

  /**
   * A header string member; absent or null reads as empty, as in Go, any other type is malformed.
   */
  private static String member(JsonNode header, String name) {
    JsonNode value = header.path(name);
    if (value.isMissingNode() || value.isNull()) {
      return "";
    }
    if (!value.isString()) {
      throw reject(Rejection.MALFORMED);
    }
    return value.asString();
  }

  private static boolean signed(ECPublicKey key, String signingInput, byte[] signature) {
    try {
      Signature ecdsa = Signature.getInstance("SHA256withECDSAinP1363Format");
      ecdsa.initVerify(key);
      ecdsa.update(signingInput.getBytes(StandardCharsets.US_ASCII));
      return ecdsa.verify(signature);
    } catch (GeneralSecurityException e) {
      return false;
    }
  }

  private static ApprovalException reject(Rejection rejection) {
    return new ApprovalException(rejection);
  }
}
