package com.jasato.mesh.comms.security;

import java.net.URI;
import java.time.Clock;
import java.util.Set;
import org.a2aproject.sdk.server.auth.TaskAuthorizationProvider;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * Wires OAuth2 Bearer verification and caller-scoped task authorization for {@code comms-agent},
 * failing closed at startup outside {@code MESH_ENV=local|test}.
 */
@Configuration(proxyBeanMethods = false)
public class SecurityConfig {

  private static final Set<String> NON_PRODUCTION = Set.of("local", "test");
  private static final Set<String> HTTP_SCHEMES = Set.of("http", "https");

  @Bean
  TaskAuthorizationProvider taskAuthorizationProvider(
      BearerAuthProperties auth, @Value("${mesh.env:production}") String env) {
    validate(auth, env);
    return new CallerTaskAuthorizationProvider(auth.disabled());
  }

  @Bean
  BearerAuthFilter bearerAuthFilter(
      BearerAuthProperties auth, Clock clock, @Value("${mesh.env:production}") String env) {
    validate(auth, env);
    if (auth.disabled()) {
      return BearerAuthFilter.disabled();
    }
    URI jwksUri = parseHttpUri("mesh.auth.jwks-url", auth.jwksUrl());
    BearerTokenVerifier verifier =
        new BearerTokenVerifier(
            jwksUri, auth.issuer(), auth.audience(), auth.jwksCacheTtl(), auth.clockSkew(), clock);
    return new BearerAuthFilter(verifier);
  }

  static void validate(BearerAuthProperties auth, String env) {
    if (auth.disabled()) {
      if (!NON_PRODUCTION.contains(env)) {
        throw new IllegalStateException(
            "MESH_AUTH_DISABLED=true is refused when MESH_ENV is "
                + env
                + " (allowed only in local or test)");
      }
      return;
    }
    if (auth.issuer().isBlank()) {
      throw new IllegalArgumentException(
          "mesh.auth.issuer (MESH_AUTH_ISSUER) is required when authentication is enabled");
    }
    parseHttpUri("mesh.auth.issuer", auth.issuer());
    if (auth.jwksUrl().isBlank()) {
      throw new IllegalArgumentException(
          "mesh.auth.jwks-url (MESH_AUTH_JWKS_URL) is required when authentication is enabled");
    }
    parseHttpUri("mesh.auth.jwks-url", auth.jwksUrl());
  }

  private static URI parseHttpUri(String name, String raw) {
    URI uri;
    try {
      uri = URI.create(raw);
    } catch (IllegalArgumentException e) {
      throw new IllegalArgumentException(name + " must be a valid http(s) URL", e);
    }
    if (uri.isOpaque()
        || uri.getHost() == null
        || !HTTP_SCHEMES.contains(uri.getScheme())
        || uri.getRawQuery() != null
        || uri.getRawFragment() != null
        || uri.getRawUserInfo() != null) {
      throw new IllegalArgumentException(
          name + " must be an http(s) URL without query, fragment or credentials");
    }
    return uri;
  }
}
