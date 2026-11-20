package com.jasato.mesh.comms.contracts;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.DynamicTest;
import org.junit.jupiter.api.TestFactory;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/** The cross-language suite: Python and Go make the same assertions on the same files. */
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

  @TestFactory
  Stream<DynamicTest> validFixturesAreAccepted() throws IOException {
    return fixtures("*/valid/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path), () -> contracts.validate(contractOf(path), read(path))));
  }

  @TestFactory
  Stream<DynamicTest> invalidFixturesAreRejected() throws IOException {
    return fixtures("*/invalid/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path),
                () ->
                    assertThatThrownBy(() -> contracts.validate(contractOf(path), read(path)))
                        .isInstanceOf(ContractViolationException.class)));
  }

  @TestFactory
  Stream<DynamicTest> hashFixturesMatchJcsSha256OrAreRefused() throws IOException {
    return fixtures("hash/*.json").stream()
        .map(path ->
            DynamicTest.dynamicTest(
                name(path),
                () -> {
                  JsonNode fixture = read(path);
                  String text = Files.readString(path);
                  if ("reject".equals(fixture.path("expect").asString(""))) {
                    assertThatThrownBy(
                            () -> CanonicalJson.sha256Hex(CanonicalJson.parse(text).get("payload")))
                        .isInstanceOf(NonCanonicalJsonException.class);
                  } else {
                    assertThat(CanonicalJson.sha256Hex(CanonicalJson.parse(text).get("payload")))
                        .isEqualTo(fixture.get("sha256").asString());
                  }
                }));
  }
}
