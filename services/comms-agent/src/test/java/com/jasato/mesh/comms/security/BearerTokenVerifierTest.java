package com.jasato.mesh.comms.security;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.assertThatIllegalStateException;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.crypto.ECDSASigner;
import com.nimbusds.jose.crypto.MACSigner;
import com.nimbusds.jose.crypto.RSASSASigner;
import com.nimbusds.jose.jwk.Curve;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.jwk.JWK;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.KeyUse;
import com.nimbusds.jose.jwk.RSAKey;
import com.nimbusds.jose.jwk.gen.ECKeyGenerator;
import com.nimbusds.jose.jwk.gen.RSAKeyGenerator;
import com.nimbusds.jwt.JWTClaimsSet;
import com.nimbusds.jwt.PlainJWT;
import com.nimbusds.jwt.SignedJWT;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.interfaces.RSAPrivateKey;
import java.security.interfaces.RSAPublicKey;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Date;
import java.util.List;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.a2aproject.sdk.server.auth.TaskOperation;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

class BearerTokenVerifierTest {

  private static final String ISSUER = "https://auth.mesh.jasato.com/realms/mesh";
  private static final String AUDIENCE = "comms-agent";

  private HttpServer jwksServer;
  private URI jwksUri;
  private final AtomicInteger jwksStatus = new AtomicInteger(200);
  private final AtomicInteger jwksCalls = new AtomicInteger();
  private final AtomicReference<String> jwksBody = new AtomicReference<>("{\"keys\":[]}");

  private RSAKey rsaK1;
  private RSAKey rsaEnc;
  private RSAKey rsaWrongAlg;
  private RSAKey rsaStranger;
  private ECKey ecKey;

  @BeforeEach
  void setUp() throws Exception {
    rsaK1 =
        new RSAKeyGenerator(2048)
            .keyID("rsa-k1")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    rsaEnc =
        new RSAKeyGenerator(2048)
            .keyID("rsa-enc")
            .keyUse(KeyUse.ENCRYPTION)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    rsaWrongAlg =
        new RSAKeyGenerator(2048)
            .keyID("rsa-384")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS384)
            .generate();
    rsaStranger =
        new RSAKeyGenerator(2048)
            .keyID("rsa-k1")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    ecKey = new ECKeyGenerator(Curve.P_256).keyID("ec-k1").generate();

    publishKeys(
        rsaK1.toPublicJWK(), rsaEnc.toPublicJWK(), rsaWrongAlg.toPublicJWK(), ecKey.toPublicJWK());

    jwksServer = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    jwksServer.createContext(
        "/certs",
        exchange -> {
          jwksCalls.incrementAndGet();
          byte[] payload = jwksBody.get().getBytes(StandardCharsets.UTF_8);
          exchange.getResponseHeaders().set("Content-Type", "application/json");
          exchange.sendResponseHeaders(jwksStatus.get(), payload.length);
          exchange.getResponseBody().write(payload);
          exchange.close();
        });
    jwksServer.start();
    jwksUri = URI.create("http://127.0.0.1:" + jwksServer.getAddress().getPort() + "/certs");
  }

  @AfterEach
  void tearDown() {
    if (jwksServer != null) {
      jwksServer.stop(0);
    }
    CallerContext.clear();
  }

  @Test
  void acceptsValidRs256TokenAndExtractsCallerAndScopes() throws Exception {
    MutableClock clock = new MutableClock(Instant.parse("2026-11-21T12:00:00Z"));
    BearerTokenVerifier verifier = newVerifier(clock);
    String token =
        signRsa(
            rsaK1,
            "rsa-k1",
            validClaims(clock.instant())
                .claim("azp", "diagnosis-worker")
                .claim("scope", "a2a:draft_notice a2a:publish_notice")
                .build());

    AuthenticatedCaller caller = verifier.verifyHeader("Bearer " + token);

    assertThat(caller.subject()).isEqualTo("svc-worker-1");
    assertThat(caller.clientId()).isEqualTo("diagnosis-worker");
    assertThat(caller.scopes()).containsExactlyInAnyOrder("a2a:draft_notice", "a2a:publish_notice");
    assertThat(caller.hasAnyScope(Set.of("a2a:draft_notice"))).isTrue();
    assertThat(caller.hasAnyScope(Set.of("a2a:open_ticket"))).isFalse();

    // Fallback clientId resolution: client_id claim, then subject.
    String cidToken =
        signRsa(rsaK1, "rsa-k1", validClaims(clock.instant()).claim("client_id", "alt-id").build());
    assertThat(verifier.verifyToken(cidToken).clientId()).isEqualTo("alt-id");

    String subOnly = signRsa(rsaK1, "rsa-k1", validClaims(clock.instant()).build());
    assertThat(verifier.verifyToken(subOnly).clientId()).isEqualTo("svc-worker-1");
  }

  @Test
  void rejectsHeaderSchemeMalformedAndAlgorithmConfusionAttacks() throws Exception {
    MutableClock clock = new MutableClock(Instant.parse("2026-11-21T12:00:00Z"));
    BearerTokenVerifier verifier = newVerifier(clock);
    JWTClaimsSet claims = validClaims(clock.instant()).build();

    assertAuthFailure(() -> verifier.verifyHeader(null), 401, "missing_bearer");
    assertAuthFailure(() -> verifier.verifyHeader("   "), 401, "missing_bearer");
    assertAuthFailure(() -> verifier.verifyHeader("Basic abc"), 401, "invalid_scheme");
    assertAuthFailure(() -> verifier.verifyHeader("Bearer"), 401, "invalid_scheme");
    assertAuthFailure(() -> verifier.verifyHeader("Bearer a b"), 401, "token_malformed");
    assertAuthFailure(() -> verifier.verifyToken("not-a-jwt"), 401, "token_malformed");
    assertAuthFailure(() -> verifier.verifyToken("a.b.c"), 401, "token_malformed");

    // alg: none (PlainJWT).
    String algNone = new PlainJWT(claims).serialize();
    assertAuthFailure(() -> verifier.verifyToken(algNone), 401, "disallowed_algorithm");

    // HS256 symmetric algorithm confusion.
    SignedJWT hs256 =
        new SignedJWT(new JWSHeader.Builder(JWSAlgorithm.HS256).keyID("rsa-k1").build(), claims);
    hs256.sign(new MACSigner("0123456789abcdef0123456789abcdef".getBytes(StandardCharsets.UTF_8)));
    assertAuthFailure(() -> verifier.verifyToken(hs256.serialize()), 401, "disallowed_algorithm");

    // ES256 disallowed when RS256 is pinned.
    SignedJWT es256 =
        new SignedJWT(new JWSHeader.Builder(JWSAlgorithm.ES256).keyID("ec-k1").build(), claims);
    es256.sign(new ECDSASigner(ecKey));
    assertAuthFailure(() -> verifier.verifyToken(es256.serialize()), 401, "disallowed_algorithm");
  }

  @Test
  void rejectsClaimKeyAndSignatureAttacks() throws Exception {
    MutableClock clock = new MutableClock(Instant.parse("2026-11-21T12:00:00Z"));
    Instant now = clock.instant();
    BearerTokenVerifier verifier = newVerifier(clock);

    // Missing kid, unknown kid, forged signature, non-RSA JWK, bad JWK use, JWK alg mismatch.
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, null, validClaims(now).build())),
        401,
        "missing_kid");
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, "missing", validClaims(now).build())),
        401,
        "unknown_kid");
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaStranger, "rsa-k1", validClaims(now).build())),
        401,
        "invalid_token");
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaEnc, "rsa-enc", validClaims(now).build())),
        401,
        "invalid_jwk_use");
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaWrongAlg, "rsa-384", validClaims(now).build())),
        401,
        "jwk_alg_mismatch");
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, "ec-k1", validClaims(now).build())),
        401,
        "invalid_token");

    // Wrong issuer, wrong audience, expired, missing exp, missing iat, future nbf, missing sub.
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(rsaK1, "rsa-k1", validClaims(now).issuer("https://evil.invalid").build())),
        401,
        "invalid_issuer");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(rsaK1, "rsa-k1", validClaims(now).audience("ops-agent").build())),
        401,
        "invalid_audience");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(
                    rsaK1,
                    "rsa-k1",
                    validClaims(now).expirationTime(Date.from(now.minusSeconds(120))).build())),
        401,
        "token_expired");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(rsaK1, "rsa-k1", validClaims(now).expirationTime(null).build())),
        401,
        "invalid_token");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(rsaK1, "rsa-k1", validClaims(now).issueTime(null).build())),
        401,
        "invalid_token");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(
                    rsaK1,
                    "rsa-k1",
                    validClaims(now).issueTime(Date.from(now.plusSeconds(120))).build())),
        401,
        "token_not_yet_valid");
    assertAuthFailure(
        () ->
            verifier.verifyToken(
                signRsa(
                    rsaK1,
                    "rsa-k1",
                    validClaims(now).notBeforeTime(Date.from(now.plusSeconds(120))).build())),
        401,
        "token_not_yet_valid");
    assertAuthFailure(
        () ->
            verifier.verifyToken(signRsa(rsaK1, "rsa-k1", validClaims(now).subject("   ").build())),
        401,
        "missing_subject");

    // Reject weak RSA keys (< 2048 bits) even if listed in the JWKS.
    KeyPairGenerator kpg = KeyPairGenerator.getInstance("RSA");
    kpg.initialize(1024);
    KeyPair weakPair = kpg.generateKeyPair();
    RSAKey weakRsa =
        new RSAKey.Builder((RSAPublicKey) weakPair.getPublic())
            .privateKey((RSAPrivateKey) weakPair.getPrivate())
            .keyID("rsa-weak")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .build();
    publishKeys(rsaK1.toPublicJWK(), weakRsa.toPublicJWK());
    clock.advance(Duration.ofMinutes(6));
    SignedJWT weakJwt =
        new SignedJWT(
            new JWSHeader.Builder(JWSAlgorithm.RS256).keyID("rsa-weak").build(),
            validClaims(clock.instant()).build());
    weakJwt.sign(new RSASSASigner(weakRsa.toRSAPrivateKey(), true));
    assertAuthFailure(() -> verifier.verifyToken(weakJwt.serialize()), 401, "invalid_token");
  }

  @Test
  void rateLimitsUnknownKidRefreshesRotatesKeysAndFailsClosedWhenJwksDown() throws Exception {
    MutableClock clock = new MutableClock(Instant.parse("2026-11-21T12:00:00Z"));
    BearerTokenVerifier verifier = newVerifier(clock);

    // Initial verification loads JWKS once.
    verifier.verifyToken(signRsa(rsaK1, "rsa-k1", validClaims(clock.instant()).build()));
    assertThat(jwksCalls.get()).isEqualTo(1);

    // Unknown kid within 5s window must not hammer JWKS.
    clock.advance(Duration.ofSeconds(2));
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, "rsa-k2", validClaims(clock.instant()).build())),
        401,
        "unknown_kid");
    assertThat(jwksCalls.get()).isEqualTo(1);

    // Failed unknown-kid refresh during IdP outage still updates cooldown so retries do not flood.
    jwksStatus.set(503);
    clock.advance(Duration.ofSeconds(4));
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, "rsa-k2", validClaims(clock.instant()).build())),
        401,
        "jwks_unavailable");
    assertThat(jwksCalls.get()).isEqualTo(2);
    clock.advance(Duration.ofSeconds(1));
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK1, "rsa-k2", validClaims(clock.instant()).build())),
        401,
        "unknown_kid");
    assertThat(jwksCalls.get()).isEqualTo(2);
    jwksStatus.set(200);

    // Rotate key on JWKS and advance past 5s window -> refresh succeeds and verifies rsa-k2.
    RSAKey rsaK2 =
        new RSAKeyGenerator(2048)
            .keyID("rsa-k2")
            .keyUse(KeyUse.SIGNATURE)
            .algorithm(JWSAlgorithm.RS256)
            .generate();
    publishKeys(rsaK1.toPublicJWK(), rsaK2.toPublicJWK());
    clock.advance(Duration.ofSeconds(5));
    AuthenticatedCaller rotated =
        verifier.verifyToken(signRsa(rsaK2, "rsa-k2", validClaims(clock.instant()).build()));
    assertThat(rotated.subject()).isEqualTo("svc-worker-1");
    assertThat(jwksCalls.get()).isEqualTo(3);

    // After TTL expires, HTTP 503 fails closed with jwks_unavailable.
    jwksStatus.set(503);
    clock.advance(Duration.ofMinutes(6));
    assertAuthFailure(
        () -> verifier.verifyToken(signRsa(rsaK2, "rsa-k2", validClaims(clock.instant()).build())),
        401,
        "jwks_unavailable");
  }

  @Test
  void securityConfigFailsClosedOutsideLocalOrTestAndValidatesProperties() {
    SecurityConfig cfg = new SecurityConfig();
    BearerAuthProperties disabled = new BearerAuthProperties(true, "", "", "", "", null, null);
    assertThat(disabled.audience()).isEqualTo("comms-agent");
    assertThat(disabled.effectiveTokenUrl()).isEqualTo(BearerAuthProperties.DEFAULT_TOKEN_URL);

    for (String env : List.of("production", "staging", "")) {
      assertThatIllegalStateException()
          .isThrownBy(() -> SecurityConfig.validate(disabled, env))
          .withMessageContaining("MESH_AUTH_DISABLED=true");
    }
    assertThat(cfg.bearerAuthFilter(disabled, Clock.systemUTC(), "test")).isNotNull();
    assertThat(cfg.taskAuthorizationProvider(disabled, "local")).isNotNull();

    BearerAuthProperties noIssuer =
        new BearerAuthProperties(false, "", jwksUri.toString(), "", "", null, null);
    assertThatIllegalArgumentException()
        .isThrownBy(() -> SecurityConfig.validate(noIssuer, "production"))
        .withMessageContaining("mesh.auth.issuer");

    BearerAuthProperties noJwks = new BearerAuthProperties(false, ISSUER, "", "", "", null, null);
    assertThatIllegalArgumentException()
        .isThrownBy(() -> SecurityConfig.validate(noJwks, "production"))
        .withMessageContaining("mesh.auth.jwks-url");
    assertThat(noJwks.effectiveTokenUrl()).isEqualTo(ISSUER + "/protocol/openid-connect/token");

    BearerAuthProperties badUrl =
        new BearerAuthProperties(false, "ftp://bad", jwksUri.toString(), "", "", null, null);
    assertThatIllegalArgumentException()
        .isThrownBy(() -> SecurityConfig.validate(badUrl, "production"))
        .withMessageContaining("http(s) URL");

    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            new BearerAuthProperties(
                false, ISSUER, jwksUri.toString(), "", "", Duration.ZERO, null));
    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            new BearerAuthProperties(
                false, ISSUER, jwksUri.toString(), "", "", null, Duration.ofSeconds(-1)));
    assertThatIllegalArgumentException()
        .isThrownBy(() -> new AuthenticatedCaller(" ", "c", Set.of()));

    BearerAuthProperties valid =
        new BearerAuthProperties(
            false, ISSUER, jwksUri.toString(), "comms-agent", "https://tok.test/t", null, null);
    assertThat(valid.effectiveTokenUrl()).isEqualTo("https://tok.test/t");
    assertThat(cfg.bearerAuthFilter(valid, Clock.systemUTC(), "production")).isNotNull();
  }

  @Test
  void taskAuthorizationProviderIsolatesCallersAndFailsClosedWithoutCaller() {
    CallerTaskAuthorizationProvider strict = new CallerTaskAuthorizationProvider(false);
    assertThat(strict.checkCreate(null, TaskOperation.MESSAGE_SEND)).isFalse();
    assertThat(strict.checkRead(null, "", TaskOperation.LIST_TASKS)).isFalse();
    assertThat(strict.checkWrite(null, "t-1", TaskOperation.CANCEL_TASK)).isFalse();

    CallerContext.set(new AuthenticatedCaller("caller-a", "w-a", Set.of("a2a:draft_notice")));
    assertThat(strict.checkCreate(null, TaskOperation.MESSAGE_SEND)).isTrue();
    strict.recordOwnership(null, "t-1", TaskOperation.MESSAGE_SEND);
    assertThat(strict.isTaskRecorded("t-1")).isTrue();
    assertThat(strict.checkRead(null, "t-1", TaskOperation.GET_TASK)).isTrue();
    assertThat(strict.checkRead(null, "", TaskOperation.LIST_TASKS)).isTrue();
    assertThat(strict.checkWrite(null, "t-1", TaskOperation.CANCEL_TASK)).isTrue();

    CallerContext.set(new AuthenticatedCaller("caller-b", "w-b", Set.of("a2a:draft_notice")));
    assertThat(strict.checkRead(null, "t-1", TaskOperation.GET_TASK)).isFalse();
    assertThat(strict.checkWrite(null, "t-1", TaskOperation.CANCEL_TASK)).isFalse();
    assertThat(strict.checkRead(null, "", TaskOperation.LIST_TASKS)).isTrue();
    CallerContext.clear();

    CallerTaskAuthorizationProvider anon = new CallerTaskAuthorizationProvider(true);
    assertThat(anon.checkCreate(null, TaskOperation.MESSAGE_SEND)).isTrue();
    anon.recordOwnership(null, "t-anon", TaskOperation.MESSAGE_SEND);
    assertThat(anon.checkRead(null, "t-anon", TaskOperation.GET_TASK)).isTrue();
  }

  @Test
  void filterScopeExtractionHandlesDefaultDraftNonSendAndUnknownSkills() {
    JsonMapper json = JsonMapper.builder().build();
    assertThat(BearerAuthFilter.requiredScopes(json.readTree("{\"method\":\"GetTask\"}")))
        .containsExactlyInAnyOrder(BearerAuthFilter.SCOPE_DRAFT, BearerAuthFilter.SCOPE_PUBLISH);
    // Missing, null or empty mesh.skill defaults to draft_notice -> must require SCOPE_DRAFT.
    assertThat(
            BearerAuthFilter.requiredScopes(
                json.readTree("{\"method\":\"SendMessage\",\"params\":{\"message\":{}}}")))
        .containsExactly(BearerAuthFilter.SCOPE_DRAFT);
    assertThat(
            BearerAuthFilter.requiredScopes(
                json.readTree(
                    "{\"method\":\"SendMessage\",\"params\":{\"message\":{\"metadata\":{\"mesh.skill\":null}}}}")))
        .containsExactly(BearerAuthFilter.SCOPE_DRAFT);
    assertThat(BearerAuthFilter.requiredScopes(skillRpc(json, "")))
        .containsExactly(BearerAuthFilter.SCOPE_DRAFT);
    assertThat(BearerAuthFilter.requiredScopes(skillRpc(json, "draft_notice")))
        .containsExactly(BearerAuthFilter.SCOPE_DRAFT);
    assertThat(BearerAuthFilter.requiredScopes(skillRpc(json, "publish_notice")))
        .containsExactly(BearerAuthFilter.SCOPE_PUBLISH);
    assertThat(BearerAuthFilter.requiredScopes(skillRpc(json, "other")))
        .containsExactlyInAnyOrder(BearerAuthFilter.SCOPE_DRAFT, BearerAuthFilter.SCOPE_PUBLISH);
  }

  private static JsonNode skillRpc(JsonMapper json, String skill) {
    return json.readTree(
        "{\"method\":\"SendMessage\",\"params\":{\"message\":{\"metadata\":{\"mesh.skill\":\""
            + skill
            + "\"}}}}");
  }

  private BearerTokenVerifier newVerifier(Clock clock) {
    return new BearerTokenVerifier(
        jwksUri,
        ISSUER,
        AUDIENCE,
        Duration.ofMinutes(5),
        Duration.ofSeconds(5),
        Duration.ofSeconds(30),
        clock,
        HttpClient.newHttpClient());
  }

  private void publishKeys(JWK... keys) {
    jwksBody.set(new JWKSet(List.of(keys)).toString(true));
  }

  private static JWTClaimsSet.Builder validClaims(Instant now) {
    return new JWTClaimsSet.Builder()
        .issuer(ISSUER)
        .subject("svc-worker-1")
        .audience(AUDIENCE)
        .issueTime(Date.from(now.minusSeconds(5)))
        .expirationTime(Date.from(now.plusSeconds(300)));
  }

  private static String signRsa(RSAKey key, String kid, JWTClaimsSet claims) throws Exception {
    JWSHeader.Builder header = new JWSHeader.Builder(JWSAlgorithm.RS256);
    if (kid != null) {
      header.keyID(kid);
    }
    SignedJWT jwt = new SignedJWT(header.build(), claims);
    jwt.sign(new RSASSASigner(key));
    return jwt.serialize();
  }

  private static void assertAuthFailure(
      org.assertj.core.api.ThrowableAssert.ThrowingCallable call, int status, String code) {
    assertThatThrownBy(call)
        .isInstanceOf(BearerAuthException.class)
        .satisfies(thrown -> {
          BearerAuthException error = (BearerAuthException) thrown;
          assertThat(error.status()).isEqualTo(status);
          assertThat(error.code()).isEqualTo(code);
        });
  }

  private static final class MutableClock extends Clock {

    private Instant now;

    MutableClock(Instant start) {
      this.now = start;
    }

    void advance(Duration delta) {
      now = now.plus(delta);
    }

    @Override
    public ZoneOffset getZone() {
      return ZoneOffset.UTC;
    }

    @Override
    public Clock withZone(java.time.ZoneId zone) {
      return this;
    }

    @Override
    public Instant instant() {
      return now;
    }
  }
}
