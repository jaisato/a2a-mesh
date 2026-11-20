package com.jasato.mesh.comms.contracts;

import java.util.List;

/** A {@code diagnosis.v1} payload: LLM output over untrusted text, never an authorisation. */
public record Diagnosis(
    String incidentId,
    String summary,
    String probableCause,
    String causeDetail,
    double confidence,
    List<String> affectedLines,
    Impact impact,
    List<Evidence> evidence) {

  /** Estimated effect on service. */
  public record Impact(int estimatedDelayMinutes, String serviceLevel) {}

  /** One tool result behind the diagnosis. */
  public record Evidence(String tool, String ref, String summary) {}
}
