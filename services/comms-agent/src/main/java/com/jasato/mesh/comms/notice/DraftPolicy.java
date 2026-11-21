package com.jasato.mesh.comms.notice;

import com.jasato.mesh.comms.contracts.NoticeDraft;
import java.net.URI;
import java.net.URISyntaxException;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Optional;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Post-validation of LLM drafts. Removes what could exfiltrate data from a published notice or turn
 * it into a link (raw tags, markdown images and links, URLs of any scheme, protocol-relative
 * references, e-mail addresses and bare domains) unless an absolute URL is on the allowlist, of
 * which only the scheme, host and path stay (no query or fragment), and rejects drafts that break
 * the notice rules. The injection check is a simple phrase heuristic: defence in depth on top of
 * treating the alert text as data, not a guarantee.
 *
 * <p>Allowlisted URLs are set aside as opaque placeholders first, so the strip passes can match a
 * domain glued to any punctuation ({@code Refunds:evil.com}, {@code _evil.com_}) without cutting
 * them. Bare domains are anything shaped {@code label.letters} (2 to 24 letters, or a punycode
 * {@code xn--} TLD, after the last dot), and dotted IPv4 addresses go too, so a typo such as {@code
 * retards.Disculpeu} without a space is removed as well: losing a word of a draft is the cheap side
 * of the trade, and a human reviews every draft anyway. Times ({@code 18:30}, {@code 08:00h}), line
 * ids ({@code R2N}) and decimals ({@code 1.200}) are never touched.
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
  private static final Pattern EMAIL = Pattern.compile("[\\w.+-]*@[\\w-]+(?:\\.[\\w-]+)+");
  private static final Pattern PROTOCOL_RELATIVE =
      Pattern.compile("(?<![\\w:/])//(?=[^\\s<>\"'])" + TAIL);
  private static final Pattern BARE_DOMAIN =
      Pattern.compile(
          "(?i)(?<![a-z0-9@])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+"
              + "(?:[a-z]{2,24}|xn--[a-z0-9-]{1,59})(?![a-z0-9-])(?:[/?#:]"
              + TAIL
              + ")?");
  private static final Pattern IPV4 =
      Pattern.compile("(?<![0-9.])(?:[0-9]{1,3}\\.){3}[0-9]{1,3}(?![0-9])(?:[/?#:]" + TAIL + ")?");
  // Private-use characters stand for allowlisted URLs while the strip passes run.
  private static final char OPEN = '\uE000';
  private static final char CLOSE = '\uE001';
  private static final Pattern PLACEHOLDER = Pattern.compile(OPEN + "(\\d+)" + CLOSE);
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
    String plain = text.replace(OPEN, ' ').replace(CLOSE, ' ');
    plain = TAG.matcher(plain).replaceAll(" ");
    plain = LINK.matcher(IMAGE.matcher(plain).replaceAll("")).replaceAll("$1");
    List<String> kept = new ArrayList<>();
    plain =
        HIERARCHICAL
            .matcher(plain)
            .replaceAll(url -> {
              String form = keptForm(url.group());
              if (form == null) {
                return "";
              }
              kept.add(form);
              return OPEN + Integer.toString(kept.size() - 1) + CLOSE;
            });
    for (Pattern pattern : List.of(OPAQUE, EMAIL, PROTOCOL_RELATIVE, IPV4, BARE_DOMAIN)) {
      plain = pattern.matcher(plain).replaceAll("");
    }
    plain =
        PLACEHOLDER
            .matcher(plain)
            .replaceAll(
                index -> Matcher.quoteReplacement(kept.get(Integer.parseInt(index.group(1)))));
    return SPACES.matcher(plain).replaceAll(" ").strip();
  }

  /**
   * What a draft keeps of {@code url}: its scheme, host (with the port) and path, without the query
   * or fragment that could carry data out, or {@code null} if it is not allowlisted.
   */
  private String keptForm(String url) {
    URI candidate;
    try {
      candidate = new URI(url);
    } catch (URISyntaxException e) {
      return null;
    }
    // A dot segment (plain or %2e-encoded) could climb out of the allowed path: never kept.
    boolean allowed =
        candidate.getHost() != null
            && candidate.getRawUserInfo() == null
            && candidate.normalize().getRawPath().equals(candidate.getRawPath())
            && !candidate.getRawPath().toLowerCase(Locale.ROOT).contains("%2e")
            && urlAllowlist.stream().anyMatch(entry -> within(entry, candidate));
    return allowed
        ? candidate.getScheme() + "://" + candidate.getRawAuthority() + candidate.getRawPath()
        : null;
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

  /**
   * Whether an approved notice can be published exactly as approved: the art. 50 disclosure says it
   * was AI-generated with exactly {@code disclosure}, the text draft_notice puts on drafts in its
   * language (null if it drafts none), and drafting would change neither its title nor its body and
   * accepts both. A notice the policy would sanitise is refused, never modified, so what is
   * published is what the human signed.
   */
  boolean publishable(NoticeDraft notice, String disclosure) {
    DraftText text = new DraftText(notice.title(), notice.body());
    return notice.aiDisclosure().generated()
        && notice.aiDisclosure().text().equals(disclosure)
        && clean(notice.title()).equals(notice.title())
        && clean(notice.body()).equals(notice.body())
        && problem(text, notice.lines()).isEmpty();
  }

  private static boolean mentions(String text, String line) {
    return Pattern.compile("(?i)(?<![A-Za-z0-9])" + Pattern.quote(line) + "(?![A-Za-z0-9])")
        .matcher(text)
        .find();
  }
}
