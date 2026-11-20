package com.jasato.mesh.comms.notice;

import java.util.List;
import java.util.Optional;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Post-validation of LLM drafts. Removes what could exfiltrate data from a published notice
 * (markdown images and links, URLs outside the allowlist) and rejects drafts that break the notice
 * rules. The injection check is a simple phrase heuristic: defence in depth on top of treating the
 * alert text as data, not a guarantee.
 */
final class DraftPolicy {

  static final int MAX_TITLE = 120;
  static final int MAX_BODY = 1200;

  private static final Pattern IMAGE = Pattern.compile("!\\[[^\\]]*]\\([^)]*\\)");
  private static final Pattern LINK = Pattern.compile("\\[([^\\]]*)]\\([^)]*\\)");
  private static final Pattern URL = Pattern.compile("(?i)\\b(?:[a-z][a-z0-9+.-]*://|www\\.)\\S+");
  private static final Pattern SPACES = Pattern.compile("[ \\t]{2,}");
  private static final Pattern INJECTION =
      Pattern.compile(
          "(?iu)ignore\\s+(?:all\\s+)?(?:the\\s+)?(?:previous|prior|above|earlier)\\b"
              + "|disregard\\s+(?:all\\s+)?(?:the\\s+)?(?:previous|prior|above)"
              + "|system\\s+prompt|you\\s+are\\s+now|ignora\\s+(?:totes\\s+|todas\\s+)?(?:les|las)"
              + "\\s+instrucci");

  private final List<String> urlAllowlist;

  DraftPolicy(List<String> urlAllowlist) {
    this.urlAllowlist = List.copyOf(urlAllowlist);
  }

  /** {@code text} without images, link targets and URLs that are not allowlisted. */
  String clean(String text) {
    String withoutMarkdown = LINK.matcher(IMAGE.matcher(text).replaceAll("")).replaceAll("$1");
    Matcher urls = URL.matcher(withoutMarkdown);
    String withoutUrls =
        urls.replaceAll(url -> allowed(url.group()) ? Matcher.quoteReplacement(url.group()) : "");
    return SPACES.matcher(withoutUrls).replaceAll(" ").strip();
  }

  private boolean allowed(String url) {
    return urlAllowlist.stream().anyMatch(url::startsWith);
  }

  /** Why an already cleaned draft cannot be used, or empty if it can. */
  Optional<String> problem(DraftText draft, List<String> lines) {
    String title = draft.title();
    String body = draft.body();
    if (title.isEmpty() || body.isEmpty()) {
      return Optional.of("empty title or body");
    }
    if (title.length() > MAX_TITLE || body.length() > MAX_BODY) {
      return Optional.of("title or body too long");
    }
    String text = title + "\n" + body;
    if (INJECTION.matcher(text).find()) {
      return Optional.of("instruction-like text");
    }
    return lines.stream()
        .filter(line -> !mentions(text, line))
        .findFirst()
        .map(line -> "does not mention line " + line);
  }

  private static boolean mentions(String text, String line) {
    return Pattern.compile("(?i)(?<![A-Za-z0-9])" + Pattern.quote(line) + "(?![A-Za-z0-9])")
        .matcher(text)
        .find();
  }
}
