package com.jasato.mesh.comms.security;

import com.jasato.mesh.comms.Problems;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Set;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.http.HttpHeaders;
import org.springframework.web.filter.OncePerRequestFilter;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * Enforces OAuth2 Bearer authentication and per-skill scopes on {@code POST /} after {@code
 * RequestSizeFilter} has bounded and buffered the request body. Public GET endpoints remain open.
 */
@Order(Ordered.HIGHEST_PRECEDENCE + 20)
public class BearerAuthFilter extends OncePerRequestFilter {

  public static final String SCOPE_DRAFT = "a2a:draft_notice";
  public static final String SCOPE_PUBLISH = "a2a:publish_notice";
  private static final Set<String> ANY_COMMS_SCOPE = Set.of(SCOPE_DRAFT, SCOPE_PUBLISH);
  private static final JsonMapper JSON = JsonMapper.builder().build();

  private final BearerTokenVerifier verifier;

  public BearerAuthFilter(BearerTokenVerifier verifier) {
    this.verifier = verifier;
  }

  /** No-op filter used only when {@code mesh.auth.disabled=true} in {@code local|test}. */
  public static BearerAuthFilter disabled() {
    return new BearerAuthFilter(null);
  }

  @Override
  protected boolean shouldNotFilter(HttpServletRequest request) {
    return verifier == null
        || !"POST".equals(request.getMethod())
        || !"/".equals(request.getRequestURI());
  }

  @Override
  protected void doFilterInternal(
      HttpServletRequest request, HttpServletResponse response, FilterChain chain)
      throws ServletException, IOException {
    AuthenticatedCaller caller;
    try {
      caller = verifier.verifyHeader(request.getHeader(HttpHeaders.AUTHORIZATION));
      byte[] body = request.getInputStream().readAllBytes();
      Set<String> required = requiredScopes(body);
      if (!caller.hasAnyScope(required)) {
        throw new BearerAuthException(403, "insufficient_scope");
      }
    } catch (BearerAuthException e) {
      Problems.write(response, e.status(), e.code(), e.wwwAuthenticate());
      return;
    }
    CallerContext.set(caller);
    try {
      chain.doFilter(request, response);
    } finally {
      CallerContext.clear();
    }
  }

  static Set<String> requiredScopes(byte[] body) {
    if (body == null || body.length == 0) {
      return ANY_COMMS_SCOPE;
    }
    JsonNode root;
    try {
      root = JSON.readTree(body);
    } catch (JacksonException e) {
      return ANY_COMMS_SCOPE;
    }
    if (root == null || !root.isObject()) {
      return ANY_COMMS_SCOPE;
    }
    if (!"SendMessage".equals(root.path("method").asString(""))) {
      return ANY_COMMS_SCOPE;
    }
    String skill =
        root.path("params").path("message").path("metadata").path("mesh.skill").asString("");
    if ("draft_notice".equals(skill)) {
      return Set.of(SCOPE_DRAFT);
    }
    if ("publish_notice".equals(skill)) {
      return Set.of(SCOPE_PUBLISH);
    }
    return ANY_COMMS_SCOPE;
  }
}
