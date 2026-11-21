package com.jasato.mesh.comms.approval;

import java.util.Locale;

/**
 * Why an approval was refused, in the order {@link ApprovalVerifier} checks it; the codes are the
 * ones the Go ops-agent and the Python validator return. {@link #JTI_REUSED} comes from the notice
 * store, which owns the jti.
 */
public enum Rejection {
  MALFORMED,
  ALGORITHM,
  UNKNOWN_KEY,
  SIGNATURE,
  CLAIMS,
  EXPIRED,
  NOT_YET_VALID,
  LIFETIME,
  AUDIENCE,
  ROLE,
  SKILL,
  ACTION,
  INCIDENT,
  PAYLOAD,
  JTI_REUSED;

  /** The fixed reason code, such as {@code approval_expired}: safe to log and to return. */
  public String code() {
    return "approval_" + name().toLowerCase(Locale.ROOT);
  }
}
