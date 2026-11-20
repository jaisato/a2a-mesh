package com.jasato.mesh.comms.card;

import com.google.protobuf.InvalidProtocolBufferException;
import com.google.protobuf.util.JsonFormat;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.List;
import org.a2aproject.sdk.grpc.utils.ProtoUtils;
import org.a2aproject.sdk.spec.AgentCard;
import org.a2aproject.sdk.spec.AgentCardSignature;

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
      return JsonFormat.printer()
          .print(ProtoUtils.ToProto.agentCard(card))
          .getBytes(StandardCharsets.UTF_8);
    } catch (InvalidProtocolBufferException e) {
      throw new IllegalStateException("the agent card has no proto3 JSON form", e);
    }
  }
}
