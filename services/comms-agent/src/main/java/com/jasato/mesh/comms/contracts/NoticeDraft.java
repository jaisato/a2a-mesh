package com.jasato.mesh.comms.contracts;

import java.util.List;

/** A {@code notice-draft.v1} payload: one language of a passenger notice, pending approval. */
public record NoticeDraft(
    String noticeId,
    String incidentId,
    String actionId,
    String language,
    String title,
    String body,
    List<String> lines,
    List<String> channels,
    AiDisclosure aiDisclosure,
    GeneratedBy generatedBy) {

  /** EU AI Act art. 50 disclosure; {@code generated} is always true. */
  public record AiDisclosure(boolean generated, String text) {}

  /** Which agent and model drafted the notice. */
  public record GeneratedBy(String agent, String model) {}
}
