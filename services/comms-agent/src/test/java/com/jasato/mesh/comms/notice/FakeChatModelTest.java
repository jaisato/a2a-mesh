package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatIllegalStateException;

import org.junit.jupiter.api.Test;
import org.springframework.ai.chat.prompt.Prompt;

class FakeChatModelTest {

  @Test
  void okWritesAJsonDraftNamingThePromptLinesAndReportsUsage() {
    var response =
        new FakeChatModel(FakeChatModel.Mode.OK).call(new Prompt("Facts:\nLines: R2N, R11\n"));

    assertThat(response.getResult().getOutput().getText())
        .startsWith("{\"title\": \"R2N, R11: service notice\"")
        .contains("Fake draft for R2N, R11.");
    assertThat(response.getMetadata().getUsage().getPromptTokens()).isPositive();
    assertThat(response.getMetadata().getUsage().getCompletionTokens()).isPositive();
  }

  @Test
  void okWithoutLinesStillAnswers() {
    assertThat(
            new FakeChatModel(FakeChatModel.Mode.OK)
                .call(new Prompt("hi"))
                .getResult()
                .getOutput()
                .getText())
        .contains("the line");
  }

  @Test
  void invalidIsNotJson() {
    assertThat(
            new FakeChatModel(FakeChatModel.Mode.INVALID)
                .call(new Prompt("x"))
                .getResult()
                .getOutput()
                .getText())
        .doesNotContain("{");
  }

  @Test
  void slowOnlyEndsWhenInterrupted() {
    Thread.currentThread().interrupt();

    assertThatIllegalStateException()
        .isThrownBy(() -> new FakeChatModel(FakeChatModel.Mode.SLOW).call(new Prompt("x")));
    assertThat(Thread.interrupted()).isTrue();
  }
}
