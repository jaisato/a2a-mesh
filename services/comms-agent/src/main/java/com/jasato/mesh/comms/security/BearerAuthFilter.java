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
  private static final Set<String> PUBLIC_GET_PATHS =
      Set.of(
          "/.well-known/agent-card.json",
          "/card",
          "/.well-known/jwks.json",
          "/public/notices",
          "/actuator/health",
          "/actuator/health/liveness",
          "/actuator/health/readiness");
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
    if (verifier == null) {
      return true;
    }
    String method = request.getMethod();
    String rawUri = request.getRequestURI();
    return ("GET".equals(method) || "HEAD".equals(method))
        && rawUri != null
        && PUBLIC_GET_PATHS.contains(rawUri);
  }

  @Override
  protected void doFilterInternal(
      HttpServletRequest request, HttpServletResponse response, FilterChain chain)
      throws ServletException, IOException {
    String rawUri = request.getRequestURI();
    AuthenticatedCaller caller;
    try {
      caller = verifier.verifyHeader(request.getHeader(HttpHeaders.AUTHORIZATION));
    } catch (BearerAuthException e) {
      Problems.write(response, e.status(), e.code(), e.wwwAuthenticate());
      return;
    }
    // Reject RFC 3986 path parameters (e.g. POST /;x=1) and double slashes after authentication so
    // Spring MVC path normalization can never route alternate URIs around the perimeter.
    if (rawUri == null || rawUri.contains(";") || rawUri.contains("//")) {
      Problems.write(response, 400);
      return;
    }
    if ("POST".equals(request.getMethod())) {
      byte[] body = request.getInputStream().readAllBytes();
      JsonNode root;
      try {
        root = JSON.readTree(body);
      } catch (JacksonException e) {
        // Fail closed: never let lenient downstream Gson parse bytes strict Jackson rejected.
        Problems.write(response, 400);
        return;
      }
      if (root == null || !root.isObject()) {
        Problems.write(response, 400);
        return;
      }
      Set<String> required = requiredScopes(root);
      if (!caller.hasAnyScope(required)) {
        BearerAuthException e = new BearerAuthException(403, "insufficient_scope");
        Problems.write(response, e.status(), e.code(), e.wwwAuthenticate());
        return;
      }
    }
    CallerContext.set(caller);
    try {
      chain.doFilter(request, response);
    } finally {
      CallerContext.clear();
    }
  }

  static Set<String> requiredScopes(JsonNode root) {
    if (!"SendMessage".equals(root.path("method").asString(""))) {
      return ANY_COMMS_SCOPE;
    }
    JsonNode skillNode = root.path("params").path("message").path("metadata").path("mesh.skill");
    if (skillNode.isMissingNode() || skillNode.isNull()) {
      // Matches SkillRouter's default: absent mesh.skill routes to draft_notice.
      return Set.of(SCOPE_DRAFT);
    }
    String skill = skillNode.asString("");
    if (skill.isEmpty() || "draft_notice".equals(skill)) {
      return Set.of(SCOPE_DRAFT);
    }
    if ("publish_notice".equals(skill)) {
      return Set.of(SCOPE_PUBLISH);
    }
    return ANY_COMMS_SCOPE;
  }
}
