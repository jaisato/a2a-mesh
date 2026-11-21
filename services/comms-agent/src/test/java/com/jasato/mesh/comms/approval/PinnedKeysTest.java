package com.jasato.mesh.comms.approval;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalArgumentException;
import static org.assertj.core.api.Assertions.assertThatIllegalStateException;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.function.Consumer;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

class PinnedKeysTest {

  private static final JsonMapper JSON = JsonMapper.builder().build();
  private static final String KID = "TOKmCzl0qMQ0JpE2DAFm6-t0MuVSPPJHIOGNZgi8sMM";
  // The agent-card signing test key: another valid P-256 key with its own thumbprint.
  private static final Path CARD_JWKS =
      Path.of("..", "..", "contracts", "fixtures", "agent-card-signing", "test-jwks.json");

  @TempDir Path dir;

  @Test
  void pinsEveryKeyByItsThumbprintAndSeesTheTestOnlyMark() throws Exception {
    PinnedKeys keys = PinnedKeys.parse(bytes(jwks()));

    assertThat(keys.keys()).containsOnlyKeys(KID);
    assertThat(keys.testOnly()).isTrue();
    assertThat(PinnedKeys.parse(bytes(jwks(key -> key.remove("mesh_test_only")))).testOnly())
        .isFalse();
    assertThat(
            PinnedKeys.parse(bytes(jwks(key -> key.remove(java.util.List.of("alg", "use")))))
                .keys())
        .containsOnlyKeys(KID);
  }

  @Test
  void pinsSeveralKeys() throws Exception {
    ObjectNode set = jwks();
    ObjectNode card = (ObjectNode) JSON.readTree(Files.readAllBytes(CARD_JWKS)).path("keys").get(0);
    ((ArrayNode) set.path("keys")).add(card);

    assertThat(PinnedKeys.parse(bytes(set)).keys()).hasSize(2).containsKey(KID);
  }

  @ParameterizedTest
  @ValueSource(
      strings = {
        "kty=RSA",
        "crv=P-384",
        "alg=RS256",
        "use=enc",
        "kty=1",
        "kid=other",
        "x=short",
        "x=i4YORA_toBd9PnA2oYoJPyy6Dzf3yK5ZytT4CP7CZwU=",
        "x=i4YORA_toBd9PnA2oYoJPyy6Dzf3yK5ZytT4CP7CZwV",
        "x=j4YORA_toBd9PnA2oYoJPyy6Dzf3yK5ZytT4CP7CZwU",
        "y=EnFZY1HUWTs1s6hl9AuFbLLRr1fCwNBKizyNL1P26UN",
        "y=",
        "mesh_test_only=yes"
      })
  void refusesAnyKeyThatIsNotAPinnedEs256SigningKey(String change) {
    String[] member = change.split("=", 2);

    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            PinnedKeys.parse(
                bytes(
                    jwks(key -> {
                      if (member[1].equals("1")) {
                        key.put(member[0], 1);
                      } else {
                        key.put(member[0], member[1]);
                      }
                    }))))
        .withMessageStartingWith("jwks: ");
  }

  @Test
  void refusesAPointOffTheCurveEvenWithItsOwnThumbprint() {
    assertThatIllegalArgumentException()
        .isThrownBy(() ->
            PinnedKeys.parse(
                bytes(
                    jwks(key ->
                        key.put("x", "j4YORA_toBd9PnA2oYoJPyy6Dzf3yK5ZytT4CP7CZwU")
                            .put("kid", "t6DYKzc76yZR35TGKTDATonz4n-SyvtjfemR1s6bhYM")))))
        .withMessageContaining("is not on P-256");
  }

  @Test
  void refusesMissingMembersDuplicatesAndDocumentsThatAreNotAJwks() {
    for (String member : new String[] {"kty", "crv", "kid", "x", "y"}) {
      assertThatIllegalArgumentException()
          .isThrownBy(() -> PinnedKeys.parse(bytes(jwks(key -> key.remove(member)))));
    }
    ObjectNode twice = jwks();
    ((ArrayNode) twice.path("keys")).add(twice.path("keys").get(0).deepCopy());
    assertThatIllegalArgumentException()
        .isThrownBy(() -> PinnedKeys.parse(bytes(twice)))
        .withMessageContaining("repeats a kid");
    for (String document :
        new String[] {"", "[]", "{}", "{\"keys\":[]}", "{\"keys\":{}}", "{\"keys\":[1]}"}) {
      assertThatIllegalArgumentException()
          .isThrownBy(() -> PinnedKeys.parse(document.getBytes(StandardCharsets.UTF_8)));
    }
  }

  @Test
  void loadsAPinnedFileAndRefusesATestOnlyOneOutsideLocalOrTest() throws Exception {
    Path marked = write("approvers.jwks.json", jwks());
    Path named = write("approver-test.jwks.json", jwks(key -> key.remove("mesh_test_only")));
    Path real = write("approvers-prod.jwks.json", jwks(key -> key.remove("mesh_test_only")));

    assertThat(PinnedKeys.load(marked.toString(), true)).containsOnlyKeys(KID);
    assertThat(PinnedKeys.load(named.toString(), true)).containsOnlyKeys(KID);
    assertThat(PinnedKeys.load(real.toString(), false)).containsOnlyKeys(KID);
    for (Path refused : new Path[] {marked, named}) {
      assertThatIllegalStateException()
          .isThrownBy(() -> PinnedKeys.load(refused.toString(), false))
          .withMessageContaining("test-only");
    }
  }

  @Test
  void needsAReadableFile() {
    for (String missing : new String[] {null, "", " "}) {
      assertThatIllegalStateException()
          .isThrownBy(() -> PinnedKeys.load(missing, true))
          .withMessageContaining("MESH_APPROVAL_JWKS_FILE is required");
    }
    assertThatIllegalStateException()
        .isThrownBy(() -> PinnedKeys.load(dir.resolve("absent.json").toString(), true))
        .withMessageContaining("cannot be read");
  }

  @Test
  void theCommittedTestJwksIsTheMatrixKeySet() throws Exception {
    assertThat(
            JSON.readTree(
                Files.readAllBytes(Path.of("src/test/resources/approval/approver-test.jwks.json"))))
        .isEqualTo(ApprovalVerifierTest.fixture("matrix.json").path("jwks"));
  }

  private Path write(String name, ObjectNode set) throws Exception {
    return Files.write(dir.resolve(name), bytes(set));
  }

  private static ObjectNode jwks() {
    return jwks(key -> {});
  }

  private static ObjectNode jwks(Consumer<ObjectNode> change) {
    try {
      ObjectNode set = (ObjectNode) ApprovalVerifierTest.fixture("matrix.json").path("jwks");
      change.accept((ObjectNode) set.path("keys").get(0));
      return set;
    } catch (Exception e) {
      throw new IllegalStateException(e);
    }
  }

  private static byte[] bytes(ObjectNode set) {
    return JSON.writeValueAsBytes(set);
  }
}
