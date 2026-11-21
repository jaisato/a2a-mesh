package com.jasato.mesh.comms.security;

import com.nimbusds.jose.Algorithm;
import com.nimbusds.jose.JOSEException;
import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.crypto.RSASSAVerifier;
import com.nimbusds.jose.jwk.JWK;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.KeyUse;
import com.nimbusds.jose.jwk.RSAKey;
import com.nimbusds.jwt.JWT;
import com.nimbusds.jwt.JWTClaimsSet;
import com.nimbusds.jwt.JWTParser;
import com.nimbusds.jwt.SignedJWT;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.text.ParseException;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Date;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * Verifies Keycloak RS256 Bearer JWTs against the realm JWKS with pinned algorithm, cached JWKS,
 * rate-limited unknown-{@code kid} refresh (5 s minimum interval), and strict claim checks.
 */
public class BearerTokenVerifier {

  static final Duration DEFAULT_UNKNOWN_KID_REFRESH_INTERVAL = Duration.ofSeconds(5);
  private static final Duration HTTP_TIMEOUT = Duration.ofSeconds(10);
  private static final Pattern TOKEN_CHARSET = Pattern.compile("^[A-Za-z0-9._~+/=-]{1,16384}$");

  private final URI jwksUri;
  private final String issuer;
  private final String audience;
  private final Duration jwksCacheTtl;
  private final Duration unknownKidRefreshInterval;
  private final Duration clockSkew;
  private final Clock clock;
  private final HttpClient http;

  private final Object cacheLock = new Object();
  private volatile Map<String, JWK> cachedKeys = Map.of();
  private volatile Instant cacheExpires = Instant.EPOCH;
  private volatile Instant lastRefresh = Instant.EPOCH;

  public BearerTokenVerifier(
      URI jwksUri,
      String issuer,
      String audience,
      Duration jwksCacheTtl,
      Duration clockSkew,
      Clock clock) {
    this(
        jwksUri,
        issuer,
        audience,
        jwksCacheTtl,
        DEFAULT_UNKNOWN_KID_REFRESH_INTERVAL,
        clockSkew,
        clock,
        HttpClient.newBuilder()
            .connectTimeout(HTTP_TIMEOUT)
            .followRedirects(HttpClient.Redirect.NEVER)
            .build());
  }

  public BearerTokenVerifier(
      URI jwksUri,
      String issuer,
      String audience,
      Duration jwksCacheTtl,
      Duration unknownKidRefreshInterval,
      Duration clockSkew,
      Clock clock,
      HttpClient http) {
    this.jwksUri = jwksUri;
    this.issuer = issuer.replaceFirst("/+$", "");
    this.audience = audience;
    this.jwksCacheTtl = jwksCacheTtl;
    this.unknownKidRefreshInterval = unknownKidRefreshInterval;
    this.clockSkew = clockSkew;
    this.clock = clock;
    this.http = http;
  }

  /** Verifies an HTTP {@code Authorization} header value. */
  public AuthenticatedCaller verifyHeader(String authorization) {
    if (authorization == null || authorization.isBlank()) {
      throw new BearerAuthException(401, "missing_bearer");
    }
    String trimmed = authorization.trim();
    int split = indexOfWhitespace(trimmed);
    if (split <= 0) {
      throw new BearerAuthException(401, "invalid_scheme");
    }
    String scheme = trimmed.substring(0, split);
    if (!"bearer".equalsIgnoreCase(scheme)) {
      throw new BearerAuthException(401, "invalid_scheme");
    }
    String token = trimmed.substring(split + 1).trim();
    if (token.isEmpty() || indexOfWhitespace(token) >= 0) {
      throw new BearerAuthException(401, "token_malformed");
    }
    return verifyToken(token);
  }

  /** Verifies a compact RS256 JWT string against the cached realm JWKS. */
  public AuthenticatedCaller verifyToken(String token) {
    if (token == null || !TOKEN_CHARSET.matcher(token).matches() || dotCount(token) != 2) {
      throw new BearerAuthException(401, "token_malformed");
    }
    JWT parsed;
    try {
      parsed = JWTParser.parse(token);
    } catch (ParseException e) {
      throw new BearerAuthException(401, "token_malformed");
    }
    if (!(parsed instanceof SignedJWT jwt)) {
      throw new BearerAuthException(401, "disallowed_algorithm");
    }
    JWSHeader header = jwt.getHeader();
    if (!JWSAlgorithm.RS256.equals(header.getAlgorithm())) {
      throw new BearerAuthException(401, "disallowed_algorithm");
    }
    String kid = header.getKeyID();
    if (kid == null || kid.isBlank()) {
      throw new BearerAuthException(401, "missing_kid");
    }
    JWK jwk = lookupKey(kid);
    KeyUse use = jwk.getKeyUse();
    if (use != null && !KeyUse.SIGNATURE.equals(use)) {
      throw new BearerAuthException(401, "invalid_jwk_use");
    }
    Algorithm jwkAlg = jwk.getAlgorithm();
    if (jwkAlg != null && !JWSAlgorithm.RS256.equals(jwkAlg)) {
      throw new BearerAuthException(401, "jwk_alg_mismatch");
    }
    if (!(jwk instanceof RSAKey rsaKey)) {
      throw new BearerAuthException(401, "invalid_token");
    }
    try {
      if (rsaKey.toRSAPublicKey().getModulus().bitLength() < 2048
          || !jwt.verify(new RSASSAVerifier(rsaKey))) {
        throw new BearerAuthException(401, "invalid_token");
      }
    } catch (JOSEException e) {
      throw new BearerAuthException(401, "invalid_token");
    }
    JWTClaimsSet claims;
    try {
      claims = jwt.getJWTClaimsSet();
    } catch (ParseException e) {
      throw new BearerAuthException(401, "token_malformed");
    }
    return validateClaims(claims);
  }

  private AuthenticatedCaller validateClaims(JWTClaimsSet claims) {
    String tokenIssuer = claims.getIssuer();
    if (tokenIssuer == null || !issuer.equals(tokenIssuer.replaceFirst("/+$", ""))) {
      throw new BearerAuthException(401, "invalid_issuer");
    }
    List<String> audiences = claims.getAudience();
    if (audiences == null || !audiences.contains(audience)) {
      throw new BearerAuthException(401, "invalid_audience");
    }
    Instant now = clock.instant();
    Date exp = claims.getExpirationTime();
    if (exp == null) {
      throw new BearerAuthException(401, "invalid_token");
    }
    if (now.isAfter(exp.toInstant().plus(clockSkew))) {
      throw new BearerAuthException(401, "token_expired");
    }
    Date iat = claims.getIssueTime();
    if (iat == null) {
      throw new BearerAuthException(401, "invalid_token");
    }
    if (now.isBefore(iat.toInstant().minus(clockSkew))) {
      throw new BearerAuthException(401, "token_not_yet_valid");
    }
    Date nbf = claims.getNotBeforeTime();
    if (nbf != null && now.isBefore(nbf.toInstant().minus(clockSkew))) {
      throw new BearerAuthException(401, "token_not_yet_valid");
    }
    String sub = claims.getSubject();
    if (sub == null || sub.isBlank()) {
      throw new BearerAuthException(401, "missing_subject");
    }
    String subject = sub.trim();
    String clientId = extractClientId(claims, subject);
    Set<String> scopes = parseScopes(claims.getClaim("scope"));
    return new AuthenticatedCaller(subject, clientId, scopes);
  }

  private static String extractClientId(JWTClaimsSet claims, String fallback) {
    Object azp = claims.getClaim("azp");
    if (azp instanceof String value && !value.isBlank()) {
      return value.trim();
    }
    Object cid = claims.getClaim("client_id");
    if (cid instanceof String value && !value.isBlank()) {
      return value.trim();
    }
    return fallback;
  }

  private static Set<String> parseScopes(Object raw) {
    if (!(raw instanceof String text) || text.isBlank()) {
      return Set.of();
    }
    Set<String> scopes = new HashSet<>();
    for (String part : text.trim().split("\\s+")) {
      if (!part.isEmpty()) {
        scopes.add(part);
      }
    }
    return Set.copyOf(scopes);
  }

  private JWK lookupKey(String kid) {
    Instant now = clock.instant();
    Map<String, JWK> snapshot = cachedKeys;
    if (now.isBefore(cacheExpires)) {
      JWK hit = snapshot.get(kid);
      if (hit != null) {
        return hit;
      }
    }
    synchronized (cacheLock) {
      now = clock.instant();
      boolean expired = !now.isBefore(cacheExpires);
      boolean missing = !cachedKeys.containsKey(kid);
      boolean refreshAllowed =
          lastRefresh.equals(Instant.EPOCH)
              || !Duration.between(lastRefresh, now).minus(unknownKidRefreshInterval).isNegative();
      if (expired || (missing && refreshAllowed)) {
        refreshJwks();
      }
      JWK hit = cachedKeys.get(kid);
      if (hit == null) {
        throw new BearerAuthException(401, "unknown_kid");
      }
      return hit;
    }
  }

  private void refreshJwks() {
    HttpRequest request =
        HttpRequest.newBuilder(jwksUri)
            .timeout(HTTP_TIMEOUT)
            .header("Accept", "application/json")
            .GET()
            .build();
    try {
      HttpResponse<String> response = http.send(request, HttpResponse.BodyHandlers.ofString());
      if (response.statusCode() != 200) {
        throw new BearerAuthException(401, "jwks_unavailable");
      }
      JWKSet jwkSet = JWKSet.parse(response.body());
      Map<String, JWK> loaded = new HashMap<>();
      for (JWK key : jwkSet.getKeys()) {
        if (key.getKeyID() != null && !key.getKeyID().isBlank()) {
          loaded.put(key.getKeyID(), key);
        }
      }
      Instant now = clock.instant();
      cachedKeys = Map.copyOf(loaded);
      cacheExpires = now.plus(jwksCacheTtl);
    } catch (BearerAuthException e) {
      throw e;
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
      throw new BearerAuthException(401, "jwks_unavailable");
    } catch (IOException | ParseException e) {
      throw new BearerAuthException(401, "jwks_unavailable");
    } finally {
      // Rate-limit retries during IdP outages too, not only on successful JWKS loads.
      lastRefresh = clock.instant();
    }
  }

  private static int indexOfWhitespace(String value) {
    for (int i = 0; i < value.length(); i++) {
      if (Character.isWhitespace(value.charAt(i))) {
        return i;
      }
    }
    return -1;
  }

  private static int dotCount(String value) {
    int count = 0;
    for (int i = 0; i < value.length(); i++) {
      if (value.charAt(i) == '.') {
        count++;
      }
    }
    return count;
  }
}
