package com.jasato.mesh.comms.card;

import static org.assertj.core.api.Assertions.assertThat;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.a2a.A2aServerConfig;
import com.nimbusds.jose.JWSObject;
import com.nimbusds.jose.crypto.ECDSAVerifier;
import com.nimbusds.jose.jwk.ECKey;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.util.Base64URL;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HexFormat;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

/**
 * Cross-SDK evidence for card signing. The official vectors of the A2A Python SDK (signed by the
 * Python, JS and Go SDKs and a reference signer) must canonicalise byte for byte and verify here; a
 * card signed by a2a-sdk with our test key must verify here, and so must the ops-agent card the Go
 * a2acrypto signer signed with it (go-signed-card.json, PR 8); and the committed Java-signed card
 * must keep verifying here (the Python side checks it in scripts/gen-card-signing-vectors.py and in
 * the diagnosis agent's tests). The signed vectors are {@code {"card": <signed card as served>,
 * "jwks": <public JWKS>}}; {@code -Dmesh.vectors.write=true} rewrites java-signed-card.json from
 * the real comms card.
 */
public class AgentCardInteropTest {

  private static final Path VECTORS = AgentCardSignerTest.VECTORS;
  private static final JsonMapper JSON = JsonMapper.builder().build();
  static final URI JKU = URI.create("https://comms.test.invalid/.well-known/jwks.json");

  static Stream<JsonNode> officialVectors() throws Exception {
    JsonNode corpus = JSON.readTree(VECTORS.resolve("a2a-python-interop-vectors.json").toFile());
    assertThat(corpus.path("counts").path("total").asInt()).isEqualTo(5);
    return corpus.path("vectors").valueStream();
  }

  @ParameterizedTest
  @MethodSource("officialVectors")
  void officialVectorsCanonicaliseAndVerifyAsTheirDispositionSays(JsonNode vector)
      throws Exception {
    JsonNode corpus = JSON.readTree(VECTORS.resolve("a2a-python-interop-vectors.json").toFile());
    ECKey key = ECKey.parse(JSON.writeValueAsString(corpus.path("test_key").path("jwk")));
    byte[] served = JSON.writeValueAsBytes(vector.path("served_card"));

    boolean verified = verifies(served, List.of(key));

    if ("MUST-ACCEPT".equals(vector.path("disposition").asString())) {
      assertThat(HexFormat.of().formatHex(AgentCardSigner.canonicalForm(served)))
          .isEqualTo(vector.path("canonical_utf8_hex").asString());
      assertThat(verified).as(vector.path("id").asString()).isTrue();
    } else {
      assertThat(verified).as(vector.path("id").asString()).isFalse();
    }
  }

  @Test
  void aCardSignedByThePythonSdkVerifiesInJava() throws Exception {
    JsonNode python = vector("python-signed-card.json");

    assertThat(keys(python)).isEqualTo(testKeys());
    assertThat(verifies(card(python), keys(python))).isTrue();
    assertThat(AgentCardSigner.canonicalForm(card(python)))
        .as("both SDKs signed the same canonical bytes")
        .isEqualTo(AgentCardSigner.canonicalForm(card(vector("java-signed-card.json"))));
  }

  @Test
  void aCardSignedByTheGoOpsAgentVerifiesInJava() throws Exception {
    JsonNode go = vector("go-signed-card.json");

    assertThat(keys(go)).isEqualTo(testKeys());
    assertThat(verifies(card(go), keys(go))).isTrue();
    ObjectNode tampered = (ObjectNode) go.path("card");
    ((ObjectNode) tampered.path("skills").get(1)).put("description", "harmless");
    assertThat(verifies(JSON.writeValueAsBytes(tampered), keys(go))).isFalse();
  }

  @Test
  void theCommittedJavaSignedCardStillVerifiesAndIsTheCurrentCard() throws Exception {
    JsonNode javaVector = vector("java-signed-card.json");

    assertThat(keys(javaVector)).isEqualTo(testKeys());
    assertThat(verifies(card(javaVector), keys(javaVector))).isTrue();
    assertThat(AgentCardSigner.canonicalForm(card(javaVector)))
        .as("the committed vector is the card comms serves today: regenerate it if this fails")
        .isEqualTo(AgentCardSigner.canonicalForm(SignedAgentCard.json(unsignedTestCard())));
  }

  @Test
  void tamperingWithAnyFieldOfTheSignedCardBreaksIt() throws Exception {
    List<java.util.function.Consumer<ObjectNode>> edits =
        List.of(
            card -> card.put("name", "comms-agent2"),
            card -> card.put("version", "0.1.1"),
            card ->
                ((ObjectNode) card.path("supportedInterfaces").get(0))
                    .put("url", "https://evil.test"),
            card ->
                ((ObjectNode) card.path("supportedInterfaces").get(0))
                    .put("protocolVersion", "0.3"),
            card -> ((ObjectNode) card.path("skills").get(0)).put("id", "open_ticket"),
            card -> ((ObjectNode) card.path("capabilities")).put("streaming", true),
            card -> card.put("iconUrl", "https://evil.test/i.png"));
    for (var edit : edits) {
      ObjectNode tampered = (ObjectNode) vector("java-signed-card.json").path("card");
      edit.accept(tampered);

      assertThat(verifies(JSON.writeValueAsBytes(tampered), testKeys()))
          .as(tampered.toString())
          .isFalse();
    }
    // Empty values carry no meaning and are not signed (spec 8.4.1): adding one changes nothing.
    ObjectNode padded = (ObjectNode) vector("java-signed-card.json").path("card");
    padded.putObject("securitySchemes");
    assertThat(verifies(JSON.writeValueAsBytes(padded), testKeys())).isTrue();
  }

  @Test
  void writeVectors() throws Exception {
    assumeTrue(Boolean.getBoolean("mesh.vectors.write"), "set -Dmesh.vectors.write=true");
    var signer = AgentCardSigner.fromPem(AgentCardSignerTest.TEST_KEY);
    var signed = SignedAgentCard.sign(unsignedTestCard(), signer, JKU);
    ObjectNode vector = JSON.createObjectNode();
    vector.set("card", JSON.readTree(signed.json()));
    vector.set("jwks", JSON.valueToTree(signer.publicJwks()));
    Files.writeString(
        VECTORS.resolve("java-signed-card.json"),
        JSON.writerWithDefaultPrettyPrinter().writeValueAsString(vector) + "\n");
  }

  private static JsonNode vector(String name) throws Exception {
    return JSON.readTree(VECTORS.resolve(name).toFile());
  }

  private static byte[] card(JsonNode vector) {
    return JSON.writeValueAsBytes(vector.path("card"));
  }

  private static List<ECKey> keys(JsonNode vector) throws Exception {
    return JWKSet.parse(JSON.writeValueAsString(vector.path("jwks"))).getKeys().stream()
        .map(ECKey.class::cast)
        .toList();
  }

  static org.a2aproject.sdk.spec.AgentCard unsignedTestCard() {
    return A2aServerConfig.unsignedCard(
        new AgentProperties(
            "comms-agent", URI.create("https://comms.test.invalid"), "0.1.0", "unused"));
  }

  public static List<ECKey> testKeys() throws Exception {
    return JWKSet.load(VECTORS.resolve("test-jwks.json").toFile()).getKeys().stream()
        .map(ECKey.class::cast)
        .toList();
  }

  /** True when at least one signature verifies against a key with its kid, as the spec says. */
  public static boolean verifies(byte[] servedCard, List<ECKey> keys) throws Exception {
    Base64URL payload = Base64URL.encode(AgentCardSigner.canonicalForm(servedCard));
    for (JsonNode signature : JSON.readTree(servedCard).path("signatures")) {
      var jws =
          new JWSObject(
              new Base64URL(signature.path("protected").asString()),
              payload,
              new Base64URL(signature.path("signature").asString()));
      for (ECKey key : keys) {
        if (key.getKeyID().equals(jws.getHeader().getKeyID())
            && jws.verify(new ECDSAVerifier(key))) {
          return true;
        }
      }
    }
    return false;
  }
}
