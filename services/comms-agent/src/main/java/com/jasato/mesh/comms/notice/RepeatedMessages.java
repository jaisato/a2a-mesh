package com.jasato.mesh.comms.notice;

import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.function.Supplier;

/**
 * Answers a repeated message with the answer of its first delivery, for the last {@code capacity}
 * messages. The diagnosis workflow retries a delegation after a crash with the same {@code
 * messageId} (fixed by workflow and action), so a repeat must not pay the LLM again. The key is the
 * {@code messageId} and the input together: the same id with another input is answered anew. A
 * repeat that arrives while the first delivery is still working waits for it; a failed answer is
 * not kept, so a repeat of a failed delivery is answered anew. Messages without an id are always
 * answered anew.
 *
 * @param <I> the validated input
 * @param <R> the answer
 */
final class RepeatedMessages<I, R> {

  static final int CAPACITY = 256;

  private record Key(String messageId, Object input) {}

  private final Map<Key, CompletableFuture<R>> recent;

  RepeatedMessages(int capacity) {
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
        return earlier.join();
      } catch (CompletionException e) {
        return answer(messageId, input, first); // the first delivery failed: answer this one
      }
    }
    try {
      R answer = first.get();
      mine.complete(answer);
      return answer;
    } catch (RuntimeException e) {
      recent.remove(key, mine);
      mine.completeExceptionally(e);
      throw e;
    }
  }

  int size() {
    return recent.size();
  }
}
