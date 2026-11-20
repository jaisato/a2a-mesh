package com.jasato.mesh.comms.card;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.jasato.mesh.comms.contracts.NonCanonicalJsonException;
import com.nimbusds.jose.JWSObject;
import com.nimbusds.jose.crypto.ECDSAVerifier;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.util.Base64URL;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.Base64;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class AgentCardSignerTest {

  static final Path VECTORS = Path.of("..", "..", "contracts", "fixtures", "agent-card-signing");
  static final Path TEST_KEY = VECTORS.resolve("test-key.pem");
  private static final URI JKU = URI.create("https://comms.test.invalid/.well-known/jwks.json");

  @Test
  void usesTheRfc7638ThumbprintAsKid() throws Exception {
    var signer = AgentCardSigner.fromPem(TEST_KEY);
    var committed = JWKSet.load(VECTORS.resolve("test-jwks.json").toFile());

    assertThat(signer.kid()).isEqualTo(committed.getKeys().getFirst().getKeyID());
    assertThat(signer.kid())
        .isEqualTo(committed.getKeys().getFirst().computeThumbprint().toString());
  }

  @Test
  void publishesOnlyThePublicKey() throws Exception {
    var jwks = AgentCardSigner.fromPem(TEST_KEY).publicJwks();

    var key = JWKSet.parse(jwks).getKeys().getFirst();
    assertThat(key.isPrivate()).isFalse();
    assertThat(key.getKeyUse().identifier()).isEqualTo("sig");
    assertThat(key.getAlgorithm().getName()).isEqualTo("ES256");
  }

  @Test
  void signsADetachedEs256JwsWithTheProtectedHeaderTheSpecNames() throws Exception {
    var signer = AgentCardSigner.fromPem(TEST_KEY);
    byte[] payload = "{\"name\":\"comms-agent\"}".getBytes(StandardCharsets.UTF_8);

    var signature = signer.sign(payload, JKU);

    var jws =
        new JWSObject(
            new Base64URL(signature.protectedHeader()),
            Base64URL.encode(payload),
            new Base64URL(signature.signature()));
    assertThat(jws.getHeader().toJSONObject())
        .containsEntry("alg", "ES256")
        .containsEntry("typ", "JOSE")
        .containsEntry("kid", signer.kid())
        .containsEntry("jku", JKU.toString())
        .hasSize(4);
    var publicKey = (ECKey) JWKSet.parse(signer.publicJwks()).getKeys().getFirst();
    assertThat(jws.verify(new ECDSAVerifier(publicKey))).isTrue();
    var tampered =
        new JWSObject(
            new Base64URL(signature.protectedHeader()),
            Base64URL.encode("{\"name\":\"comms-agent2\"}"),
            new Base64URL(signature.signature()));
    assertThat(tampered.verify(new ECDSAVerifier(publicKey))).isFalse();
  }

  @Test
  void canonicalFormDropsSignaturesAndEmptyValuesAndSortsKeys() {
    byte[] card =
        """
        {"name":"a","description":"","skills":[],"capabilities":{"streaming":false,\
        "extensions":[]},"signatures":[{"protected":"x","signature":"y"}],\
        "provider":{"url":""},"version":"1"}\
        """
            .getBytes(StandardCharsets.UTF_8);

    assertThat(new String(AgentCardSigner.canonicalForm(card), StandardCharsets.UTF_8))
        .isEqualTo("{\"capabilities\":{\"streaming\":false},\"name\":\"a\",\"version\":\"1\"}");
  }

  @Test
  void canonicalFormRejectsWhatIsNotACard() {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.canonicalForm("[]".getBytes(StandardCharsets.UTF_8)));
    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            AgentCardSigner.canonicalForm(
                "{\"signatures\":[],\"name\":\"\"}".getBytes(StandardCharsets.UTF_8)));
    assertThatThrownBy(() ->
            AgentCardSigner.canonicalForm(
                "{\"name\":\"a\",\"name\":\"b\"}".getBytes(StandardCharsets.UTF_8)))
        .isInstanceOf(NonCanonicalJsonException.class);
  }

  @Test
  void refusesAFileThatIsNotOnePkcs8Pem(@TempDir Path dir) throws Exception {
    Path rsa = dir.resolve("rsa.pem");
    Files.writeString(
        rsa, "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----\n");

    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.fromPem(rsa))
        .withMessageContaining("PEM PKCS#8");
  }

  @Test
  void refusesKeysThatAreNotP256WithAnEmbeddedPublicKey() {
    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.fromPkcs8(new byte[137]))
        .withMessageContaining("P-256");
    byte[] withoutPublicKeyMarker = testKeyDer();
    withoutPublicKeyMarker[73] = 0;
    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.fromPkcs8(withoutPublicKeyMarker))
        .withMessageContaining("P-256");
  }

  @Test
  void refusesAPrivateKeyThatDoesNotParse() {
    byte[] der = testKeyDer();
    der[0] = 0x31; // a SET where the PrivateKeyInfo SEQUENCE must be

    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.fromPkcs8(der))
        .withMessageContaining("not a usable");
  }

  @Test
  void refusesAnEmbeddedPublicKeyOfAnotherPrivateKey() throws Exception {
    byte[] der = testKeyDer();
    var other =
        new com.nimbusds.jose.jwk.gen.ECKeyGenerator(com.nimbusds.jose.jwk.Curve.P_256).generate();
    byte[] x = other.getX().decode();
    byte[] y = other.getY().decode();
    System.arraycopy(x, 0, der, der.length - 64, 32);
    System.arraycopy(y, 0, der, der.length - 32, 32);

    assertThatIllegalArgumentException()
        .isThrownBy(() -> AgentCardSigner.fromPkcs8(der))
        .withMessageContaining("does not match");
  }

  static byte[] testKeyDer() {
    try {
      String pem = Files.readString(TEST_KEY);
      String body = pem.replaceAll("-----[A-Z ]+-----", "").replaceAll("\\s", "");
      return Arrays.copyOf(Base64.getDecoder().decode(body), 138);
    } catch (java.io.IOException e) {
      throw new IllegalStateException(e);
    }
  }
}
