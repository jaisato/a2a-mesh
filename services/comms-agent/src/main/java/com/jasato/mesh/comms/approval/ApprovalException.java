package com.jasato.mesh.comms.approval;

/** An approval was refused. The message is the reason code only, never the token or its claims. */
public final class ApprovalException extends RuntimeException {

  private final Rejection rejection;

  ApprovalException(Rejection rejection) {
    super(rejection.code(), null, false, false);
    this.rejection = rejection;
  }

  public Rejection rejection() {
    return rejection;
  }
}
