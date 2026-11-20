package com.jasato.mesh.comms.contracts;

/**
 * JSON whose RFC 8785 form would not identify it exactly, so a payload could change after approval
 * and still match its hash: refused so approvals fail closed, as in the Python and Go
 * implementations. The message never echoes the payload.
 */
public final class NonCanonicalJsonException extends IllegalArgumentException {

  public NonCanonicalJsonException(String message) {
    super(message);
  }

  public NonCanonicalJsonException(String message, Throwable cause) {
    super(message, cause);
  }
}
