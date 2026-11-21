package com.jasato.mesh.comms.notice;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Supplier;
import org.junit.jupiter.api.Test;

class RepeatedMessagesTest {

  private final AtomicInteger drafted = new AtomicInteger();

  private Supplier<String> drafting(String answer) {
    return () -> answer + "-" + drafted.incrementAndGet();
  }

  @Test
  void aRepeatedMessageGetsTheFirstAnswerWithoutDraftingAgain() {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(8);

    String first = repeats.answer("msg-1", "input", drafting("drafts"));
    String again = repeats.answer("msg-1", "input", drafting("drafts"));

    assertThat(again).isEqualTo(first).isEqualTo("drafts-1");
    assertThat(drafted).hasValue(1);
  }

  @Test
  void anotherMessageIdOrInputIsDraftedAnew() {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(8);

    repeats.answer("msg-1", "input", drafting("a"));
    repeats.answer("msg-2", "input", drafting("b"));
    repeats.answer("msg-1", "other input", drafting("c"));
    repeats.answer(null, "input", drafting("d"));
    repeats.answer("", "input", drafting("e"));

    assertThat(drafted).hasValue(5);
  }

  @Test
  void aFailedAnswerIsNotKept() {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(8);

    assertThatThrownBy(() ->
            repeats.answer(
                "msg-1",
                "input",
                () -> {
                  throw new IllegalStateException("model down");
                }))
        .hasMessage("model down");

    assertThat(repeats.answer("msg-1", "input", drafting("drafts"))).isEqualTo("drafts-1");
  }

  @Test
  void aRepeatDuringTheFirstDeliveryWaitsForItsAnswer() throws Exception {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(8);
    CountDownLatch started = new CountDownLatch(1);
    CountDownLatch release = new CountDownLatch(1);
    ExecutorService pool = Executors.newFixedThreadPool(2);
    try {
      Future<String> first =
          pool.submit(() ->
              repeats.answer(
                  "msg-1",
                  "input",
                  () -> {
                    started.countDown();
                    awaitQuietly(release);
                    return drafting("slow").get();
                  }));
      assertThat(started.await(5, TimeUnit.SECONDS)).isTrue();
      Future<String> repeat = pool.submit(() -> repeats.answer("msg-1", "input", drafting("x")));
      release.countDown();

      assertThat(repeat.get(5, TimeUnit.SECONDS)).isEqualTo(first.get(5, TimeUnit.SECONDS));
      assertThat(drafted).hasValue(1);
    } finally {
      pool.shutdownNow();
    }
  }

  @Test
  void aRepeatOfAFailedFirstDeliveryIsAnsweredAnew() throws Exception {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(8);
    CountDownLatch started = new CountDownLatch(1);
    CountDownLatch release = new CountDownLatch(1);
    ExecutorService pool = Executors.newFixedThreadPool(2);
    try {
      Future<String> first =
          pool.submit(() ->
              repeats.answer(
                  "msg-1",
                  "input",
                  () -> {
                    started.countDown();
                    awaitQuietly(release);
                    throw new IllegalStateException("model down");
                  }));
      assertThat(started.await(5, TimeUnit.SECONDS)).isTrue();
      Future<String> repeat = pool.submit(() -> repeats.answer("msg-1", "input", drafting("x")));
      release.countDown();

      assertThatThrownBy(() -> first.get(5, TimeUnit.SECONDS)).hasRootCauseMessage("model down");
      assertThat(repeat.get(5, TimeUnit.SECONDS)).isEqualTo("x-1");
    } finally {
      pool.shutdownNow();
    }
  }

  @Test
  void onlyTheLastMessagesAreKept() {
    RepeatedMessages<String, String> repeats = new RepeatedMessages<>(2);

    repeats.answer("msg-1", "input", drafting("a"));
    repeats.answer("msg-2", "input", drafting("b"));
    repeats.answer("msg-3", "input", drafting("c"));
    repeats.answer("msg-1", "input", drafting("a"));

    assertThat(repeats.size()).isEqualTo(2);
    assertThat(drafted).hasValue(4);
  }

  private static void awaitQuietly(CountDownLatch latch) {
    try {
      latch.await(5, TimeUnit.SECONDS);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }
  }
}
