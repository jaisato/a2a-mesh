package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class DraftNoticeExecutorTest {

  @Test
  void integralDoublesFromProtobufStructsBecomeIntegersAgain() {
    Object restored =
        DraftNoticeExecutor.exactNumbers(
            Map.of(
                "tokens",
                12000.0,
                "confidence",
                0.82,
                "huge",
                1e300,
                "list",
                List.of(20.0, "x", true)));

    assertThat(restored)
        .isEqualTo(
            Map.of(
                "tokens",
                12000L,
                "confidence",
                0.82,
                "huge",
                1e300,
                "list",
                List.of(20L, "x", true)));
  }
}
