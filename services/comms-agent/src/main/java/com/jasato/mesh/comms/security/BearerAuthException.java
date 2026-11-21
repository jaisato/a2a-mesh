package com.jasato.mesh.comms.security;

/**
 * Typed OAuth2 authentication (401) or authorization (403) failure carrying a fixed machine code.
 * Never echoes tokens, headers or raw claims.
 */
public final class BearerAuthException extends RuntimeException {

  private final int status;
  private final String code;

  public BearerAuthException(int status, String code) {
    super(code);
    this.status = status;
    this.code = code;
  }

  public int status() {
    return status;
  }

  public String code() {
    return code;
  }

  public String wwwAuthenticate() {
    return status == 403 ? "Bearer error=\"insufficient_scope\"" : "Bearer realm=\"a2a-mesh\"";
  }
}
