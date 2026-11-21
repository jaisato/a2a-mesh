package com.jasato.mesh.comms.security;

/**
 * Request-scoped holder for the verified {@link AuthenticatedCaller} on the HTTP servlet thread.
 * Always cleared in {@link BearerAuthFilter}'s {@code finally} block.
 */
public final class CallerContext {

  private static final ThreadLocal<AuthenticatedCaller> CURRENT = new ThreadLocal<>();

  private CallerContext() {}

  public static AuthenticatedCaller current() {
    return CURRENT.get();
  }

  public static void set(AuthenticatedCaller caller) {
    CURRENT.set(caller);
  }

  public static void clear() {
    CURRENT.remove();
  }
}
