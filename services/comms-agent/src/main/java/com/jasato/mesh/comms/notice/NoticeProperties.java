package com.jasato.mesh.comms.notice;

import java.math.BigDecimal;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * How notices are drafted.
 *
 * @param disclosure EU AI Act art. 50 label per language, appended by code to every draft; a
 *     language without one is not supported
 * @param llmTimeout how long one LLM call may take before the template takes over
 * @param maxAttempts LLM calls per language before falling back (invalid output is retried)
 * @param minRemainingTokens below this budget the template drafts without calling the LLM
 * @param maxOutputTokens upper bound of {@code max_tokens} per call; the budget can lower it
 * @param urlAllowlist URL prefixes a draft may keep; every other URL is removed
 * @param prices USD per million tokens by model, for {@code usage.v1}; unknown models cost 0
 */
@ConfigurationProperties("mesh.notice")
public record NoticeProperties(
    Map<String, String> disclosure,
    Duration llmTimeout,
    int maxAttempts,
    long minRemainingTokens,
    int maxOutputTokens,
    double temperature,
    List<String> urlAllowlist,
    Map<String, Price> prices) {

  public NoticeProperties {
    disclosure = Map.copyOf(disclosure);
    disclosure.forEach((language, text) -> {
      if (text.isBlank() || text.length() > 200) {
        throw new IllegalArgumentException(
            "mesh.notice.disclosure." + language + " must have 1 to 200 characters");
      }
    });
    urlAllowlist = urlAllowlist == null ? List.of() : List.copyOf(urlAllowlist);
    prices = prices == null ? Map.of() : Map.copyOf(prices);
  }

  /** USD per million input and output tokens. */
  public record Price(BigDecimal inputPerMillion, BigDecimal outputPerMillion) {}
}
