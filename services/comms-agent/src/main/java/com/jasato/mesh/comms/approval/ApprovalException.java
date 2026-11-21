package com.jasato.mesh.comms.approval;

import java.util.Optional;

/** An approval was refused. The message is the reason code only, never the token or its claims. */
public final class ApprovalException extends RuntimeException {

  private final Rejection rejection;
  private final transient ApprovalClaims claims;

  ApprovalException(Rejection rejection) {
    this(rejection, null);
  }

  ApprovalException(Rejection rejection, ApprovalClaims claims) {
    super(rejection.code(), null, false, false);
    this.rejection = rejection;
    this.claims = claims;
  }

  public Rejection rejection() {
    return rejection;
  }

  /**
   * The verified claims, only with {@link Rejection#EXPIRED} when expiry is the one failure
   * (signature, claims, lifetime, audience, role and binding all hold): the caller may then look
   * the jti up, read-only, and answer a redelivery of what it already did with the first result
   * (ADR-0006). They never authorise anything new.
   */
  public Optional<ApprovalClaims> claims() {
    return Optional.ofNullable(claims);
  }
}
