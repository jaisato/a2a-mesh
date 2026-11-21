package com.jasato.mesh.comms.notice;

import java.time.Duration;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.Supplier;

/**
 * Answers a repeated message with the answer of its first delivery, for the last {@code capacity}
 * messages. The diagnosis workflow retries a delegation after a crash with the same {@code
 * messageId} (fixed by workflow and action), so a repeat must not pay the LLM again. The key is the
 * {@code messageId} and the input together: the same id with another input is answered anew. A
 * repeat that arrives while the first delivery is still working waits for it, at most the repeat
 * timeout (below the orchestrator's A2A client timeout, so the caller sees a clear failure instead
 * of its own timeout); a failed answer (any {@link Throwable}) is not kept and releases the waiting
 * repeats, so a repeat of a failed delivery is answered anew. Messages without an id are always
 * answered anew.
 *
 * @param <I> the validated input
 * @param <R> the answer
 */
final class RepeatedMessages<I, R> {

  static final int CAPACITY = 256;

  private record Key(String messageId, Object input) {}

  private final Map<Key, CompletableFuture<R>> recent;
  private final Duration repeatTimeout;

  RepeatedMessages(int capacity, Duration repeatTimeout) {
    this.repeatTimeout = repeatTimeout;
    this.recent =
        Collections.synchronizedMap(
            new LinkedHashMap<>(16, 0.75f, true) {
              @Override
              protected boolean removeEldestEntry(Map.Entry<Key, CompletableFuture<R>> eldest) {
                return size() > capacity;
              }
            });
  }

  R answer(String messageId, I input, Supplier<R> first) {
    if (messageId == null || messageId.isEmpty()) {
      return first.get();
    }
    Key key = new Key(messageId, input);
    CompletableFuture<R> mine = new CompletableFuture<>();
    CompletableFuture<R> earlier = recent.putIfAbsent(key, mine);
    if (earlier != null) {
      try {
        // A copy: the timeout must end this wait only, never the first delivery's own answer.
        return earlier.copy().orTimeout(repeatTimeout.toMillis(), TimeUnit.MILLISECONDS).join();
      } catch (CompletionException e) {
        if (e.getCause() instanceof TimeoutException) {
          throw new StillRunningException(repeatTimeout);
        }
        return answer(messageId, input, first); // the first delivery failed: answer this one
      }
    }
    try {
      R answer = first.get();
      mine.complete(answer);
      return answer;
    } catch (Throwable e) {
      recent.remove(key, mine);
      mine.completeExceptionally(e); // an Error too, or the repeats waiting for it never wake up
      throw e;
    }
  }

  int size() {
    return recent.size();
  }

  /** A repeat waited the whole repeat timeout and the first delivery is still working. */
  static final class StillRunningException extends RuntimeException {
    StillRunningException(Duration waited) {
      super(
          "the first delivery of this message is still running after "
              + waited.toMillis()
              + " ms; retry later");
    }
  }
}
