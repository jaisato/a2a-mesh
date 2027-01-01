package com.jasato.mesh.comms.contracts;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.DynamicTest;
import org.junit.jupiter.api.TestFactory;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * The cross-language suite: Python and Go make the same assertions on the same files. Contract
 * fixtures go through the strict parser first, as untrusted JSON does at every A2A boundary; {@code
 * json/} holds raw documents (some deliberately not UTF-8) for the parser rules.
 */
class ContractFixturesTest {

  static final Path FIXTURES = Path.of("..", "..", "contracts", "fixtures");
  private static final JsonMapper JSON = JsonMapper.builder().build();
  private final ContractValidator contracts = new ContractValidator();

  static List<Path> fixtures(String glob) throws IOException {
    try (Stream<Path> paths = Files.walk(FIXTURES)) {
      var matcher = FIXTURES.getFileSystem().getPathMatcher("glob:" + glob);
      List<Path> found =
          paths.filter(path -> matcher.matches(FIXTURES.relativize(path))).sorted().toList();
      assertThat(found).as("fixtures matching %s", glob).isNotEmpty();
      return found;
    }
  }

  static JsonNode read(Path path) throws IOException {
    return JSON.readTree(Files.readString(path));
  }

  private static String contractOf(Path path) {
    return path.getParent().getParent().getFileName().toString();
  }

  private static String name(Path path) {
    return FIXTURES.relativize(path).toString();
  }

  private static boolean inValidDirectory(Path path) {
    return path.getParent().getFileName().toString().equals("valid");
  }

  private static String hashOfPayload(byte[] fixture) {
    return CanonicalJson.sha256Hex(CanonicalJson.parse(fixture).get("payload"));
  }

  @TestFactory
  Stream<DynamicTest> contractFixturesAreAcceptedOrRejected() throws IOException {
    return fixtures("*.v[0-9]*/*/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path),
                () -> {
                  byte[] document = Files.readAllBytes(path);
                  if (inValidDirectory(path)) {
                    contracts.validate(contractOf(path), document);
                  } else {
                    assertThatThrownBy(() -> contracts.validate(contractOf(path), document))
                        .isInstanceOf(ContractViolationException.class);
                  }
                }));
  }

  @TestFactory
  Stream<DynamicTest> parserRulesAcceptAndRefuseTheRawDocuments() throws IOException {
    return fixtures("json/*/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path),
                () -> {
                  byte[] document = Files.readAllBytes(path);
                  if (inValidDirectory(path)) {
                    assertThat(CanonicalJson.sha256Hex(CanonicalJson.parse(document))).hasSize(64);
                  } else {
                    assertThatThrownBy(() -> CanonicalJson.parse(document))
                        .isInstanceOf(NonCanonicalJsonException.class);
                  }
                }));
  }

  private static boolean expectsReject(byte[] document) {
    try {
      return "reject".equals(JSON.readTree(document).path("expect").asString(""));
    } catch (JacksonException e) {
      if (new String(document, StandardCharsets.UTF_8).contains("\"expect\": \"reject\"")) {
        return true;
      }
      throw e;
    }
  }

  @TestFactory
  Stream<DynamicTest> hashFixturesMatchJcsSha256OrAreRefused() throws IOException {
    return fixtures("hash/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path),
                () -> {
                  byte[] document = Files.readAllBytes(path);
                  if (expectsReject(document)) {
                    assertThatThrownBy(() -> hashOfPayload(document))
                        .isInstanceOf(NonCanonicalJsonException.class);
                  } else {
                    JsonNode fixture = read(path);
                    assertThat(hashOfPayload(document)).isEqualTo(fixture.get("sha256").asString());
                  }
                }));
  }
}
