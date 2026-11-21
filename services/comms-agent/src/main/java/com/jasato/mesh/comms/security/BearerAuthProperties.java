package com.jasato.mesh.comms.security;

import java.time.Duration;
import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * OAuth2 resource-server settings ({@code mesh.auth.*}). Outside {@code MESH_ENV=local|test},
 * {@code disabled} is refused and {@code issuer} and {@code jwksUrl} are mandatory.
 *
 * @param disabled disables bearer verification (refused outside local and test)
 * @param issuer expected {@code iss} claim (e.g. {@code https://auth.mesh.jasato.com/realms/mesh})
 * @param jwksUrl back-channel JWKS URI fetched to verify RS256 signatures
 * @param audience expected {@code aud} claim (defaults to {@code comms-agent})
 * @param tokenUrl public token endpoint advertised in the signed Agent Card's securitySchemes
 * @param jwksCacheTtl how long the fetched JWKS stays cached (defaults to 5 minutes)
 * @param clockSkew accepted clock skew for {@code exp} and {@code nbf} (defaults to 30 seconds)
 */
@ConfigurationProperties("mesh.auth")
public record BearerAuthProperties(
    boolean disabled,
    String issuer,
    String jwksUrl,
    String audience,
    String tokenUrl,
    Duration jwksCacheTtl,
    Duration clockSkew) {

  public static final String DEFAULT_AUDIENCE = "comms-agent";
  public static final String DEFAULT_TOKEN_URL =
      "https://auth.mesh.jasato.com/realms/mesh/protocol/openid-connect/token";
  public static final Duration DEFAULT_JWKS_CACHE_TTL = Duration.ofMinutes(5);
  public static final Duration DEFAULT_CLOCK_SKEW = Duration.ofSeconds(30);

  public BearerAuthProperties {
    issuer = trimToEmpty(issuer);
    jwksUrl = trimToEmpty(jwksUrl);
    audience = isBlank(audience) ? DEFAULT_AUDIENCE : audience.trim();
    tokenUrl = trimToEmpty(tokenUrl);
    jwksCacheTtl = jwksCacheTtl == null ? DEFAULT_JWKS_CACHE_TTL : jwksCacheTtl;
    clockSkew = clockSkew == null ? DEFAULT_CLOCK_SKEW : clockSkew;
    if (jwksCacheTtl.isZero() || jwksCacheTtl.isNegative()) {
      throw new IllegalArgumentException("mesh.auth.jwks-cache-ttl must be positive");
    }
    if (clockSkew.isNegative()) {
      throw new IllegalArgumentException("mesh.auth.clock-skew must not be negative");
    }
  }

  /** Token URL advertised in the Agent Card's OAuth2 clientCredentials securityScheme. */
  public String effectiveTokenUrl() {
    if (!isBlank(tokenUrl)) {
      return tokenUrl;
    }
    if (!isBlank(issuer)) {
      return issuer.replaceFirst("/+$", "") + "/protocol/openid-connect/token";
    }
    return DEFAULT_TOKEN_URL;
  }

  private static String trimToEmpty(String value) {
    return value == null ? "" : value.trim();
  }

  private static boolean isBlank(String value) {
    return value == null || value.isBlank();
  }
}
