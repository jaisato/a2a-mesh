package com.jasato.mesh.comms.card;

import com.google.protobuf.InvalidProtocolBufferException;
import com.google.protobuf.util.JsonFormat;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.a2aproject.sdk.grpc.utils.ProtoUtils;
import org.a2aproject.sdk.spec.AgentCard;
import org.a2aproject.sdk.spec.AgentCardSignature;
import org.a2aproject.sdk.spec.ClientCredentialsOAuthFlow;
import org.a2aproject.sdk.spec.OAuth2SecurityScheme;
import org.a2aproject.sdk.spec.OAuthFlows;
import org.a2aproject.sdk.spec.SecurityScheme;

/**
 * An Agent Card signed at startup and the exact bytes served for it. The JSON is the proto3 JSON
 * form of the A2A v1.0 {@code AgentCard} message, which omits default-valued fields the same way
 * the Python SDK's {@code MessageToDict} does, so both sides canonicalise the same document.
 *
 * @param card the signed card, as the A2A server uses it
 * @param json the bytes served at {@code /.well-known/agent-card.json}
 */
public record SignedAgentCard(AgentCard card, byte[] json) {

  /**
   * Signs {@code unsigned} (any signatures it carries are replaced) with the key behind {@code
   * jku}.
   */
  public static SignedAgentCard sign(AgentCard unsigned, AgentCardSigner signer, URI jku) {
    AgentCard bare = AgentCard.builder(unsigned).signatures(null).build();
    AgentCardSigner.CardSignature signature =
        signer.sign(AgentCardSigner.canonicalForm(json(bare)), jku);
    AgentCard signed =
        AgentCard.builder(bare)
            .signatures(
                List.of(
                    new AgentCardSignature(
                        null, signature.protectedHeader(), signature.signature())))
            .build();
    return new SignedAgentCard(signed, json(signed));
  }

  /** The proto3 JSON form of {@code card}, default-valued fields omitted. */
  public static byte[] json(AgentCard card) {
    try {
      return JsonFormat.printer().print(toProto(card)).getBytes(StandardCharsets.UTF_8);
    } catch (InvalidProtocolBufferException e) {
      throw new IllegalStateException("the agent card has no proto3 JSON form", e);
    }
  }

  /**
   * Workaround for a2a-java's generated {@code OAuthFlowsMapperImpl.toProto}, which passes null
   * flows unconditionally to protobuf setters (throwing {@link NullPointerException} whenever only
   * {@code clientCredentials} is set). OAuth2 schemes are mapped directly to the protobuf builders.
   */
  private static org.a2aproject.sdk.grpc.AgentCard toProto(AgentCard card) {
    Map<String, SecurityScheme> schemes = card.securitySchemes();
    if (schemes == null
        || schemes.values().stream().noneMatch(OAuth2SecurityScheme.class::isInstance)) {
      return ProtoUtils.ToProto.agentCard(card);
    }
    Map<String, SecurityScheme> nonOAuth = new LinkedHashMap<>();
    schemes.forEach((name, scheme) -> {
      if (!(scheme instanceof OAuth2SecurityScheme)) {
        nonOAuth.put(name, scheme);
      }
    });
    AgentCard stripped =
        AgentCard.builder(card).securitySchemes(nonOAuth.isEmpty() ? null : nonOAuth).build();
    org.a2aproject.sdk.grpc.AgentCard.Builder builder =
        ProtoUtils.ToProto.agentCard(stripped).toBuilder();
    schemes.forEach((name, scheme) -> {
      if (scheme instanceof OAuth2SecurityScheme oauth2) {
        builder.putSecuritySchemes(name, toProtoOAuth2(oauth2));
      }
    });
    return builder.build();
  }

  private static org.a2aproject.sdk.grpc.SecurityScheme toProtoOAuth2(OAuth2SecurityScheme oauth2) {
    org.a2aproject.sdk.grpc.OAuth2SecurityScheme.Builder scheme =
        org.a2aproject.sdk.grpc.OAuth2SecurityScheme.newBuilder();
    if (oauth2.description() != null) {
      scheme.setDescription(oauth2.description());
    }
    if (oauth2.oauth2MetadataUrl() != null) {
      scheme.setOauth2MetadataUrl(oauth2.oauth2MetadataUrl());
    }
    OAuthFlows flows = oauth2.flows();
    if (flows != null && flows.clientCredentials() != null) {
      ClientCredentialsOAuthFlow cc = flows.clientCredentials();
      org.a2aproject.sdk.grpc.ClientCredentialsOAuthFlow.Builder ccBuilder =
          org.a2aproject.sdk.grpc.ClientCredentialsOAuthFlow.newBuilder()
              .setTokenUrl(cc.tokenUrl());
      if (cc.refreshUrl() != null) {
        ccBuilder.setRefreshUrl(cc.refreshUrl());
      }
      if (cc.scopes() != null) {
        ccBuilder.putAllScopes(cc.scopes());
      }
      scheme.setFlows(
          org.a2aproject.sdk.grpc.OAuthFlows.newBuilder().setClientCredentials(ccBuilder));
    }
    return org.a2aproject.sdk.grpc.SecurityScheme.newBuilder()
        .setOauth2SecurityScheme(scheme)
        .build();
  }
}
