package com.jasato.mesh.comms.a2a;

import com.jasato.mesh.comms.AgentProperties;
import com.jasato.mesh.comms.Problems;
import com.jasato.mesh.comms.card.AgentCardSigner;
import com.jasato.mesh.comms.card.SignedAgentCard;
import com.jasato.mesh.comms.security.BearerAuthFilter;
import com.jasato.mesh.comms.security.BearerAuthProperties;
import com.jasato.mesh.comms.telemetry.CommsTelemetry;
import java.io.IOException;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.a2aproject.sdk.compat03.transport.jsonrpc.handler.JSONRPCHandler_v0_3;
import org.a2aproject.sdk.server.auth.TaskAuthorizationProvider;
import org.a2aproject.sdk.server.tasks.TaskStore;
import org.a2aproject.sdk.spec.AgentCapabilities;
import org.a2aproject.sdk.spec.AgentCard;
import org.a2aproject.sdk.spec.AgentInterface;
import org.a2aproject.sdk.spec.AgentSkill;
import org.a2aproject.sdk.spec.ClientCredentialsOAuthFlow;
import org.a2aproject.sdk.spec.OAuth2SecurityScheme;
import org.a2aproject.sdk.spec.OAuthFlows;
import org.a2aproject.sdk.spec.SecurityRequirement;
import org.a2aproject.sdk.transport.jsonrpc.handler.JSONRPCHandler;
import org.springaicommunity.a2a.server.controller.MessageController;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.Ordered;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.web.HttpRequestHandler;
import org.springframework.web.servlet.handler.SimpleUrlHandlerMapping;
import tools.jackson.databind.json.JsonMapper;

/**
 * The A2A v1.0 server: spring-ai-a2a's JSON-RPC endpoint and the SDK request handler, with the
 * Agent Card signed here and served byte-exact (see ADR-0003).
 */
@Configuration(proxyBeanMethods = false)
public class A2aServerConfig {

  public static final String AGENT_CARD_PATH = "/.well-known/agent-card.json";
  public static final String JWKS_PATH = "/.well-known/jwks.json";

  static final String SKILL_EXAMPLE =
      "Draft the ca and es notices for incident rp-20261120-0742-r2n (R2N signalling fault,"
          + " about 20 minutes of delay), sent as a draft-notice-input.v1 data part";

  static final String PUBLISH_EXAMPLE =
      "Publish the approved ca notice ntc-r2n-ca-1 of action act-r2n-notice, sent as a"
          + " publish-notice-input.v1 data part with its approval token";

  @Bean
  AgentCardSigner agentCardSigner(AgentProperties agent) throws IOException {
    return AgentCardSigner.fromPem(Path.of(agent.signingKeyPath()));
  }

  @Bean
  SignedAgentCard signedAgentCard(
      AgentProperties agent, BearerAuthProperties auth, AgentCardSigner signer) {
    return SignedAgentCard.sign(
        unsignedCard(agent, auth.effectiveTokenUrl()),
        signer,
        URI.create(agent.publicUrl() + JWKS_PATH));
  }

  /** The card the SDK request handler and spring-ai-a2a work with; it is the signed one. */
  @Bean
  AgentCard agentCard(SignedAgentCard signed) {
    return signed.card();
  }

  public static AgentCard unsignedCard(AgentProperties agent) {
    return unsignedCard(agent, BearerAuthProperties.DEFAULT_TOKEN_URL);
  }

  public static AgentCard unsignedCard(AgentProperties agent, String tokenUrl) {
    Map<String, String> scopes = new LinkedHashMap<>();
    scopes.put(BearerAuthFilter.SCOPE_DRAFT, "Draft passenger notices in ca/es/en (read-only)");
    scopes.put(
        BearerAuthFilter.SCOPE_PUBLISH,
        "Publish an approved passenger notice (side effect, requires human approval token)");
    OAuth2SecurityScheme oauth2 =
        OAuth2SecurityScheme.builder()
            .description("Keycloak OAuth2 client credentials")
            .flows(
                OAuthFlows.builder()
                    .clientCredentials(new ClientCredentialsOAuthFlow(null, scopes, tokenUrl))
                    .build())
            .build();
    return AgentCard.builder()
        .name(agent.name())
        .description(
            "Drafts passenger notices for Rodalies incidents in Catalan, Spanish and English,"
                + " labelled as AI-generated (EU AI Act art. 50), and publishes a notice only"
                + " with a human approval token bound to its exact text.")
        .version(agent.version())
        .capabilities(
            AgentCapabilities.builder()
                .streaming(false)
                .pushNotifications(false)
                .extendedAgentCard(false)
                .build())
        .defaultInputModes(List.of("application/json"))
        .defaultOutputModes(List.of("application/json"))
        .securitySchemes(Map.of("oauth2", oauth2))
        .securityRequirements(
            List.of(
                SecurityRequirement.builder()
                    .scheme("oauth2", List.of(BearerAuthFilter.SCOPE_DRAFT))
                    .build(),
                SecurityRequirement.builder()
                    .scheme("oauth2", List.of(BearerAuthFilter.SCOPE_PUBLISH))
                    .build()))
        .skills(
            List.of(
                AgentSkill.builder()
                    .id("draft_notice")
                    .name("Draft passenger notice")
                    .description(
                        "Input: one data part with a draft-notice-input.v1 payload. Output: a"
                            + " completed task with one notice-draft.v1 data part per requested"
                            + " language, and mesh.usage (usage.v1) in each artifact's metadata.")
                    .tags(List.of("notice", "passenger-information", "rodalies"))
                    .examples(List.of(SKILL_EXAMPLE))
                    .inputModes(List.of("application/json"))
                    .outputModes(List.of("application/json"))
                    .build(),
                AgentSkill.builder()
                    .id("publish_notice")
                    .name("Publish approved passenger notice")
                    .description(
                        "Side effect: publishes one notice exactly as a human approved it. Input:"
                            + " one data part with a publish-notice-input.v1 payload, whose"
                            + " approval is a human approval token (ES256 JWS, approval-claims.v1)"
                            + " bound to that exact notice, its action and its incident. Output: a"
                            + " completed task with one published-notice.v1 data part; a rejected"
                            + " task carries the reason code in mesh.reason. Publishes once per"
                            + " notice_id, so a retry is safe.")
                    .tags(List.of("notice", "passenger-information", "rodalies", "side-effect"))
                    .examples(List.of(PUBLISH_EXAMPLE))
                    .inputModes(List.of("application/json"))
                    .outputModes(List.of("application/json"))
                    .build()))
        .supportedInterfaces(
            List.of(new AgentInterface("JSONRPC", agent.publicUrl().toString(), null, "1.0")))
        .build();
  }

  /** The SDK's in-memory task store with per-caller ownership and approval redaction. */
  @Bean
  TaskStore taskStore(TaskAuthorizationProvider authorizationProvider) {
    return new RedactingTaskStore(authorizationProvider);
  }

  /** Bounds every request body before it is read into memory or parsed (413 beyond the limit). */
  @Bean
  RequestSizeFilter requestSizeFilter(@Value("${mesh.a2a.max-request-bytes}") int maxRequestBytes) {
    return new RequestSizeFilter(maxRequestBytes);
  }

  /** Replaces spring-ai-a2a's endpoint (it backs off on this bean) with the 1.0-only one. */
  @Bean
  MessageController messageController(
      JSONRPCHandler jsonRpcHandler,
      JSONRPCHandler_v0_3 jsonRpcHandlerV03,
      CommsTelemetry telemetry) {
    return new VersionGatedMessageController(jsonRpcHandler, jsonRpcHandlerV03, telemetry);
  }

  /**
   * Serves the signed card and the JWKS ahead of every annotated controller: spring-ai-a2a's card
   * controller serialises the SDK record with Jackson (nulls, legacy 0.3 fields, an added 0.3
   * interface), which is not the document that was signed. Its undeclared REST task paths are
   * closed too: the card advertises JSON-RPC only.
   */
  @Bean
  SimpleUrlHandlerMapping agentCardMapping(SignedAgentCard card, AgentCardSigner signer) {
    HttpRequestHandler cardHandler = document("application/json", card.json());
    byte[] jwks =
        JsonMapper.builder()
            .build()
            .writeValueAsString(signer.publicJwks())
            .getBytes(StandardCharsets.UTF_8);
    HttpRequestHandler notFound =
        (request, response) -> Problems.write(response, HttpStatus.NOT_FOUND.value());
    return new SimpleUrlHandlerMapping(
        Map.of(
            AGENT_CARD_PATH,
            cardHandler,
            "/card",
            cardHandler,
            JWKS_PATH,
            document("application/jwk-set+json", jwks),
            "/tasks/**",
            notFound),
        Ordered.HIGHEST_PRECEDENCE);
  }

  private static HttpRequestHandler document(String contentType, byte[] body) {
    return (request, response) -> {
      if (!"GET".equals(request.getMethod())) {
        response.setHeader(HttpHeaders.ALLOW, "GET");
        Problems.write(response, HttpStatus.METHOD_NOT_ALLOWED.value());
        return;
      }
      response.setContentType(contentType);
      response.setContentLength(body.length);
      response.getOutputStream().write(body);
    };
  }
}
