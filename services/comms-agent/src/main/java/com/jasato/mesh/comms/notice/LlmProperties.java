package com.jasato.mesh.comms.notice;

import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * The OpenAI-compatible endpoint behind {@code MESH_LLM_BASE_URL} (inferagate or Gemini), or the
 * deterministic fake used by tests and Compose.
 *
 * @param provider {@code openai} or {@code fake}
 * @param model the model name sent to the endpoint and recorded in drafts and usage
 * @param fakeMode how the fake answers when {@code provider} is {@code fake}
 */
@ConfigurationProperties("mesh.llm")
public record LlmProperties(
    String provider, String baseUrl, String apiKey, String model, FakeChatModel.Mode fakeMode) {}
