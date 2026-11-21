package com.jasato.mesh.comms.approval;

import java.util.List;

/** The claims of a verified approval token ({@code approval-claims.v1}). */
public record ApprovalClaims(
    String iss,
    String sub,
    List<String> aud,
    long iat,
    long exp,
    String jti,
    List<String> roles,
    Act act) {

  /** The side effect the human approved. */
  public record Act(String incidentId, String actionId, String skill, String payloadSha256) {}
}
