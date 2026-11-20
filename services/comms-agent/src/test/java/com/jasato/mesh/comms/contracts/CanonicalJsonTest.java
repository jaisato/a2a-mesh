package com.jasato.mesh.comms.contracts;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.math.BigDecimal;
import java.math.BigInteger;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.JsonNodeFactory;

class CanonicalJsonTest {

  private static final JsonNodeFactory NODES = JsonNodeFactory.instance;

  private static JsonNode parse(String json) {
    return CanonicalJson.parse(json.getBytes(UTF_8));
  }

  @ParameterizedTest
  @ValueSource(
      strings = {
        "{\"a\": 1, \"a\": 2}",
        "{\"a\": 1",
        "[NaN]",
        "[1e99999999999]",
        "[9007199254740992]",
        "[-9007199254740993]",
        "[0.10000000000000001]",
        "[20.000000000000001]",
        "[1e-400]",
        "[1e400]",
        "[1e21]",
        "{} {}",
        "",
        "[\"\\ud800\"]",
        "[\"\\ud800A\"]",
        "{\"\\udc00\": 1}"
      })
  void refusesTextWhoseHashWouldNotIdentifyIt(String json) {
    assertThatThrownBy(() -> CanonicalJson.sha256Hex(parse(json)))
        .isInstanceOf(NonCanonicalJsonException.class);
  }

  @ParameterizedTest
  @ValueSource(strings = {"[-0]", "[-0.0]", "[4.50]", "[1.5E+2]", "[9007199254740991]", "[5e-324]"})
  void keepsExactNumbers(String json) {
    assertThat(CanonicalJson.sha256Hex(parse(json))).hasSize(64);
  }

  @Test
  void refusesInvalidUtf8AndOversizedDocuments() {
    byte[][] refused = {
      {'[', '"', (byte) 0xff, '"', ']'},
      {'[', '"', (byte) 0xed, (byte) 0xa0, (byte) 0x80, '"', ']'},
      new byte[CanonicalJson.MAX_DOCUMENT_BYTES + 1]
    };
    for (byte[] document : refused) {
      assertThatThrownBy(() -> CanonicalJson.parse(document))
          .isInstanceOf(NonCanonicalJsonException.class);
    }
  }

  @Test
  void checksNodesBuiltInCodeToo() {
    JsonNode[] refused = {
      NODES.numberNode(Double.NaN),
      NODES.numberNode(Double.POSITIVE_INFINITY),
      NODES.numberNode(1e21),
      NODES.numberNode(new BigDecimal("1e400")),
      NODES.numberNode(BigInteger.TWO.pow(53))
    };
    String lone = String.valueOf((char) 0xD800);
    assertThatThrownBy(() -> CanonicalJson.sha256Hex(NODES.stringNode(lone)))
        .isInstanceOf(NonCanonicalJsonException.class);
    assertThatThrownBy(() -> CanonicalJson.sha256Hex(NODES.objectNode().put(lone, 1)))
        .isInstanceOf(NonCanonicalJsonException.class);
    for (JsonNode node : refused) {
      assertThatThrownBy(() -> CanonicalJson.sha256Hex(NODES.arrayNode().add(node)))
          .isInstanceOf(NonCanonicalJsonException.class);
    }
    assertThat(CanonicalJson.sha256Hex(NODES.arrayNode().add(0.5f)))
        .isEqualTo(CanonicalJson.sha256Hex(parse("[0.5]")));
    assertThat(CanonicalJson.sha256Hex(NODES.objectNode().put("confidence", 0.1)))
        .isEqualTo(CanonicalJson.sha256Hex(parse("{\"confidence\": 0.1}")));
  }
}
