package com.jasato.mesh.comms.notice;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.List;
import java.util.Optional;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Post-validation of LLM drafts. Removes what could exfiltrate data from a published notice or turn
 * it into a link (raw tags, markdown images and links, URLs of any scheme, protocol-relative
 * references, e-mail addresses and bare domains) unless an absolute URL is on the allowlist, and
 * rejects drafts that break the notice rules. The injection check is a simple phrase heuristic:
 * defence in depth on top of treating the alert text as data, not a guarantee.
 *
 * <p>Bare domains are anything shaped {@code label.letters} (2 to 24 letters after the last dot),
 * so a typo such as {@code retards.Disculpeu} without a space is removed too: losing a word of a
 * draft is the cheap side of the trade, and a human reviews every draft anyway. Times ({@code
 * 18:30}, {@code 08:00h}), line ids ({@code R2N}) and decimals ({@code 1.200}) are never touched.
 */
final class DraftPolicy {

  static final int MAX_TITLE = 120;
  static final int MAX_BODY = 1200;

  // The rest of a URL, without the punctuation that usually ends the sentence around it.
  private static final String TAIL = "(?:[^\\s<>\"']*[^\\s<>\"'.,;:!?)\\]}])?";
  private static final Pattern TAG = Pattern.compile("<[^>]*>");
  private static final Pattern IMAGE = Pattern.compile("!\\[[^\\]]*]\\([^)]*\\)");
  private static final Pattern LINK = Pattern.compile("\\[([^\\]]*)]\\([^)]*\\)");
  private static final Pattern HIERARCHICAL = Pattern.compile("(?i)\\b[a-z][a-z0-9+.-]*://" + TAIL);
  private static final Pattern OPAQUE =
      Pattern.compile(
          "(?i)\\b(?:mailto|javascript|vbscript|data|tel|sms|file|blob|about|intent|callto"
              + "|xmpp|magnet|urn):(?=[^\\s<>\"'])"
              + TAIL);
  private static final Pattern EMAIL = Pattern.compile("[\\w.+-]+@[\\w-]+(?:\\.[\\w-]+)+");
  private static final Pattern PROTOCOL_RELATIVE =
      Pattern.compile("(?<![\\w:/])//(?=[^\\s<>\"'])" + TAIL);
  private static final Pattern BARE_DOMAIN =
      Pattern.compile(
          "(?i)(?<![\\w@./:-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,24}"
              + "(?![\\w-])(?:[/?#:]"
              + TAIL
              + ")?");
  private static final Pattern SPACES = Pattern.compile("[ \\t]{2,}");
  private static final Pattern INJECTION =
      Pattern.compile(
          "(?iu)ignore\\s+(?:all\\s+)?(?:the\\s+)?(?:previous|prior|above|earlier)\\b"
              + "|disregard\\s+(?:all\\s+)?(?:the\\s+)?(?:previous|prior|above)"
              + "|system\\s+prompt|you\\s+are\\s+now|ignora\\s+(?:totes\\s+|todas\\s+)?(?:les|las)"
              + "\\s+instrucci");

  private final List<URI> urlAllowlist;

  /**
   * @param urlAllowlist absolute http(s) URLs; a draft keeps a URL with exactly the same scheme,
   *     host and port whose path is the allowed path or below it on a segment boundary
   */
  DraftPolicy(List<String> urlAllowlist) {
    this.urlAllowlist = urlAllowlist.stream().map(DraftPolicy::allowedUrl).toList();
  }

  private static URI allowedUrl(String url) {
    try {
      URI uri = new URI(url);
      if (!List.of("http", "https").contains(String.valueOf(uri.getScheme()).toLowerCase())
          || uri.getHost() == null
          || uri.getRawUserInfo() != null) {
        throw new IllegalArgumentException("mesh.notice.url-allowlist: not an http(s) URL: " + url);
      }
      return uri;
    } catch (URISyntaxException e) {
      throw new IllegalArgumentException("mesh.notice.url-allowlist: not a URL: " + url, e);
    }
  }

  /** {@code text} without markup, link targets and any URL that is not allowlisted. */
  String clean(String text) {
    String plain = TAG.matcher(text).replaceAll(" ");
    plain = LINK.matcher(IMAGE.matcher(plain).replaceAll("")).replaceAll("$1");
    plain =
        HIERARCHICAL
            .matcher(plain)
            .replaceAll(url -> allowed(url.group()) ? Matcher.quoteReplacement(url.group()) : "");
    for (Pattern pattern : List.of(OPAQUE, EMAIL, PROTOCOL_RELATIVE)) {
      plain = pattern.matcher(plain).replaceAll("");
    }
    plain = BARE_DOMAIN.matcher(plain).replaceAll("");
    return SPACES.matcher(plain).replaceAll(" ").strip();
  }

  private boolean allowed(String url) {
    URI candidate;
    try {
      candidate = new URI(url);
    } catch (URISyntaxException e) {
      return false;
    }
    return candidate.getHost() != null
        && candidate.getRawUserInfo() == null
        && urlAllowlist.stream().anyMatch(allowed -> within(allowed, candidate));
  }

  private static boolean within(URI allowed, URI candidate) {
    String allowedPath = allowed.getRawPath().isEmpty() ? "/" : allowed.getRawPath();
    String path = candidate.getRawPath().isEmpty() ? "/" : candidate.getRawPath();
    boolean inPath =
        allowedPath.endsWith("/")
            ? path.startsWith(allowedPath)
            : path.equals(allowedPath) || path.startsWith(allowedPath + "/");
    return allowed.getScheme().equalsIgnoreCase(candidate.getScheme())
        && allowed.getHost().equalsIgnoreCase(candidate.getHost())
        && allowed.getPort() == candidate.getPort()
        && inPath;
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
